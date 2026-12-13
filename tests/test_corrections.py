import pytest

from hotmem.corrections import write_correction
from hotmem.interchange.canonical import compute_content_hash

START = "2026-01-01T00:00:00Z"
RECORDED = "2026-02-01T00:00:00Z"
CORRECTED = "2026-03-01T00:00:00Z"


def seed(db, **kwargs):
    db.insert(
        "a",
        "claim",
        "Original",
        namespace="team",
        content_hash=compute_content_hash("claim", "Original"),
        **{"embedding": b"", "valid_from": START, "recorded_at": RECORDED, **kwargs},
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


@pytest.mark.parametrize("ineligible", ["archive", "expiry", "unknown_recorded", "invalid_edge"])
def test_history_does_not_disclose_an_ineligible_predecessor(tmp_db, ineligible):
    from hotmem.corrections import CORRECTION_KEY, build_lineage
    from hotmem.search import search_memories

    seed(tmp_db, recorded_at=None if ineligible == "unknown_recorded" else RECORDED)
    version = correct(tmp_db)
    filters = {}
    if ineligible == "archive":
        tmp_db.update_promotion_state("a", "ARCHIVED")
        history = search_memories(tmp_db, "claim", view="history", include_archived=True)
        assert next(row for row in history if row["memory_id"] == "b")["supersedes"] == "a"
    elif ineligible == "expiry":
        tmp_db._conn.execute("UPDATE memories SET ttl_seconds = 0 WHERE id = 'a'")
    elif ineligible == "unknown_recorded":
        filters["known_as_of"] = CORRECTED
    else:
        tmp_db._conn.execute("UPDATE memories SET identifier = 'unrelated' WHERE id = 'a'")
        assert tmp_db.current_claim_ids() == {"a", "b"}

    history = search_memories(tmp_db, "claim", view="history", **filters)
    assert "supersedes" not in next(row for row in history if row["memory_id"] == "b")
    lineage = build_lineage(tmp_db, view="history", include_archived=False, **filters)
    assert CORRECTION_KEY not in lineage.disclosed_metadata_json("b", version["metadata_json"])


def test_lineage_id_transform_changes_rendering_not_current_selection(tmp_db):
    from hotmem.search import search_memories

    seed(tmp_db)
    correct(tmp_db)
    transform = {"a": "[redacted]", "b": None}.__getitem__
    history = search_memories(tmp_db, "claim", view="history", lineage_id_transform=transform)
    rows = {row["memory_id"]: row for row in history}
    assert rows["a"]["current"] is False
    assert "superseded_by" not in rows["a"]
    assert rows["b"]["supersedes"] == "[redacted]"


def test_current_namespace_listing_preserves_row_shape(app_client):
    original = (
        app_client.post("/v1/add", json={"identifier": "claim", "fact": "Original"})
        .raise_for_status()
        .json()["memory_id"]
    )
    app_client.post(
        "/v1/corrections",
        json={
            "version_id": "b",
            "supersedes": original,
            "identifier": "claim",
            "fact": "Corrected",
            "recorded_at": CORRECTED,
        },
    ).raise_for_status()
    current = app_client.get("/v1/memories", params={"identifier": "claim"})
    (row,) = current.raise_for_status().json()["memories"]
    assert row["id"] == "b" and row["namespace"] == ""


def test_filtered_ann_window_cannot_hide_best_current_result(tmp_db):
    from hotmem.embed import EMBEDDING_DIM, embed_text, pack_embedding
    from hotmem.search import search_memories

    class TwoHitIndex:
        def is_stale(self, *args, **kwargs):
            return False

        def oversample(self):
            return 2

        def search(self, query_vec, top_k):
            return [{"id": "a"}, {"id": "b"}]

    embedding = pack_embedding(embed_text("query"))
    seed(tmp_db, embedding=embedding)
    correct(tmp_db, embedding=embedding, embedding_dim=EMBEDDING_DIM)
    tmp_db.insert("z", "winner", "Runner", embedding, importance=1.0)

    expected = search_memories(tmp_db, "query", top_k=1)
    assert expected[0]["memory_id"] == "z"
    assert search_memories(tmp_db, "query", top_k=1, vector_index=TwoHitIndex()) == expected


@pytest.mark.parametrize("scope", ["filter", "transform"])
def test_scoped_bm25_does_not_use_hidden_corpus_statistics(tmp_db, scope):
    for memory_id, text in (
        ("a", "alpha beta"),
        ("b", "alpha alpha alpha beta tail"),
        ("c", "alpha beta beta beta tail tail tail"),
    ):
        tmp_db.insert(memory_id, memory_id, text, b"")

    from hotmem.search import search_memories

    kwargs = (
        {"row_filter": lambda row: row["id"] != "hidden"}
        if scope == "filter"
        else {"row_transform": lambda row: None if row["id"] == "hidden" else row}
    )
    expected = search_memories(tmp_db, "alpha beta", **kwargs)
    tmp_db.insert("hidden", "hidden", "alpha " * 300, b"")
    assert search_memories(tmp_db, "alpha beta", **kwargs) == expected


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


@pytest.mark.parametrize("namespace", ["team", "other"])
def test_snapshot_restores_correction_only_with_matching_tombstoned_predecessor(
    tmp_db, tmp_path, namespace
):
    from contextlib import closing

    from hotmem.db import MemoryDB
    from hotmem.search import search_memories
    from hotmem.snapshot.reader import hydrate_v2
    from hotmem.snapshot.writer import write_snapshot_v2

    seed(tmp_db)
    correct(tmp_db)
    tmp_db.delete_memory_row("a")
    tmp_db.record_tombstone(
        memory_id="a", namespace=namespace, identifier="claim", deleted_at=CORRECTED
    )
    snapshot = tmp_path / "snapshot"
    write_snapshot_v2(tmp_db, snapshot, tombstones=tmp_db.list_tombstones())
    with closing(MemoryDB(tmp_path / "restore.db")) as restored:
        if namespace == "other":
            with pytest.raises(ValueError, match="must match namespace"):
                hydrate_v2(restored, snapshot, target_namespace="team")
            assert restored.count() == 0
            assert restored.get_tombstone("a") is None
        else:
            assert hydrate_v2(restored, snapshot, target_namespace="default").loaded == 1
            assert restored.get_tombstone("a")["namespace"] == "team"
            (successor,) = search_memories(restored, "claim", view="history")
            assert successor["memory_id"] == "b" and successor["current"] is True
            assert "supersedes" not in successor


def test_temporal_correction_archive_delta_is_applied_once(tmp_db, tmp_path):
    from contextlib import closing

    from hotmem.db import MemoryDB
    from hotmem.interchange.delta import apply_delta, produce_delta
    from hotmem.interchange.fingerprint import state_fingerprint
    from hotmem.interchange.hydrate import hydrate_package
    from hotmem.interchange.package import write_package

    seed(tmp_db)
    correct(tmp_db)
    base = tmp_path / "base"
    delta = tmp_path / "delta"
    write_package(tmp_db, base)
    tmp_db.update_promotion_state("b", "ARCHIVED")
    produce_delta(tmp_db, base, delta)
    with closing(MemoryDB(tmp_path / "restore.db")) as restored:
        hydrate_package(restored, base)
        first = apply_delta(restored, delta)
        assert (first.applied, first.skipped) == (1, 0)
        assert state_fingerprint(restored.all_rows()) == state_fingerprint(tmp_db.all_rows())
        assert restored.current_claim_ids() == {"a"}
        retry = apply_delta(restored, delta)
        assert (retry.applied, retry.skipped) == (0, 1)


def test_delta_cannot_break_a_receiver_only_correction_edge(tmp_db, tmp_path):
    from contextlib import closing

    from hotmem.db import MemoryDB
    from hotmem.interchange.delta import DeltaConflictError, apply_delta, produce_delta
    from hotmem.interchange.hydrate import hydrate_package
    from hotmem.interchange.package import write_package

    seed(tmp_db)
    base = tmp_path / "base"
    delta = tmp_path / "delta"
    write_package(tmp_db, base)
    tmp_db._conn.execute("UPDATE memories SET identifier = 'unrelated' WHERE id = 'a'")
    produce_delta(tmp_db, base, delta)
    with closing(MemoryDB(tmp_path / "restore.db")) as restored:
        hydrate_package(restored, base)
        correct(restored)
        restored.update_promotion_state("b", "ARCHIVED")
        with pytest.raises(DeltaConflictError) as exc:
            apply_delta(restored, delta)
        assert [(item.record_id, item.reason) for item in exc.value.conflicts] == [
            ("a", "invalid_record")
        ]
        assert restored.get_memory("a")["identifier"] == "claim"
        assert restored.current_claim_ids(include_archived=True) == {"b"}


def test_http_correction_history_snapshot_and_restart(app_client, tmp_path):
    from contextlib import closing

    from fastapi.testclient import TestClient

    from hotmem.db import MemoryDB
    from hotmem.events import replay_into
    from hotmem.server import create_app

    original = (
        app_client.post(
            "/v1/add",
            json={
                "identifier": "claim",
                "fact": "Original",
                "valid_from": START,
                "recorded_at": RECORDED,
            },
        )
        .raise_for_status()
        .json()["memory_id"]
    )
    request = {
        "version_id": "correction-1",
        "supersedes": original,
        "identifier": "claim",
        "fact": "Corrected",
        "recorded_at": CORRECTED,
        "valid_from": RECORDED,
    }
    assert (
        not app_client.post("/v1/corrections", json=request)
        .raise_for_status()
        .json()["deduplicated"]
    )
    assert (
        app_client.post("/v1/corrections", json=request).raise_for_status().json()["deduplicated"]
    )
    assert app_client.post("/v1/corrections", json={**request, "fact": "Other"}).status_code == 409
    assert (
        app_client.post("/v1/corrections", json={**request, "supersedes": "unknown"}).status_code
        == 404
    )

    def check(client):
        for cutoff, expected in ((RECORDED, original), (CORRECTED, "correction-1")):
            selectors = {"correction_view": True, "valid_as_of": RECORDED, "known_as_of": cutoff}
            recall = client.get("/v1/memories", params={"identifier": "claim", **selectors})
            assert [row["id"] for row in recall.raise_for_status().json()["memories"]] == [expected]
            search = client.post("/v1/search", json={"query": "claim", **selectors})
            assert [row["memory_id"] for row in search.raise_for_status().json()["memories"]] == [
                expected
            ]
        history = client.get("/v1/memories", params={"identifier": "claim", "view": "history"})
        assert {row["id"] for row in history.raise_for_status().json()["memories"]} == {
            original,
            "correction-1",
        }
        version = client.get("/v1/memory/correction-1").raise_for_status().json()
        assert version["metadata"]["hotmem.correction.v1"]["supersedes"] == original

    check(app_client)
    with (
        closing(MemoryDB(app_client.mount_dir / "hotmem.sqlite", read_only=True)) as source,
        closing(MemoryDB(tmp_path / "replay.sqlite")) as replayed,
    ):
        assert replay_into(source, replayed) == 2
        assert replayed.current_claim_ids(known_as_of=RECORDED) == {original}
        assert replayed.current_claim_ids(known_as_of=CORRECTED) == {"correction-1"}
    base_dir = app_client.mount_dir
    snapshot_path = str(base_dir / "correction-snapshot")
    app_client.post("/v1/snapshot", json={"path": snapshot_path}).raise_for_status()
    restored = tmp_path / "restored.sqlite"
    with TestClient(create_app(db_path=restored, base_dir=base_dir)) as client:
        client.post("/v1/hydrate", json={"path": snapshot_path}).raise_for_status()
        check(client)
    with TestClient(create_app(db_path=restored, base_dir=base_dir)) as client:
        check(client)


def test_http_correction_view_reads_one_snapshot(app_client, monkeypatch):
    from contextlib import closing

    from hotmem.db import MemoryDB

    original = (
        app_client.post(
            "/v1/add",
            json={"identifier": "claim", "fact": "Original", "recorded_at": RECORDED},
        )
        .raise_for_status()
        .json()["memory_id"]
    )
    app_client.post(
        "/v1/corrections",
        json={
            "version_id": "b",
            "supersedes": original,
            "identifier": "claim",
            "fact": "Corrected",
            "recorded_at": CORRECTED,
        },
    ).raise_for_status()
    real_lineage = MemoryDB.correction_successors

    def heads_during_delete(db, **kwargs):
        heads = real_lineage(db, **kwargs)
        with closing(MemoryDB(app_client.mount_dir / "hotmem.sqlite")) as writer:
            writer.delete_memory_row("b")
        return heads

    monkeypatch.setattr(MemoryDB, "correction_successors", heads_during_delete)
    response = app_client.get(
        "/v1/memories", params={"identifier": "claim", "correction_view": True}
    ).raise_for_status()
    assert [row["id"] for row in response.json()["memories"]] == ["b"]
    response = app_client.get(
        "/v1/memories", params={"identifier": "claim", "correction_view": True}
    ).raise_for_status()
    assert [row["id"] for row in response.json()["memories"]] == [original]


def test_malformed_correction_never_restores_as_partial_legacy_swap(tmp_db, tmp_path):
    import json
    from contextlib import closing

    from hotmem.db import MemoryDB
    from hotmem.swap import hydrate, snapshot

    seed(tmp_db)
    correct(tmp_db)
    path = tmp_path / "claims.jsonl"
    snapshot(tmp_db, path)
    rows = [json.loads(line) for line in path.read_text().splitlines()]
    next(row for row in rows if row["id"] == "b")["embedding_dim"] = -1
    path.write_text("".join(json.dumps(row) + "\n" for row in rows))
    with closing(MemoryDB(tmp_path / "restore.db")) as db:
        with pytest.raises(ValueError, match="invalid correction record"):
            hydrate(db, path)
        assert db.count() == 0
