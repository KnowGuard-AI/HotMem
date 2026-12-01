import pytest

from hotmem.corrections import write_correction
from hotmem.interchange.canonical import compute_content_hash

START = "2026-01-01T00:00:00Z"
RECORDED = "2026-02-01T00:00:00Z"
CORRECTED = "2026-03-01T00:00:00Z"


def seed(db):
    db.insert(
        "a",
        "claim",
        "Original",
        b"",
        namespace="team",
        content_hash=compute_content_hash("claim", "Original"),
        valid_from=START,
        recorded_at=RECORDED,
    )


def correct(db, **changes):
    arguments = dict(
        version_id="b",
        supersedes="a",
        namespace="team",
        identifier="claim",
        fact="Corrected",
        recorded_at=CORRECTED,
        valid_from=RECORDED,
    )
    return write_correction(db, **{**arguments, **changes})


def test_write_preserves_prior_and_retries(tmp_db):
    seed(tmp_db)
    before = tmp_db.get_memory("a")
    assert correct(tmp_db)["id"] == "b"
    assert correct(tmp_db)["id"] == "b"
    with pytest.raises(ValueError, match="different content"):
        correct(tmp_db, fact="Conflicting retry")
    assert tmp_db.count() == 2
    assert tmp_db.get_memory("a") == before


@pytest.mark.parametrize(
    "changes",
    [
        {"supersedes": "missing"},
        {"supersedes": "b"},
        {"namespace": "other"},
        {"identifier": "another claim"},
        {"recorded_at": RECORDED},
    ],
)
def test_invalid_link_is_rejected(tmp_db, changes):
    seed(tmp_db)
    with pytest.raises(ValueError):
        correct(tmp_db, **changes)
    assert tmp_db.count() == 1


def test_correction_visibility_precedes_validity(tmp_db):
    from hotmem.search import search_memories

    seed(tmp_db)
    correct(tmp_db)
    for known, valid, expected in (
        ("2026-02-28T23:59:59Z", RECORDED, {"a"}),
        (CORRECTED, RECORDED, {"b"}),
        (None, RECORDED, {"b"}),
        (CORRECTED, START, set()),
    ):
        heads = tmp_db.current_claim_ids(known_as_of=known, identifier="claim")
        rows = tmp_db.list_by_identifier(
            "claim",
            valid_as_of=valid,
            known_as_of=known,
            row_filter=lambda row, heads=heads: row["id"] in heads,
        )
        results = search_memories(
            tmp_db, "claim", correction_view=True, valid_as_of=valid, known_as_of=known
        )
        assert {row["id"] for row in rows} == expected
        assert {row["memory_id"] for row in results} == expected


def test_competing_corrections_and_hidden_successors(tmp_db):
    seed(tmp_db)
    correct(tmp_db)
    correct(tmp_db, version_id="c", fact="Competing correction")
    correct(tmp_db, version_id="d", supersedes="b", recorded_at="2026-04-01T00:00:00Z")
    assert tmp_db.current_claim_ids() == {"c", "d"}
    assert tmp_db.current_claim_ids(visible=lambda row: row["id"] != "d") == {"b", "c"}
    assert tmp_db.current_claim_ids(visible=lambda row: row["id"] == "a") == {"a"}


def portable_formats():
    from hotmem.interchange.hydrate import hydrate_package
    from hotmem.interchange.package import write_package
    from hotmem.snapshot.reader import hydrate_v2
    from hotmem.snapshot.writer import write_snapshot_v2
    from hotmem.swap import hydrate, snapshot

    return [
        ("v2", write_snapshot_v2, hydrate_v2),
        ("interchange", write_package, hydrate_package),
        ("swap.jsonl", snapshot, hydrate),
        ("swap.jsonl.gz", snapshot, hydrate),
    ]


@pytest.mark.parametrize(("name", "write", "restore"), portable_formats())
def test_correction_portability(tmp_db, tmp_path, name, write, restore):
    from contextlib import closing

    from hotmem.db import MemoryDB

    # Writers sort IDs, so the child appears before its predecessor.
    seed(tmp_db)
    correct(tmp_db, version_id="0")
    complete = tmp_path / "complete" / name
    complete.parent.mkdir()
    write(tmp_db, complete)
    orphan = tmp_path / "orphan" / name
    orphan.parent.mkdir()
    write(tmp_db, orphan, row_filter=lambda row: row["id"] != "a")
    with closing(MemoryDB(tmp_path / "restore.db")) as db:
        with pytest.raises(ValueError, match="existing predecessor"):
            restore(db, orphan)
        assert db.count() == 0
        assert restore(db, complete).loaded == 2
        assert restore(db, complete).loaded == 0
        assert db.current_claim_ids(known_as_of=RECORDED) == {"a"}
        assert db.current_claim_ids(known_as_of=CORRECTED) == {"0"}
        assert db.get_memory("a")["fact_text"] == "Original"
        assert db.get_memory("0")["fact_text"] == "Corrected"
