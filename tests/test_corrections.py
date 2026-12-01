import pytest

from hotmem.corrections import write_correction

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
