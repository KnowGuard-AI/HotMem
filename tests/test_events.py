"""Tests for #41 — append-only event log and /v1/events.

Covers:
    - Append + query basic ordering
    - Filters (memory_id, namespace, event_type, time range)
    - Deterministic ordering across interleaved appends
    - Cursor pagination (after_seq / before_seq, asc/desc)
    - Regression: existing /v1/add and /v1/search response shapes unchanged
    - Migration: events table is added to an existing v1/v2 SQLite DB
    - Event reads never trigger file hydration (SpyAdapter)
    - File-backed and bundle imports emit the right events
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from hotmem.db import MemoryDB
from hotmem.events import EventType, append_event, query_events
from hotmem.storage.local import LocalFilesystemAdapter

# ── Unit-level append + query ─────────────────────────────────────────────


def test_append_and_query_basic(tmp_db: MemoryDB):
    e1 = append_event(
        tmp_db,
        event_type=EventType.MEMORY_CREATED,
        memory_id="m1",
        payload={"memory_type": "fact", "identifier": "u1", "content_hash": "h1"},
        occurred_at="2026-07-13T00:00:00Z",
    )
    e2 = append_event(
        tmp_db,
        event_type=EventType.SNAPSHOT_IMPORTED,
        memory_id="m1",
        payload={"from": "HOT", "to": "READY"},
        occurred_at="2026-07-13T00:00:01Z",
    )

    listing = query_events(tmp_db)
    assert listing["count"] == 2
    seqs = [e["seq"] for e in listing["events"]]
    assert seqs == [e1["seq"], e2["seq"]]
    assert seqs[0] < seqs[1], "seq must be monotonic"
    # Stable event identifiers are present and unique.
    ids = {e["event_id"] for e in listing["events"]}
    assert len(ids) == 2
    assert all(len(i) == 32 for i in ids)
    # Payloads round-trip as dicts.
    assert listing["events"][0]["payload"]["identifier"] == "u1"
    assert listing["events"][1]["payload"]["from"] == "HOT"


def test_filter_by_memory_id(tmp_db: MemoryDB):
    append_event(tmp_db, event_type=EventType.MEMORY_CREATED, memory_id="m1")
    append_event(tmp_db, event_type=EventType.MEMORY_CREATED, memory_id="m2")
    append_event(tmp_db, event_type=EventType.SNAPSHOT_IMPORTED, memory_id="m1")

    listing = query_events(tmp_db, memory_id="m1")
    assert listing["count"] == 2
    assert all(e["memory_id"] == "m1" for e in listing["events"])


def test_filter_by_namespace(tmp_db: MemoryDB):
    append_event(tmp_db, event_type=EventType.MEMORY_CREATED, namespace="contracts")
    append_event(tmp_db, event_type=EventType.MEMORY_CREATED, namespace="billing")
    append_event(tmp_db, event_type=EventType.MEMORY_CREATED, namespace="contracts")

    listing = query_events(tmp_db, namespace="contracts")
    assert listing["count"] == 2
    assert all(e["namespace"] == "contracts" for e in listing["events"])


def test_filter_by_event_type(tmp_db: MemoryDB):
    append_event(tmp_db, event_type=EventType.MEMORY_CREATED, memory_id="m1")
    append_event(tmp_db, event_type=EventType.SNAPSHOT_IMPORTED, memory_id="m1")
    append_event(tmp_db, event_type=EventType.MEMORY_CREATED, memory_id="m2")

    listing = query_events(tmp_db, event_type=EventType.SNAPSHOT_IMPORTED)
    assert listing["count"] == 1
    assert listing["events"][0]["event_type"] == EventType.SNAPSHOT_IMPORTED


def test_filter_by_time_range(tmp_db: MemoryDB):
    append_event(
        tmp_db,
        event_type=EventType.MEMORY_CREATED,
        occurred_at="2026-07-13T00:00:00Z",
    )
    append_event(
        tmp_db,
        event_type=EventType.MEMORY_CREATED,
        occurred_at="2026-07-13T12:00:00Z",
    )
    append_event(
        tmp_db,
        event_type=EventType.MEMORY_CREATED,
        occurred_at="2026-07-14T00:00:00Z",
    )

    listing = query_events(
        tmp_db,
        since="2026-07-13T06:00:00Z",
        until="2026-07-13T23:59:59Z",
    )
    assert listing["count"] == 1
    assert listing["events"][0]["occurred_at"] == "2026-07-13T12:00:00Z"


# ── Pagination + deterministic ordering ──────────────────────────────────


def test_pagination_after_seq_forward(tmp_db: MemoryDB):
    seqs = []
    for i in range(5):
        e = append_event(tmp_db, event_type=EventType.MEMORY_CREATED, memory_id=f"m{i}")
        seqs.append(e["seq"])

    page1 = query_events(tmp_db, limit=2)
    assert page1["count"] == 2
    assert [e["seq"] for e in page1["events"]] == seqs[:2]
    assert page1["next_seq"] == seqs[1]

    page2 = query_events(tmp_db, limit=2, after_seq=page1["next_seq"])
    assert [e["seq"] for e in page2["events"]] == seqs[2:4]
    assert page2["next_seq"] == seqs[3]

    page3 = query_events(tmp_db, limit=2, after_seq=page2["next_seq"])
    assert [e["seq"] for e in page3["events"]] == [seqs[4]]
    assert page3["next_seq"] == seqs[4]

    # Empty page beyond the end returns next_seq of the last element seen
    # would be seqs[4]; here we ask after it, so result is empty + null.
    page4 = query_events(tmp_db, limit=2, after_seq=page3["next_seq"])
    assert page4["count"] == 0
    assert page4["next_seq"] is None


def test_pagination_desc_with_before_seq(tmp_db: MemoryDB):
    seqs = []
    for i in range(4):
        e = append_event(tmp_db, event_type=EventType.MEMORY_CREATED, memory_id=f"m{i}")
        seqs.append(e["seq"])

    page1 = query_events(tmp_db, limit=2, ascending=False)
    assert [e["seq"] for e in page1["events"]] == [seqs[3], seqs[2]]
    # Cursor is the last item in display order (smallest seq in this window).
    assert page1["next_seq"] == seqs[2]

    page2 = query_events(tmp_db, limit=2, ascending=False, before_seq=page1["next_seq"])
    assert [e["seq"] for e in page2["events"]] == [seqs[1], seqs[0]]
    assert page2["next_seq"] == seqs[0]


def test_deterministic_order_across_interleaved_inserts(tmp_db: MemoryDB):
    """Two logical clients appending sequentially must observe monotonic seqs.

    SQLite AUTOINCREMENT guarantees strictly increasing seq across commits, so
    interleaved appends from any number of MemoryDB connections on the same DB
    produce a total order. We simulate this with sequential calls on the same
    connection (the sidecar's single-writer model).
    """
    seqs = []
    for i in range(10):
        e = append_event(tmp_db, event_type=EventType.MEMORY_CREATED, memory_id=f"m{i}")
        seqs.append(e["seq"])
    assert seqs == sorted(seqs)
    assert len(set(seqs)) == 10


# ── Regression: existing /v1/* response shapes unchanged ─────────────────


@pytest.fixture
def client(tmp_path: Path):
    from hotmem.server import create_app

    db_path = tmp_path / "test.sqlite"
    app = create_app(db_path=db_path)
    with TestClient(app) as c:
        yield c


def test_regression_add_response_unchanged(client: TestClient):
    resp = client.post(
        "/v1/add",
        json={"identifier": "vendor_x", "fact": "Invoice total was $5000"},
    )
    assert resp.status_code == 200
    data = resp.json()
    assert set(data.keys()) == {"memory_id", "content_hash", "memory_type", "trace_ms"}


def test_regression_search_response_unchanged(client: TestClient):
    client.post("/v1/add", json={"identifier": "a", "fact": "duplicate invoice risk for vendor x"})
    resp = client.post("/v1/search", json={"query": "duplicate invoice", "top_k": 2})
    assert resp.status_code == 200
    data = resp.json()
    assert set(data.keys()) == {"result_format", "view", "memories", "count", "trace_ms"}


def test_regression_hydrate_response_unchanged(client: TestClient, tmp_path: Path):
    # Snapshot then hydrate; response keys remain {loaded, skipped_dupes, path}
    # plus the additive `invalid` count (#67, interchange contract §7) and the
    # additive embedding-disposition fields (#78).
    swap = tmp_path / "swap.jsonl"
    snap = client.post("/v1/snapshot", json={"path": str(swap)})
    assert snap.status_code == 200
    assert set(snap.json().keys()) == {"exported", "path"}

    hyd = client.post("/v1/hydrate", json={"path": str(swap)})
    assert hyd.status_code == 200
    assert set(hyd.json().keys()) == {
        "loaded",
        "skipped_dupes",
        "invalid",
        "path",
        "embedding_reused",
        "embedding_rebuilt",
        "embedding_missing",
        "embedding_failed",
        "annotations_merged",
        "annotation_conflicts",
    }


def test_regression_discover_response_unchanged(client: TestClient, tmp_path: Path):
    root = tmp_path / "bundles"
    root.mkdir()
    resp = client.post("/v1/discover", json={"root": str(root)})
    assert resp.status_code == 200
    assert set(resp.json().keys()) == {"discovered", "indexed", "warnings", "trace_ms"}


def test_regression_hygiene_response_unchanged(client: TestClient):
    resp = client.get("/v1/hygiene")
    assert resp.status_code == 200
    data = resp.json()
    assert "warnings" in data and "stats" in data
    assert set(data.keys()) >= {"warnings", "stats", "warning_count"}


# ── Migration: existing SQLite DB gets the events table ──────────────────


def test_migration_adds_events_table(tmp_path: Path):
    """An existing v2 DB (no events table) is migrated to include events."""
    db_path = tmp_path / "v2.sqlite"
    conn = sqlite3.connect(db_path)
    # Minimal v2 schema with the columns the _SCHEMA indexes/triggers reference.
    conn.execute(
        """CREATE TABLE memories (
            id TEXT PRIMARY KEY,
            identifier TEXT NOT NULL,
            fact_text TEXT,
            embedding BLOB,
            content_hash TEXT DEFAULT '',
            created_at TEXT
        )"""
    )
    conn.execute("PRAGMA user_version = 2")
    conn.commit()
    conn.close()

    db = MemoryDB(db_path)
    try:
        tables = {
            row[0] for row in db._conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        assert "events" in tables
        # Queries against the empty log succeed.
        listing = query_events(db)
        assert listing["count"] == 0
        assert listing["next_seq"] is None
        # Existing memories count is unaffected.
        assert db.count() == 0
        # user_version bumped to 3 (events), 4 (#73 sync checkpoints),
        # then 5 (#101 handoff ledger), then 6 (namespace identity), then 7
        # (replay tombstones/watermarks).
        version = db._conn.execute("PRAGMA user_version").fetchone()[0]
        assert version == 7
    finally:
        db.close()


def test_migration_is_idempotent_for_events(tmp_path: Path):
    db_path = tmp_path / "v3.sqlite"
    conn = sqlite3.connect(db_path)
    conn.execute("PRAGMA user_version = 3")
    conn.commit()
    conn.close()
    # Opening again must not error and must keep user_version at 7.
    db = MemoryDB(db_path)
    try:
        version = db._conn.execute("PRAGMA user_version").fetchone()[0]
        assert version == 7
    finally:
        db.close()


# ── Zero file reads during event reads (SpyAdapter) ───────────────────────


def test_event_query_zero_file_reads(tmp_db: MemoryDB, fixture_file: Path):
    """Querying events for a file-backed memory must not read backing bytes."""
    from spy import SpyAdapter

    spy = SpyAdapter(LocalFilesystemAdapter())
    import hotmem.memory as mem_mod

    orig = mem_mod.get_adapter
    mem_mod.get_adapter = lambda uri: spy
    try:
        from hotmem.memory import FileRef, add_file_backed

        ref = FileRef(
            source_uri=str(fixture_file),
            byte_offset=0,
            byte_length=20,
            source_format="bin",
        )
        mid, _ = add_file_backed(tmp_db, identifier="ds", file_ref=ref, summary="s")
        # add_file_backed stats the file (exists check) but does NOT read it.
        reads_after_add = spy.total_file_reads
        assert reads_after_add == 0, "add_file_backed must not read backing bytes"

        append_event(
            tmp_db,
            event_type=EventType.MEMORY_CREATED,
            memory_id=mid,
            payload={"memory_type": "file", "source_uri": str(fixture_file)},
        )
        listing = query_events(tmp_db, memory_id=mid)
        assert listing["count"] == 1
        # Event query must not have added any file reads.
        assert spy.total_file_reads == 0, "event query must not trigger file hydration"
    finally:
        mem_mod.get_adapter = orig


# ── HTTP /v1/events endpoint ──────────────────────────────────────────────


@pytest.fixture
def client_with_events(tmp_path: Path):
    from hotmem.server import create_app

    db_path = tmp_path / "test.sqlite"
    app = create_app(db_path=db_path)
    with TestClient(app) as c:
        c.post("/v1/add", json={"identifier": "u1", "fact": "first fact"})
        c.post("/v1/add", json={"identifier": "u2", "fact": "second fact"})
        yield c


def test_events_endpoint_lists_created(client_with_events: TestClient):
    resp = client_with_events.get("/v1/events")
    assert resp.status_code == 200
    body = resp.json()
    assert set(body.keys()) == {"events", "count", "next_seq", "trace_ms"}
    # Two add calls each emit memory.created; hygiene was not invoked here.
    types = [e["event_type"] for e in body["events"]]
    assert types == [EventType.MEMORY_CREATED, EventType.MEMORY_CREATED]
    assert body["count"] == 2
    assert body["next_seq"] is not None


def test_events_endpoint_filter_by_event_type(client_with_events: TestClient):
    resp = client_with_events.get("/v1/events", params={"event_type": EventType.MEMORY_CREATED})
    assert resp.status_code == 200
    assert resp.json()["count"] == 2

    resp = client_with_events.get("/v1/events", params={"event_type": EventType.SNAPSHOT_IMPORTED})
    assert resp.status_code == 200
    assert resp.json()["count"] == 0


def test_events_endpoint_pagination(client_with_events: TestClient):
    first = client_with_events.get("/v1/events", params={"limit": 1}).json()
    assert first["count"] == 1
    next_seq = first["next_seq"]
    second = client_with_events.get("/v1/events", params={"limit": 1, "after_seq": next_seq}).json()
    assert second["count"] == 1
    assert second["events"][0]["seq"] > first["events"][0]["seq"]


def test_events_endpoint_rejects_bad_order(client_with_events: TestClient):
    resp = client_with_events.get("/v1/events", params={"order": "sideways"})
    assert resp.status_code == 400


def test_events_endpoint_rejects_bad_limit(client_with_events: TestClient):
    resp = client_with_events.get("/v1/events", params={"limit": 0})
    assert resp.status_code == 400
    resp = client_with_events.get("/v1/events", params={"limit": 5000})
    assert resp.status_code == 400


def test_file_backed_add_emits_created_event(tmp_path: Path, fixture_file: Path):
    """The file-backed add path emits memory.created with memory_type=file."""
    from hotmem.server import create_app

    mount = tmp_path / "mount"
    mount.mkdir()
    target = mount / fixture_file.name
    target.write_bytes(fixture_file.read_bytes())
    app = create_app(db_path=mount / "hotmem.sqlite", base_dir=mount)
    with TestClient(app) as c:
        resp = c.post(
            "/v1/add",
            json={
                "identifier": "ds",
                "file_uri": fixture_file.name,
                "byte_offset": 0,
                "byte_length": 20,
                "source_format": "bin",
                "summary": "slice",
            },
        )
        assert resp.status_code == 200
        mid = resp.json()["memory_id"]

        events = c.get("/v1/events", params={"memory_id": mid}).json()
        assert events["count"] == 1
        ev = events["events"][0]
        assert ev["event_type"] == EventType.MEMORY_CREATED
        assert ev["payload"]["memory_type"] == "file"
        assert ev["payload"]["source_uri"] == fixture_file.name
        assert ev["payload"]["byte_length"] == 20


def test_snapshot_hydrate_emits_imported_event(client_with_events: TestClient, tmp_path: Path):
    swap = tmp_path / "swap.jsonl"
    snap = client_with_events.post("/v1/snapshot", json={"path": str(swap)})
    assert snap.status_code == 200
    # Hydrate into the same DB; dupes skipped, but an import event is recorded.
    hyd = client_with_events.post("/v1/hydrate", json={"path": str(swap)})
    assert hyd.status_code == 200

    events = client_with_events.get(
        "/v1/events", params={"event_type": EventType.SNAPSHOT_IMPORTED}
    ).json()
    assert events["count"] == 1
    ev = events["events"][0]
    assert ev["payload"]["path"] == str(swap)
    assert ev["payload"]["format"] == "legacy"


def test_hygiene_reports_warnings_without_emitting_events(tmp_path: Path, fixture_file: Path):
    """#168: hygiene reports the error in its response and writes no event."""
    from hotmem.server import create_app

    mount = tmp_path / "mount"
    mount.mkdir()
    target = mount / fixture_file.name
    target.write_bytes(fixture_file.read_bytes())
    app = create_app(db_path=mount / "hotmem.sqlite", base_dir=mount)
    with TestClient(app) as c:
        # Add a file-backed memory then delete its backing file -> error.
        resp = c.post(
            "/v1/add",
            json={
                "identifier": "ds",
                "file_uri": fixture_file.name,
                "byte_offset": 0,
                "byte_length": 20,
                "source_format": "bin",
            },
        )
        mid = resp.json()["memory_id"]
        target.unlink()
        before = c.get("/v1/events").json()["count"]

        body = c.get("/v1/hygiene").json()
        assert body["error_count"] >= 1
        warn = next(w for w in body["warnings"] if w["severity"] == "error")
        assert warn["category"] == "missing_backing_file"
        assert warn["detail"]["memory_id"] == mid

        assert c.get("/v1/events").json()["count"] == before
        for event_type in (EventType.HYGIENE_CHECKED, EventType.HYGIENE_WARNING):
            assert c.get("/v1/events", params={"event_type": event_type}).json()["count"] == 0


# ── Retention helpers (unexposed) ─────────────────────────────────────────


def test_trim_events_before_seq(tmp_db: MemoryDB):
    for i in range(5):
        append_event(tmp_db, event_type=EventType.MEMORY_CREATED, memory_id=f"m{i}")
    deleted = tmp_db.trim_events_before_seq(3)
    assert deleted == 2
    remaining = query_events(tmp_db)
    assert remaining["count"] == 3
    assert all(e["seq"] >= 3 for e in remaining["events"])


def test_trim_events_by_count(tmp_db: MemoryDB):
    for i in range(5):
        append_event(tmp_db, event_type=EventType.MEMORY_CREATED, memory_id=f"m{i}")
    deleted = tmp_db.trim_events_by_count(keep=2)
    assert deleted == 3
    remaining = query_events(tmp_db)
    assert remaining["count"] == 2
    # Kept the most recent two.
    seqs = [e["seq"] for e in remaining["events"]]
    assert max(seqs) == 5


def test_trim_events_by_count_zero_clears(tmp_db: MemoryDB):
    append_event(tmp_db, event_type=EventType.MEMORY_CREATED)
    append_event(tmp_db, event_type=EventType.MEMORY_CREATED)
    deleted = tmp_db.trim_events_by_count(keep=0)
    assert deleted == 2
    assert query_events(tmp_db)["count"] == 0


def test_trim_events_by_count_negative_rejected(tmp_db: MemoryDB):
    with pytest.raises(ValueError):
        tmp_db.trim_events_by_count(keep=-1)


# ── replay correctness (#73) ────────────────────────────────────────────────


def _seed_created_events(db, n: int) -> list[dict]:
    """Append n memory.created events with distinct ids; return the events."""
    from hotmem.events import EventType, append_event

    events = []
    for i in range(n):
        events.append(
            append_event(
                db,
                event_type=EventType.MEMORY_CREATED,
                memory_id=f"r{i}",
                namespace="replay",
                payload={
                    "id": f"r{i}",
                    "identifier": f"ident-{i}",
                    "fact_text": f"fact {i}",
                    "content_hash": f"hash-{i}",
                },
            )
        )
    return events


def test_replay_respects_after_seq_cursor(tmp_db):
    """Regression (#73): replay(after_seq=N) previously restarted at seq 0."""
    from hotmem.events import replay

    events = _seed_created_events(tmp_db, 5)
    yielded = [e["seq"] for e in replay(tmp_db, after_seq=events[1]["seq"])]
    assert yielded == [events[2]["seq"], events[3]["seq"], events[4]["seq"]]


def test_replay_into_reports_applied_not_attempted(tmp_db, tmp_path):
    """A record already present in the target is skipped and not counted."""
    from hotmem.db import MemoryDB, MemoryRecord
    from hotmem.embed import embed_text, pack_embedding
    from hotmem.events import replay_into

    source = MemoryDB(tmp_path / "src.sqlite")
    _seed_created_events(source, 3)

    target = MemoryDB(tmp_path / "dst.sqlite")
    # Pre-insert one duplicate content_hash: content hash is "hash-1".
    target.insert_many_ignore(
        [
            MemoryRecord(
                id="different-id",
                identifier="ident-1",
                fact_text="fact 1",
                embedding=pack_embedding(embed_text("fact 1")),
                content_hash="hash-1",
            )
        ]
    )

    applied = replay_into(source, target)
    assert applied == 2  # hash-1 skipped, two others applied
    assert target.count() == 3


def test_replay_into_batches_inserts(tmp_db, tmp_path, monkeypatch):
    from hotmem.db import MemoryDB
    from hotmem.events import replay_into

    source = MemoryDB(tmp_path / "src.sqlite")
    _seed_created_events(source, 5)

    calls: list[int] = []
    original = MemoryDB.insert_many_ignore

    def spy(self, records, **kwargs):
        materialized = list(records)
        calls.append(len(materialized))
        return original(self, materialized, **kwargs)

    monkeypatch.setattr(MemoryDB, "insert_many_ignore", spy)

    target = MemoryDB(tmp_path / "t.sqlite")
    replay_into(source, target)
    assert calls and all(c <= 1000 for c in calls)


# ── event payload fidelity + coverage boundary (#73) ────────────────────────


def test_created_payload_replay_fidelity(tmp_path: Path):
    """Every canonical column survives add -> event -> replay_into (#73).

    Previously the payload omitted created_at/updated_at/parent_memory/
    related_memories, so replayed rows silently lost temporal and
    relationship fields.
    """
    from hotmem.db import MemoryDB
    from hotmem.events import replay_into
    from hotmem.server import create_app

    src_db = tmp_path / "src.sqlite"
    app = create_app(db_path=src_db)
    with TestClient(app) as client:
        resp = client.post(
            "/v1/add",
            json={
                "identifier": "acme",
                "fact": "acme renews the contract",
                "source": "erp",
                "importance": 0.9,
                "metadata": {"deal": "renewal"},
                "ttl_seconds": 3600,
                "namespace": "finance",
            },
        )
        assert resp.status_code == 200

    source = MemoryDB(src_db)
    original = source.all_rows()[0]
    original_created_at = original["created_at"]

    target = MemoryDB(tmp_path / "dst.sqlite")
    applied = replay_into(source, target)
    assert applied == 1

    replayed = target.all_rows()[0]
    for col in (
        "id",
        "identifier",
        "fact_text",
        "embedding_dim",
        "embedding_model",
        "source",
        "importance",
        "metadata_json",
        "content_hash",
        "namespace",
        "tier",
        "memory_type",
        "created_at",
        "parent_memory",
        "related_memories",
    ):
        assert replayed[col] == original[col], col
    assert replayed["created_at"] == original_created_at
    source.close()
    target.close()


def test_import_ingestion_emits_no_per_record_events(tmp_db, tmp_path: Path):
    """Documented completeness boundary (#73): non-server ingestion paths
    (hydrate/import) emit no per-record memory.created events — only the
    import summary event. This is why #73's v1 delta producer uses verified
    base-to-current state comparison instead of event replay.
    """
    from hotmem.events import query_events, replay_into
    from hotmem.swap import hydrate

    source = MemoryDB(tmp_path / "src.sqlite")
    swap_file = tmp_path / "in.jsonl"
    with open(swap_file, "w") as f:
        f.write('{"identifier": "a", "fact_text": "fact a"}\n')
        f.write('{"identifier": "b", "fact_text": "fact b"}\n')
    hydrate(source, swap_file)
    assert source.count() == 2

    events = query_events(source, limit=100)["events"]
    created = [e for e in events if e["event_type"] == EventType.MEMORY_CREATED]
    assert created == []  # no per-record events for hydrate ingestion

    # Consequence: replaying the log cannot reconstruct imported state.
    target = MemoryDB(tmp_path / "dst.sqlite")
    assert replay_into(source, target) == 0
    assert target.count() == 0
    source.close()
    target.close()


# -- Portable mount identity & replay cursor contract (#94) ------------------


def _emit_created_fact(
    db: MemoryDB,
    idx: int,
    *,
    namespace: str = "",
) -> dict:
    from hotmem.embed import embed_text, pack_embedding
    from hotmem.events import EventType, _build_memory_created_payload, append_event
    from hotmem.interchange.canonical import compute_content_hash

    mid = f"mem-{namespace or 'root'}-{idx:04d}"
    ident = f"topic/{idx}"
    fact = f"Canonical replayable fact number {idx} in namespace {namespace or 'root'}"
    chash = compute_content_hash(ident, fact)
    emb = pack_embedding(embed_text(fact))
    db.insert(
        id=mid,
        identifier=ident,
        fact_text=fact,
        embedding=emb,
        content_hash=chash,
        namespace=namespace,
    )
    row = db.get_memory(mid)
    assert row is not None
    return append_event(
        db,
        event_type=EventType.MEMORY_CREATED,
        memory_id=mid,
        namespace=namespace,
        payload=_build_memory_created_payload(row),
    )


def test_local_sqlite_sequence_rejected_as_portable_cursor(tmp_path: Path):
    """#94 acceptance: a local SQLite sequence is never accepted as a portable
    cursor without its source/history identity."""
    from hotmem.events import (
        ReplayCursorError,
        decode_cursor,
        replay,
        replay_into,
        replay_with_cursor,
        validate_replay_cursor,
    )

    src = MemoryDB(tmp_path / "src.sqlite")
    dst = MemoryDB(tmp_path / "dst.sqlite")
    try:
        _emit_created_fact(src, 1)
        for bad_cursor in (
            0,
            1,
            42,
            "0",
            "1",
            "42",
            "",
            {"seq": 1},
            {"mount_id": src.mount_identity().mount_id, "seq": 1},
        ):
            with pytest.raises(ReplayCursorError) as exc_info:
                decode_cursor(bad_cursor)
            assert exc_info.value.reason == "unanchored_sequence"

            with pytest.raises(ReplayCursorError) as exc_info2:
                validate_replay_cursor(src, bad_cursor, target_db=dst)
            assert exc_info2.value.reason == "unanchored_sequence"

            with pytest.raises(ReplayCursorError) as exc_info3:
                list(replay(src, cursor=bad_cursor))
            assert exc_info3.value.reason == "unanchored_sequence"

            with pytest.raises(ReplayCursorError) as exc_info4:
                replay_into(src, dst, cursor=bad_cursor)
            assert exc_info4.value.reason == "unanchored_sequence"

            with pytest.raises(ReplayCursorError) as exc_info5:
                replay_with_cursor(src, dst, cursor=bad_cursor)
            assert exc_info5.value.reason == "unanchored_sequence"

        assert dst.count() == 0
    finally:
        src.close()
        dst.close()


def test_cursor_versioning_and_corruption_rejection(tmp_path: Path):
    """#94: cursor tokens are versioned (hmc1) and checksum-verified."""
    import base64
    import hashlib
    import json

    from hotmem.events import (
        ReplayCursor,
        ReplayCursorError,
        decode_cursor,
        encode_cursor,
        issue_replay_cursor,
    )

    src = MemoryDB(tmp_path / "src.sqlite")
    try:
        _emit_created_fact(src, 1)
        cur = issue_replay_cursor(src, position="head")
        token = encode_cursor(cur)
        assert token.startswith("hmc1.")
        assert decode_cursor(token) == cur
        assert ReplayCursor.decode(token) == cur

        # Unknown outer version prefix fails with unsupported_cursor_version.
        parts = token.split(".")
        with pytest.raises(ReplayCursorError) as exc_ver:
            decode_cursor(f"hmc2.{parts[1]}.{parts[2]}")
        assert exc_ver.value.reason == "unsupported_cursor_version"

        # Unsupported inner payload version 'v': 2 with valid checksum fails.
        bad_payload = cur.to_payload_dict()
        bad_payload["v"] = 2
        b64 = (
            base64.urlsafe_b64encode(
                json.dumps(bad_payload, sort_keys=True, separators=(",", ":")).encode("ascii")
            )
            .decode("ascii")
            .rstrip("=")
        )
        sig = hashlib.sha256(f"hmc1.{b64}".encode("ascii")).hexdigest()
        with pytest.raises(ReplayCursorError) as exc_inner:
            decode_cursor(f"hmc1.{b64}.{sig}")
        assert exc_inner.value.reason == "unsupported_cursor_version"

        # Tampered checksum fails with malformed_cursor.
        with pytest.raises(ReplayCursorError) as exc_chk:
            decode_cursor(f"hmc1.{parts[1]}.{'0' * 64}")
        assert exc_chk.value.reason == "malformed_cursor"

        # Oversized tokens are rejected before parsing.
        with pytest.raises(ReplayCursorError) as exc_big:
            decode_cursor("hmc1." + ("a" * (64 * 1024 + 1)) + ".00000000")
        assert exc_big.value.reason == "malformed_cursor"

        # A scope without event_types is malformed (scope is part of the token).
        bad_scope_payload = cur.to_payload_dict()
        bad_scope_payload["scope"] = {"namespace": None}
        b64_scope = (
            base64.urlsafe_b64encode(
                json.dumps(bad_scope_payload, sort_keys=True, separators=(",", ":")).encode("ascii")
            )
            .decode("ascii")
            .rstrip("=")
        )
        sig_scope = hashlib.sha256(f"hmc1.{b64_scope}".encode("ascii")).hexdigest()
        with pytest.raises(ReplayCursorError) as exc_scope_payload:
            decode_cursor(f"hmc1.{b64_scope}.{sig_scope}")
        assert exc_scope_payload.value.reason == "malformed_cursor"
    finally:
        src.close()


def test_wrong_source_mount_rejected_before_mutation(tmp_path: Path):
    """#94 acceptance: replay against the wrong source fails before mutation
    with an actionable diagnostic."""
    from hotmem.events import ReplayCursorError, issue_replay_cursor, replay_with_cursor

    src_a = MemoryDB(tmp_path / "src_a.sqlite")
    src_b = MemoryDB(tmp_path / "src_b.sqlite")
    target = MemoryDB(tmp_path / "target.sqlite")
    try:
        _emit_created_fact(src_a, 1)
        _emit_created_fact(src_b, 2)
        cursor_b = issue_replay_cursor(src_b, position="start").encode()

        # 1. Passing src_b's cursor when replaying from src_a fails before mutation.
        with pytest.raises(ReplayCursorError) as exc1:
            replay_with_cursor(src_a, target, cursor=cursor_b)
        assert exc1.value.reason == "wrong_source"
        assert exc1.value.recovery
        assert target.count() == 0

        # 2. Once target is bound to src_a, replaying src_b into target fails before mutation.
        res_a = replay_with_cursor(src_a, target)
        assert res_a.applied == 1
        assert target.count() == 1

        with pytest.raises(ReplayCursorError) as exc2:
            replay_with_cursor(src_b, target)
        assert exc2.value.reason == "wrong_source"
        assert target.count() == 1
    finally:
        src_a.close()
        src_b.close()
        target.close()


def test_stale_base_rejected_when_events_trimmed_or_cursor_ahead(tmp_path: Path):
    """#94 acceptance: replay from a trimmed/stale cursor or a cursor ahead of
    source history fails before mutation."""
    from hotmem.events import (
        ReplayCursor,
        ReplayCursorError,
        issue_replay_cursor,
        replay_with_cursor,
    )

    src = MemoryDB(tmp_path / "src.sqlite")
    target = MemoryDB(tmp_path / "target.sqlite")
    target_pre = MemoryDB(tmp_path / "target_pre.sqlite")
    try:
        for i in range(1, 6):
            _emit_created_fact(src, i)

        c_start = issue_replay_cursor(src, position="start").encode()
        c_seq2 = issue_replay_cursor(src, seq=2).encode()
        c_seq3 = issue_replay_cursor(src, seq=3).encode()

        # Capture a target already at head before source retention runs.
        assert replay_with_cursor(src, target_pre, cursor=c_start).applied == 5

        # Trim events seq 1 and 2 (trimmed_through_seq becomes 2; min_seq is 3).
        assert src.trim_events_before_seq(3) == 2

        # c_start (seq=0 < trimmed_through_seq=2) fails before mutation.
        with pytest.raises(ReplayCursorError) as exc_start:
            replay_with_cursor(src, target, cursor=c_start)
        assert exc_start.value.reason == "stale_base"
        assert target.count() == 0

        # c_seq2 (seq=2 is missing from events after trim) fails before mutation.
        with pytest.raises(ReplayCursorError) as exc_seq2:
            replay_with_cursor(src, target, cursor=c_seq2)
        assert exc_seq2.value.reason == "stale_base"
        assert target.count() == 0

        # c_seq3 (seq=3 is still present and >= trimmed_through_seq) succeeds
        # against a target that already holds the base state; records 4-5 are
        # already present, so this is an idempotent catch-up.
        res = replay_with_cursor(src, target_pre, cursor=c_seq3)
        assert res.applied == 0
        assert res.completed is True
        assert target_pre.count() == 5

        # The same advanced cursor cannot be applied to a target with no base.
        with pytest.raises(ReplayCursorError) as exc_no_base:
            replay_with_cursor(src, target, cursor=c_seq3)
        assert exc_no_base.value.reason == "incompatible_base"
        assert target.count() == 0

        # A cursor ahead of source max_seq fails with stale_base.
        ident = src.mount_identity()
        ahead_cursor = ReplayCursor(
            mount_id=ident.mount_id,
            replica_id=ident.replica_id,
            history_id=ident.history_id,
            seq=99,
            anchor_event_id="evt-future-99",
        ).encode()
        with pytest.raises(ReplayCursorError) as exc_ahead:
            replay_with_cursor(src, target, cursor=ahead_cursor)
        assert exc_ahead.value.reason == "stale_base"
        assert target.count() == 0
    finally:
        src.close()
        target.close()
        target_pre.close()


def test_replaced_history_and_incompatible_base_rejected_before_mutation(tmp_path: Path):
    """#94: replaced history, anchor_event_id mismatch, base_snapshot_id mismatch,
    and scope mismatch all fail before mutation."""
    from hotmem.events import (
        ReplayCursor,
        ReplayCursorError,
        issue_replay_cursor,
        replay_with_cursor,
    )

    src = MemoryDB(tmp_path / "src.sqlite")
    target = MemoryDB(tmp_path / "target.sqlite")
    try:
        _emit_created_fact(src, 1, namespace="ops")
        _emit_created_fact(src, 2, namespace="ops")
        ident_before = src.mount_identity()

        # 1. Anchor event mismatch at seq=1 fails with incompatible_base.
        forged_anchor = ReplayCursor(
            mount_id=ident_before.mount_id,
            replica_id=ident_before.replica_id,
            history_id=ident_before.history_id,
            seq=1,
            anchor_event_id="forged-event-id-at-seq-1",
            namespace="ops",
        ).encode()
        with pytest.raises(ReplayCursorError) as exc_anchor:
            replay_with_cursor(src, target, cursor=forged_anchor)
        assert exc_anchor.value.reason == "incompatible_base"
        assert target.count() == 0

        # 2. Incompatible base_snapshot_id fails with incompatible_base.
        bad_base = ReplayCursor(
            mount_id=ident_before.mount_id,
            replica_id=ident_before.replica_id,
            history_id=ident_before.history_id,
            base_snapshot_id="snap-nonexistent-base",
            seq=0,
            anchor_event_id="",
            namespace="ops",
        ).encode()
        with pytest.raises(ReplayCursorError) as exc_base:
            replay_with_cursor(src, target, cursor=bad_base)
        assert exc_base.value.reason == "incompatible_base"
        assert target.count() == 0

        # 3. Scope mismatch (cursor scoped to "ops", caller asks for "finance").
        c_ops = issue_replay_cursor(src, position="start", namespace="ops").encode()
        with pytest.raises(ReplayCursorError) as exc_scope:
            replay_with_cursor(src, target, cursor=c_ops, namespace="finance")
        assert exc_scope.value.reason == "scope_mismatch"
        assert target.count() == 0

        # 4. Replacing source history invalidates cursors issued before replacement.
        src.replace_history(keep_mount_id=True)
        with pytest.raises(ReplayCursorError) as exc_rep:
            replay_with_cursor(src, target, cursor=c_ops)
        assert exc_rep.value.reason == "replaced_history"
        assert target.count() == 0
    finally:
        src.close()
        target.close()


def test_clone_replay_and_divergent_fork_rejection(tmp_path: Path):
    """#94 acceptance: a clean clone of a mount can replay new source events
    using the manifest's replay_cursor, whereas a clone that mutates locally
    becomes a divergent runtime fork and rejects replay before mutation."""
    from hotmem.events import ReplayCursorError, replay_with_cursor
    from hotmem.interchange.hydrate import hydrate_package
    from hotmem.interchange.package import write_package
    from hotmem.mount import compare_mount_lineage
    from hotmem.swap import add_memory

    src = MemoryDB(tmp_path / "src.sqlite")
    clone = MemoryDB(tmp_path / "clone.sqlite")
    try:
        _emit_created_fact(src, 1)
        _emit_created_fact(src, 2)

        pkg_dir = tmp_path / "base_pkg"
        write_package(src, pkg_dir)
        hydrate_package(clone, pkg_dir)
        assert clone.count() == 2
        assert compare_mount_lineage(src, clone)["relationship"] == "clone"

        # Source records 2 new events after the package export.
        _emit_created_fact(src, 3)
        _emit_created_fact(src, 4)

        # Clone replays from its saved base_cursor and receives only events 3 & 4.
        res = replay_with_cursor(src, clone)
        assert res.applied == 2
        assert res.completed is True
        assert clone.count() == 4
        assert compare_mount_lineage(src, clone)["relationship"] == "clone"

        # Now the clone performs an independent local mutation -> becomes a fork!
        add_memory(clone, "local/fork-item", "Independent write on clone replica")
        assert clone.count() == 5
        assert compare_mount_lineage(src, clone)["relationship"] == "fork"

        # Source records event 5; replaying into the diverged fork fails before mutation.
        _emit_created_fact(src, 5)
        with pytest.raises(ReplayCursorError) as exc_fork:
            replay_with_cursor(src, clone, cursor=res.cursor)
        assert exc_fork.value.reason == "fork_diverged"
        assert clone.count() == 5
    finally:
        src.close()
        clone.close()


def test_interrupted_resume_and_mid_transaction_rollback(tmp_path: Path, monkeypatch):
    """#94 acceptance: interrupted replay resumes from the last committed cursor,
    and mid-transaction failures roll back cleanly without partial state."""
    from hotmem.events import issue_replay_cursor, replay_with_cursor

    src = MemoryDB(tmp_path / "src.sqlite")
    target_stepped = MemoryDB(tmp_path / "target_stepped.sqlite")
    target_full = MemoryDB(tmp_path / "target_full.sqlite")
    try:
        for i in range(1, 6):
            _emit_created_fact(src, i)

        c0 = issue_replay_cursor(src, position="start").encode()

        # Step 1: replay first 2 events.
        r1 = replay_with_cursor(src, target_stepped, cursor=c0, max_events=2)
        assert r1.applied == 2
        assert r1.events_scanned == 2
        assert r1.completed is False
        assert target_stepped.count() == 2

        # Simulate a mid-transaction crash during step 2 before commit.
        orig_insert = target_stepped.insert_many_ignore

        def boom_insert(records, *, _commit=True):
            orig_insert(records, _commit=False)
            raise RuntimeError("simulated disk interruption mid-replay")

        monkeypatch.setattr(target_stepped, "insert_many_ignore", boom_insert)
        with pytest.raises(RuntimeError, match="simulated disk interruption"):
            replay_with_cursor(src, target_stepped, cursor=r1.cursor, max_events=2)

        # Rollback kept target_stepped at exactly 2 rows and preserved r1.cursor.
        monkeypatch.setattr(target_stepped, "insert_many_ignore", orig_insert)
        assert target_stepped.count() == 2
        assert target_stepped.get_meta("last_replay_cursor") == r1.cursor

        # Resume step 2 with r1.cursor, then step 3 to completion.
        r2 = replay_with_cursor(src, target_stepped, cursor=r1.cursor, max_events=2)
        assert r2.applied == 2
        assert r2.completed is False
        assert target_stepped.count() == 4

        r3 = replay_with_cursor(src, target_stepped, cursor=r2.cursor, max_events=2)
        assert r3.applied == 1
        assert r3.completed is True
        assert target_stepped.count() == 5

        # Compare against a single uninterrupted replay.
        r_full = replay_with_cursor(src, target_full, cursor=c0)
        assert r_full.applied == 5
        assert r_full.completed is True
        assert r_full.cursor == r3.cursor
        assert [r["id"] for r in target_stepped.all_rows()] == [
            r["id"] for r in target_full.all_rows()
        ]
    finally:
        src.close()
        target_stepped.close()
        target_full.close()


def test_reusing_completed_cursor_is_idempotent(tmp_path: Path):
    """#94 acceptance: reusing a completed cursor is idempotent (applied == 0)."""
    from hotmem.events import issue_replay_cursor, replay_into, replay_with_cursor

    src = MemoryDB(tmp_path / "src.sqlite")
    target = MemoryDB(tmp_path / "target.sqlite")
    try:
        for i in range(1, 4):
            _emit_created_fact(src, i)

        start_cursor = issue_replay_cursor(src, position="start").encode()
        first = replay_with_cursor(src, target, cursor=start_cursor)
        assert first.applied == 3
        assert first.completed is True
        assert target.count() == 3

        # Re-applying the completed cursor is a no-op with applied == 0.
        repeat1 = replay_with_cursor(src, target, cursor=first.cursor)
        assert repeat1.applied == 0
        assert repeat1.skipped == 0
        assert repeat1.events_scanned == 0
        assert repeat1.completed is True
        assert repeat1.cursor == first.cursor
        assert replay_into(src, target, cursor=first.cursor) == 0

        # Re-applying the initial start_cursor also applies 0 new records.
        repeat_from_start = replay_with_cursor(src, target, cursor=start_cursor)
        assert repeat_from_start.applied == 0
        assert repeat_from_start.skipped == 3
        assert repeat_from_start.completed is True
        assert repeat_from_start.cursor == first.cursor
        assert target.count() == 3
    finally:
        src.close()
        target.close()


def test_replay_rejects_unbound_target_with_local_rows(tmp_path: Path):
    """#94: replay must not adopt the source mount identity for a target that
    already holds local records; that would launder foreign state as clone base."""
    from hotmem.events import ReplayCursorError, replay_with_cursor

    src = MemoryDB(tmp_path / "src.sqlite")
    target = MemoryDB(tmp_path / "target.sqlite")
    try:
        _emit_created_fact(src, 1)
        target.insert(
            id="local-1",
            identifier="local",
            fact_text="foreign local row",
            embedding=b"",
            content_hash="local-hash",
        )
        target_mount = target.mount_identity().mount_id

        with pytest.raises(ReplayCursorError) as exc_info:
            replay_with_cursor(src, target)
        assert exc_info.value.reason == "incompatible_base"
        assert target.count() == 1
        assert target.mount_identity().mount_id == target_mount
        assert target.get_memory("local-1") is not None
    finally:
        src.close()
        target.close()


def test_replay_streams_event_pages_instead_of_materializing_history(tmp_path: Path, monkeypatch):
    """#94: replay applies bounded pages rather than accumulating every record."""
    from hotmem.events import replay_with_cursor

    src = MemoryDB(tmp_path / "stream_src.sqlite")
    target = MemoryDB(tmp_path / "stream_target.sqlite")
    try:
        for i in range(1, 1201):
            _emit_created_fact(src, i)

        batches: list[int] = []
        original = target.insert_many_ignore

        def record_batch(records, *, _commit=True):
            batches.append(len(records))
            return original(records, _commit=_commit)

        monkeypatch.setattr(target, "insert_many_ignore", record_batch)
        res = replay_with_cursor(src, target)
        assert res.applied == 1200
        assert res.completed is True
        assert target.count() == 1200
        assert len(batches) >= 3
        assert max(batches) <= 500
    finally:
        src.close()
        target.close()


def test_trimmed_history_cursor_issuance_fails_closed_and_replacement_resets(tmp_path: Path):
    """#94: issuing a cursor that validation would immediately reject must fail
    at issuance, and history replacement must clear retention watermarks."""
    from hotmem.events import (
        ReplayCursorError,
        issue_replay_cursor,
        validate_replay_cursor,
    )

    src = MemoryDB(tmp_path / "src.sqlite")
    try:
        for i in range(1, 4):
            _emit_created_fact(src, i)

        assert src.trim_events_before_seq(2) == 1
        with pytest.raises(ReplayCursorError) as exc_start:
            issue_replay_cursor(src, position="start")
        assert exc_start.value.reason == "stale_base"
        with pytest.raises(ReplayCursorError):
            issue_replay_cursor(src, seq=0)

        head = issue_replay_cursor(src, position="head")
        assert head.seq == 3
        assert validate_replay_cursor(src, head).seq == 3

        assert src.trim_events_by_count(0) == 2
        with pytest.raises(ReplayCursorError) as exc_head:
            issue_replay_cursor(src, position="head")
        assert exc_head.value.reason == "stale_base"

        src.replace_history(keep_mount_id=True)
        assert src.event_log_bounds()["trimmed_through_seq"] == 0
        assert src.event_log_bounds()["head_seq"] == 0
        restarted = issue_replay_cursor(src, position="start")
        assert restarted.seq == 0
        assert validate_replay_cursor(src, restarted).seq == 0
    finally:
        src.close()


def test_advanced_cursor_into_target_without_base_state_is_rejected(tmp_path: Path):
    """#94: an advanced (mid/head) cursor must not replay a suffix into a target
    that has no event history or matching base checkpoint."""
    from hotmem.events import (
        ReplayCursorError,
        issue_replay_cursor,
        replay_with_cursor,
    )

    src = MemoryDB(tmp_path / "src.sqlite")
    try:
        for i in range(1, 4):
            _emit_created_fact(src, i)

        head = issue_replay_cursor(src, position="head").encode()
        mid = issue_replay_cursor(src, seq=1).encode()
        start = issue_replay_cursor(src, position="start").encode()

        for label, cursor in (("head", head), ("mid", mid)):
            target = MemoryDB(tmp_path / f"empty_{label}.sqlite")
            try:
                with pytest.raises(ReplayCursorError) as exc_info:
                    replay_with_cursor(src, target, cursor=cursor)
                assert exc_info.value.reason == "incompatible_base"
                assert target.count() == 0
            finally:
                target.close()

        # A start cursor performs full replay and is accepted into an empty target.
        target = MemoryDB(tmp_path / "empty_start.sqlite")
        try:
            res = replay_with_cursor(src, target, cursor=start)
            assert res.applied == 3
            assert res.completed is True
            assert target.count() == 3
        finally:
            target.close()
    finally:
        src.close()


def test_empty_and_legacy_histories_contract(tmp_path: Path):
    """#94: empty histories replay 0 events cleanly at seq=0; legacy pre-#94
    histories are flagged and governed by allow_legacy_history."""
    from hotmem.events import ReplayCursorError, issue_replay_cursor, replay_with_cursor

    empty_src = MemoryDB(tmp_path / "empty_src.sqlite")
    empty_dst = MemoryDB(tmp_path / "empty_dst.sqlite")
    try:
        c_empty = issue_replay_cursor(empty_src, position="head")
        assert c_empty.seq == 0
        assert c_empty.anchor_event_id == ""
        res = replay_with_cursor(empty_src, empty_dst, cursor=c_empty.encode())
        assert res.applied == 0
        assert res.completed is True
    finally:
        empty_src.close()
        empty_dst.close()

    # Simulate a pre-#94 store that already had events before mount_id existed.
    legacy_path = tmp_path / "legacy_events.sqlite"
    leg_db = MemoryDB(legacy_path)
    _emit_created_fact(leg_db, 1)
    leg_db._conn.execute(
        "DELETE FROM store_meta "
        "WHERE key IN ('mount_id', 'replica_id', 'history_id', 'legacy_history')"
    )
    leg_db.commit()
    leg_db.close()

    reopened = MemoryDB(legacy_path)
    leg_target = MemoryDB(tmp_path / "leg_target.sqlite")
    try:
        assert reopened.mount_identity().legacy_history is True
        c_leg = issue_replay_cursor(reopened, position="start").encode()

        with pytest.raises(ReplayCursorError) as exc_strict:
            replay_with_cursor(reopened, leg_target, cursor=c_leg, allow_legacy_history=False)
        assert exc_strict.value.reason == "legacy_history_unanchored"
        assert leg_target.count() == 0

        res_compat = replay_with_cursor(
            reopened, leg_target, cursor=c_leg, allow_legacy_history=True
        )
        assert res_compat.applied == 1
        assert leg_target.count() == 1
    finally:
        reopened.close()
        leg_target.close()


def test_read_only_store_without_identity_fails_with_actionable_diagnostic(tmp_path: Path):
    """#94: identity cannot be backfilled on a read-only connection; report it."""
    from hotmem.events import ReplayCursorError, issue_replay_cursor

    db_path = tmp_path / "readonly_legacy.sqlite"
    db = MemoryDB(db_path)
    _emit_created_fact(db, 1)
    db._conn.execute(
        "DELETE FROM store_meta "
        "WHERE key IN ('mount_id', 'replica_id', 'history_id', 'legacy_history')"
    )
    db.commit()
    db.close()

    read_only = MemoryDB(db_path, read_only=True)
    try:
        with pytest.raises(ReplayCursorError) as exc_info:
            issue_replay_cursor(read_only)
        assert exc_info.value.reason == "no_persistent_identity"
        assert "writable" in exc_info.value.recovery
    finally:
        read_only.close()

    writable = MemoryDB(db_path)
    try:
        assert issue_replay_cursor(writable).mount_id.startswith("mnt-")
    finally:
        writable.close()


def test_repeating_hydrated_base_cursor_does_not_mutate_metadata(tmp_path: Path, monkeypatch):
    """#94: idempotent reuse includes the hydrated base checkpoint (no writes)."""
    from hotmem.events import replay_with_cursor
    from hotmem.interchange.hydrate import hydrate_package
    from hotmem.interchange.package import write_package

    src = MemoryDB(tmp_path / "idem_src.sqlite")
    target = MemoryDB(tmp_path / "idem_target.sqlite")
    pkg = tmp_path / "idem_pkg"
    try:
        for i in range(1, 3):
            _emit_created_fact(src, i)
        write_package(src, pkg)
        hydrate_package(target, pkg)
        base_cursor = target.get_meta("base_cursor")
        base_fp = target.mount_identity().base_state_fingerprint
        assert base_cursor
        assert target.get_meta("last_replay_cursor") is None

        writes: list[str] = []
        original_set = target.set_meta

        def record_set(key, value, *, _commit=True):
            writes.append(key)
            return original_set(key, value, _commit=_commit)

        monkeypatch.setattr(target, "set_meta", record_set)
        res = replay_with_cursor(src, target)
        assert res.applied == 0
        assert res.completed is True
        assert writes == []
        assert target.get_meta("base_cursor") == base_cursor
        assert target.mount_identity().base_state_fingerprint == base_fp
    finally:
        src.close()
        target.close()


def test_max_events_requires_positive_integer(tmp_path: Path):
    from hotmem.events import replay_with_cursor

    src = MemoryDB(tmp_path / "max_src.sqlite")
    target = MemoryDB(tmp_path / "max_target.sqlite")
    try:
        _emit_created_fact(src, 1)
        for bad in (0, -1, 1.5, True, "2"):
            with pytest.raises(ValueError):
                replay_with_cursor(src, target, max_events=bad)
    finally:
        src.close()
        target.close()


# -- #98 WP1: Versioned reconstructing event envelope & mutation primitives ---


def test_cursor_scope_defaults_explicit_narrow_and_legacy_upgrade(tmp_path: Path):
    """#98 review: new cursors are reconstructing-wide, explicit narrow cursors
    are honored, and unmarked legacy create-only cursors upgrade on replay."""
    from hotmem.events import (
        RECONSTRUCTING_EVENT_TYPES,
        SCOPE_MODE_EXPLICIT,
        SCOPE_MODE_LEGACY,
        SCOPE_MODE_RECONSTRUCTING,
        ReplayCursor,
        ReplayExecutionError,
        decode_cursor,
        issue_replay_cursor,
        replay_with_cursor,
        update_memory_record,
    )

    src = MemoryDB(tmp_path / "scope_src.sqlite")
    target = MemoryDB(tmp_path / "scope_target.sqlite")
    target_legacy = MemoryDB(tmp_path / "scope_target_legacy.sqlite")
    target_narrow = MemoryDB(tmp_path / "scope_target_narrow.sqlite")
    try:
        created = _emit_created_fact(src, 1, namespace="ops")
        mid = created["memory_id"]
        update_memory_record(src, mid, fact_text="scope update fact", importance=0.0)

        cur = issue_replay_cursor(src, position="start", namespace="ops")
        assert cur.event_types == RECONSTRUCTING_EVENT_TYPES
        assert cur.scope_mode == SCOPE_MODE_RECONSTRUCTING
        assert cur.scope["scope_mode"] == SCOPE_MODE_RECONSTRUCTING
        round_tripped = decode_cursor(cur.encode())
        assert round_tripped == cur
        assert round_tripped.event_types == RECONSTRUCTING_EVENT_TYPES

        res = replay_with_cursor(src, target, cursor=cur.encode())
        assert res.applied == 2
        next_cur = decode_cursor(res.cursor)
        assert next_cur.event_types == RECONSTRUCTING_EVENT_TYPES
        assert next_cur.scope_mode == SCOPE_MODE_RECONSTRUCTING

        # An unmarked pre-#98 create-only cursor upgrades to reconstructing on use.
        legacy = ReplayCursor(
            mount_id=cur.mount_id,
            replica_id=cur.replica_id,
            history_id=cur.history_id,
            base_snapshot_id=cur.base_snapshot_id,
            namespace="ops",
            seq=0,
            anchor_event_id="",
        )
        assert legacy.scope_mode == SCOPE_MODE_LEGACY
        legacy_res = replay_with_cursor(src, target_legacy, cursor=legacy.encode())
        assert legacy_res.applied == 2
        assert decode_cursor(legacy_res.cursor).event_types == RECONSTRUCTING_EVENT_TYPES

        # An explicitly issued narrow cursor is not silently widened.
        narrow = issue_replay_cursor(
            src,
            position="start",
            namespace="ops",
            event_types=("memory.created",),
        )
        assert narrow.scope_mode == SCOPE_MODE_EXPLICIT
        with pytest.raises(ReplayExecutionError) as exc_scope:
            replay_with_cursor(src, target_narrow, cursor=narrow.encode())
        assert exc_scope.value.reason == "incomplete_reconstructing_scope"
        assert target_narrow.count() == 0
    finally:
        src.close()
        target.close()
        target_legacy.close()
        target_narrow.close()


def test_reconstructing_vs_observational_event_classification(tmp_path: Path):
    """#98 criteria 1, 2, 5, 11: consumers can distinguish reconstructing
    create/update/delete events from observational events."""
    from hotmem.events import (
        EVENT_PAYLOAD_SCHEMA_VERSION,
        OBSERVATIONAL_EVENT_TYPES,
        RECONSTRUCTING_EVENT_TYPES,
        EventType,
        append_event,
        classify_event,
        delete_memory_record,
        is_reconstructing_event,
        query_events,
        update_memory_record,
    )

    assert set(RECONSTRUCTING_EVENT_TYPES) == {
        EventType.MEMORY_CREATED,
        EventType.MEMORY_UPDATED,
        EventType.MEMORY_DELETED,
    }
    assert RECONSTRUCTING_EVENT_TYPES and not (
        set(RECONSTRUCTING_EVENT_TYPES) & OBSERVATIONAL_EVENT_TYPES
    )

    for etype in RECONSTRUCTING_EVENT_TYPES:
        assert is_reconstructing_event(etype) is True
        assert classify_event(etype) == "reconstructing"
    for etype in OBSERVATIONAL_EVENT_TYPES:
        assert is_reconstructing_event(etype) is False
        assert classify_event(etype) == "observational"

    db = MemoryDB(tmp_path / "classify.sqlite")
    try:
        created_evt = _emit_created_fact(db, 1, namespace="ops")
        mid = created_evt["memory_id"]
        upd_res = update_memory_record(
            db,
            mid,
            fact_text="Updated canonical fact 1",
            importance=0.0,
            schema_version=2,
            reason="refine fact",
        )
        obs_evt = append_event(
            db,
            event_type=EventType.MEMORY_PROMOTION,
            memory_id=mid,
            namespace="ops",
            payload={"from": "HOT", "to": "READY", "reason": "vetted"},
        )
        del_res = delete_memory_record(db, mid, reason="obsolete")

        events = query_events(db, limit=20)["events"]
        assert [e["event_type"] for e in events] == [
            EventType.MEMORY_CREATED,
            EventType.MEMORY_UPDATED,
            EventType.MEMORY_PROMOTION,
            EventType.MEMORY_DELETED,
        ]
        assert [e["reconstructing"] for e in events] == [True, True, False, True]
        assert [e["event_category"] for e in events] == [
            "reconstructing",
            "reconstructing",
            "observational",
            "reconstructing",
        ]
        assert is_reconstructing_event(obs_evt) is False

        ident = db.mount_identity()
        for recon_evt, expected_transition in (
            (events[0], "create"),
            (events[1], "update"),
            (events[3], "delete"),
        ):
            p = recon_evt["payload"]
            assert p["payload_schema_version"] == EVENT_PAYLOAD_SCHEMA_VERSION == 1
            assert p["event_category"] == "reconstructing"
            assert p["transition"] == expected_transition
            assert p["id"] == mid
            assert p["namespace"] == "ops"
            assert p["content_hash"]
            assert len(p["record_fingerprint"]) == 64
            assert p["occurred_at"] == recon_evt["occurred_at"]
            assert p["origin"] == {
                "mount_id": ident.mount_id,
                "replica_id": ident.replica_id,
                "history_id": ident.history_id,
                "runtime_generation": ident.runtime_generation,
            }

        # Verify update payload carries prior-state preconditions and preserves
        # importance=0.0 and schema_version.
        upd_payload = upd_res["event"]["payload"]
        assert upd_payload["importance"] == 0.0
        assert upd_payload["schema_version"] == 2
        assert upd_payload["previous_content_hash"] == created_evt["payload"]["content_hash"]
        assert (
            upd_payload["previous_record_fingerprint"]
            == created_evt["payload"]["record_fingerprint"]
        )

        # Verify delete removed active row and recorded persistent tombstone
        assert db.get_memory(mid) is None
        tombstone = db.get_tombstone(mid)
        assert tombstone is not None
        assert tombstone["memory_id"] == mid
        assert tombstone["namespace"] == "ops"
        assert tombstone["deleted_at_seq"] == del_res["event"]["seq"]
        assert tombstone["delete_event_id"] == del_res["event"]["event_id"]
        assert tombstone["record_fingerprint"] == upd_payload["record_fingerprint"]
        assert tombstone["origin_history_id"] == ident.history_id
    finally:
        db.close()


def test_reconstructing_payload_preserves_all_99_portable_fields(tmp_path: Path):
    """#98 criterion 9: reconstructing payloads preserve all 27 #99 portable
    fields including explicit importance=0.0, schema_version, and file-backed fields."""
    from hotmem.events import _build_memory_created_payload, _event_to_memory_record
    from hotmem.interchange.fingerprint import record_fingerprint

    raw_row = {
        "id": "mem-port-99",
        "identifier": "docs/spec",
        "fact_text": "",
        "embedding": b"",
        "embedding_dim": 0,
        "embedding_model": "",
        "source": "agent://test",
        "importance": 0.0,
        "metadata_json": '{"env":"prod"}',
        "content_hash": "a" * 64,
        "ttl_seconds": 7200,
        "created_at": "2026-11-03T10:00:00Z",
        "updated_at": "2026-11-03T11:00:00Z",
        "namespace": "sec/alpha",
        "tier": "warm",
        "memory_type": "file",
        "source_uri": "docs/spec.md",
        "source_format": "text/markdown",
        "source_checksum": "b" * 64,
        "byte_offset": 128,
        "byte_length": 512,
        "snapshot_id": "snap-01",
        "promotion_state": "READY",
        "promotion_candidate": 1,
        "parent_memory": "mem-parent-01",
        "related_memories": '["mem-rel-01","mem-rel-02"]',
        "tags": '["model:gpt-5","project:hotmem"]',
        "schema_version": 3,
        "fact_summary": "File-backed security specification summary",
        "provenance_json": '{"origin":{"session_id":"s-1"}}',
    }
    payload = _build_memory_created_payload(raw_row)
    assert payload["importance"] == 0.0
    assert payload["schema_version"] == 3
    assert payload["byte_offset"] == 128
    assert payload["byte_length"] == 512
    assert payload["source_checksum"] == "b" * 64

    rec = _event_to_memory_record({"payload": payload})
    assert rec is not None
    assert rec.importance == 0.0
    assert rec.schema_version == 3
    assert rec.byte_offset == 128
    assert rec.byte_length == 512
    assert rec.promotion_state == "READY"
    assert rec.promotion_candidate == 1
    assert record_fingerprint(raw_row) == payload["record_fingerprint"]


# -- #98 WP2: Atomic replay transition engine, idempotency & failure rules ---


def test_replay_target_loading_is_page_scoped(tmp_path: Path):
    """#98 review: replay loads target rows only for ids/identity pairs in the
    current source page instead of materializing the entire target store."""
    from hotmem.events import _load_target_replay_candidates
    from hotmem.interchange.canonical import compute_content_hash

    target = MemoryDB(tmp_path / "bounded_target.sqlite")
    try:
        for idx in range(10):
            ident = f"bulk/{idx}"
            target.insert(
                id=f"bulk-{idx}",
                identifier=ident,
                fact_text=f"bulk fact {idx}",
                embedding=b"",
                content_hash=compute_content_hash(ident, f"bulk fact {idx}"),
                namespace="ops",
            )
        live: dict = {}
        by_hash: dict = {}
        tombs: dict = {}
        watermarks: dict = {}
        _load_target_replay_candidates(
            target,
            [
                {
                    "seq": 1,
                    "event_type": "memory.created",
                    "memory_id": "bulk-3",
                    "namespace": "ops",
                    "payload": {
                        "id": "bulk-3",
                        "namespace": "ops",
                        "content_hash": compute_content_hash("bulk/3", "bulk fact 3"),
                    },
                }
            ],
            live_by_id=live,
            live_id_by_ns_hash=by_hash,
            tombstones_by_id=tombs,
            watermarks_by_id=watermarks,
            loaded_live_ids=set(),
            loaded_pairs=set(),
            loaded_tombstones=set(),
            loaded_watermarks=set(),
            mutated_in_this_run=set(),
        )
        assert set(live) == {"bulk-3"}
        assert set(by_hash) == {("ops", compute_content_hash("bulk/3", "bulk fact 3"))}
    finally:
        target.close()


def test_retry_after_compaction_and_empty_compaction(tmp_path: Path):
    """#98 review: safe retries survive tombstone compaction; empty compaction is a no-op."""
    from hotmem.events import (
        compact_tombstones,
        delete_memory_record,
        update_memory_record,
    )

    db = MemoryDB(tmp_path / "retry_compaction.sqlite")
    try:
        created = _emit_created_fact(db, 1, namespace="ops")
        mid = created["memory_id"]
        update_memory_record(
            db,
            mid,
            fact_text="retry update fact",
            idempotency_key="idem-update-retry",
            caller_id="caller-retry",
        )
        deleted = delete_memory_record(
            db,
            mid,
            reason="retry delete",
            idempotency_key="idem-delete-retry",
            caller_id="caller-retry",
        )
        seq = deleted["deleted_at_seq"]
        db.trim_events_before_seq(seq + 1)
        compact_tombstones(db, through_seq=seq, acked_cursor_seq=seq)
        assert db.get_tombstone(mid) is None

        retried_delete = delete_memory_record(
            db,
            mid,
            reason="retry delete",
            idempotency_key="idem-delete-retry",
            caller_id="caller-retry",
        )
        assert retried_delete["idempotent_replay"] is True
        assert retried_delete["delete_event_id"] == deleted["delete_event_id"]

        retried_update = update_memory_record(
            db,
            mid,
            fact_text="retry update fact",
            idempotency_key="idem-update-retry",
            caller_id="caller-retry",
        )
        assert retried_update["idempotent_replay"] is True
    finally:
        db.close()

    empty = MemoryDB(tmp_path / "empty_compaction.sqlite")
    try:
        _emit_created_fact(empty, 1)
        result = compact_tombstones(empty, through_seq=5)
        assert result == {
            "compacted": 0,
            "remaining": 0,
            "compacted_through_seq": 0,
        }
    finally:
        empty.close()


def test_deleted_private_event_uses_tombstone_policy_classification(tmp_path: Path):
    """#98/#110 review: delete-event disclosure evaluates the deleted row's
    classification metadata instead of defaulting to public."""
    from hotmem.events import _build_memory_created_payload, append_event, delete_memory_record
    from hotmem.interchange.canonical import compute_content_hash
    from hotmem.policy import CallerCredential, PolicyConfig
    from hotmem.runtime import HotMemRuntime

    db_path = tmp_path / "deleted_private.sqlite"
    db = MemoryDB(db_path)
    try:
        mid = "deleted-private-1"
        ident = "ops/private-deleted"
        fact = "private deleted fact"
        db.insert(
            id=mid,
            identifier=ident,
            fact_text=fact,
            embedding=b"",
            content_hash=compute_content_hash(ident, fact),
            namespace="ops/shared",
            metadata_json='{"classification":"private"}',
            tags='["classification:private"]',
        )
        row = db.get_memory(mid)
        assert row is not None
        append_event(
            db,
            event_type="memory.created",
            memory_id=mid,
            namespace="ops/shared",
            payload=_build_memory_created_payload(row),
        )
        delete_memory_record(db, mid, reason="private delete")
        assert db.get_tombstone(mid)["metadata_json"] == '{"classification":"private"}'
    finally:
        db.close()

    policy = PolicyConfig(
        store_id="store-98",
        require_auth=True,
        credentials=[
            CallerCredential.from_token(
                token="tok-private-reader",
                caller_id="private-reader",
                store_id="store-98",
                namespaces=("ops/shared",),
                operations=("read",),
                private_classification_action="omit",
                secret_action="redact",
            )
        ],
    )
    rt = HotMemRuntime(
        db_path=str(db_path),
        store_id="store-98",
        policy=policy,
        base_dir=tmp_path,
    ).open()
    try:
        ctx = rt.resolve_caller(
            token="tok-private-reader",
            session_id="sess-private",
            namespace="ops/shared",
        )
        events = rt.list_events(ctx, limit=20)["events"]
        assert events == []
    finally:
        rt.close()


def test_legacy_create_replay_idempotency_and_dedupe_targets(tmp_path: Path):
    """#98 review: legacy create replay is idempotent without a delete, and
    legacy dedupe targets skip later updates/deletes instead of failing."""
    from hotmem.events import (
        EventType,
        append_event,
        issue_replay_cursor,
        replay_with_cursor,
        update_memory_record,
    )
    from hotmem.interchange.canonical import compute_content_hash

    src = MemoryDB(tmp_path / "legacy_idem_src.sqlite")
    target = MemoryDB(tmp_path / "legacy_idem_target.sqlite")
    try:
        mid = "legacy-idem-1"
        chash = compute_content_hash("legacy/idem", "legacy idempotent fact")
        src.insert(
            id=mid,
            identifier="legacy/idem",
            fact_text="legacy idempotent fact",
            embedding=b"",
            content_hash=chash,
            namespace="ops",
        )
        append_event(
            src,
            event_type=EventType.MEMORY_CREATED,
            memory_id=mid,
            namespace="ops",
            payload={
                "id": mid,
                "identifier": "legacy/idem",
                "fact_text": "legacy idempotent fact",
                "content_hash": chash,
                "namespace": "ops",
            },
        )
        cur = issue_replay_cursor(src, position="start", namespace="ops").encode()
        first = replay_with_cursor(src, target, cursor=cur)
        second = replay_with_cursor(src, target, cursor=cur)
        assert first.applied == 1
        assert second.applied == 0
        assert second.skipped == 1
        assert target.count() == 1
        assert target.get_memory(mid) is not None
    finally:
        src.close()
        target.close()

    src_dedupe = MemoryDB(tmp_path / "legacy_dedupe_src.sqlite")
    target_dedupe = MemoryDB(tmp_path / "legacy_dedupe_target.sqlite")
    try:
        mid = "legacy-dedupe-1"
        chash = compute_content_hash("legacy/dedupe", "legacy dedupe fact")
        src_dedupe.insert(
            id=mid,
            identifier="legacy/dedupe",
            fact_text="legacy dedupe fact",
            embedding=b"",
            content_hash=chash,
            namespace="ops",
        )
        append_event(
            src_dedupe,
            event_type=EventType.MEMORY_CREATED,
            memory_id=mid,
            namespace="ops",
            payload={
                "id": mid,
                "identifier": "legacy/dedupe",
                "fact_text": "legacy dedupe fact",
                "content_hash": chash,
                "namespace": "ops",
            },
        )
        target_dedupe.insert(
            id="existing-other-id",
            identifier="legacy/dedupe",
            fact_text="legacy dedupe fact",
            embedding=b"",
            content_hash=chash,
            namespace="ops",
        )
        dedupe_first = replay_with_cursor(src_dedupe, target_dedupe)
        assert dedupe_first.applied == 0
        assert dedupe_first.skipped == 1
        assert target_dedupe.count() == 1

        update_memory_record(src_dedupe, mid, fact_text="legacy dedupe fact updated")
        dedupe_second = replay_with_cursor(src_dedupe, target_dedupe)
        assert dedupe_second.applied == 0
        assert dedupe_second.skipped == 1
        assert target_dedupe.count() == 1
        assert target_dedupe.get_memory("existing-other-id")["fact_text"] == ("legacy dedupe fact")
    finally:
        src_dedupe.close()
        target_dedupe.close()


def test_replay_create_update_delete_terminal_state_and_idempotency(tmp_path: Path):
    """#98 criteria 5, 6, 7: replay create -> update -> delete into a clean
    compatible runtime to obtain the terminal state without resurrection, and
    replaying the same range twice is idempotent."""
    from hotmem.events import (
        EventType,
        append_event,
        delete_memory_record,
        issue_replay_cursor,
        replay_into,
        replay_with_cursor,
        update_memory_record,
    )
    from hotmem.interchange.fingerprint import record_fingerprint

    src = MemoryDB(tmp_path / "cud_src.sqlite")
    target = MemoryDB(tmp_path / "cud_target.sqlite")
    target_stepped = MemoryDB(tmp_path / "cud_stepped.sqlite")
    try:
        # seq=1: create m1
        e1 = _emit_created_fact(src, 1, namespace="ops")
        m1 = e1["memory_id"]
        # seq=2: update m1 (fact_text + explicit importance=0.0)
        update_memory_record(
            src,
            m1,
            fact_text="Updated fact 1 v2",
            importance=0.0,
            tags=["stage:v2"],
            reason="first update",
        )
        # seq=3: update m1 again (promotion_state, candidate, schema_version)
        update_memory_record(
            src,
            m1,
            promotion_state="READY",
            promotion_candidate=1,
            schema_version=2,
            reason="second update",
        )
        # seq=4: observational event (must not mutate state)
        append_event(
            src,
            event_type=EventType.MEMORY_PROMOTION,
            memory_id=m1,
            namespace="ops",
            payload={"from": "HOT", "to": "READY", "reason": "signal only"},
        )
        # seq=5: create m2
        e5 = _emit_created_fact(src, 2, namespace="ops")
        m2 = e5["memory_id"]
        # seq=6: update m2
        update_memory_record(
            src,
            m2,
            fact_text="Surviving fact 2 updated",
            importance=0.0,
            parent_memory=m1,
            related_memories=[m1],
            schema_version=2,
        )
        # seq=7: delete m1 (tombstone)
        del_m1 = delete_memory_record(src, m1, reason="superseded by m2")

        start_cursor = issue_replay_cursor(src, position="start", namespace="ops").encode()

        # 1. Full replay into clean target.
        res1 = replay_with_cursor(src, target, cursor=start_cursor)
        assert res1.applied == 6
        assert res1.skipped == 0
        assert res1.events_scanned == 7
        assert res1.completed is True

        # m1 is absent (deleted, not resurrected) and has a persistent tombstone.
        assert target.get_memory(m1) is None
        tomb = target.get_tombstone(m1)
        assert tomb is not None
        assert tomb["memory_id"] == m1
        assert tomb["namespace"] == "ops"
        assert tomb["deleted_at_seq"] == del_m1["deleted_at_seq"] == 7
        assert tomb["delete_event_id"] == del_m1["delete_event_id"]

        # m2 is present with exact terminal portable state matching src.
        assert target.count() == 1
        src_m2 = src.get_memory(m2)
        tgt_m2 = target.get_memory(m2)
        assert src_m2 is not None and tgt_m2 is not None
        assert record_fingerprint(tgt_m2) == record_fingerprint(src_m2)
        assert tgt_m2["fact_text"] == "Surviving fact 2 updated"
        assert tgt_m2["importance"] == 0.0
        assert tgt_m2["schema_version"] == 2
        assert tgt_m2["parent_memory"] == m1

        # 2. Replaying the exact same range a second time from start_cursor is idempotent
        # (applied == 0) and does NOT resurrect m1 or duplicate m2.
        res2 = replay_with_cursor(src, target, cursor=start_cursor)
        assert res2.applied == 0
        assert res2.skipped == 6
        assert res2.events_scanned == 7
        assert res2.completed is True
        assert target.get_memory(m1) is None
        assert target.count() == 1
        assert record_fingerprint(target.get_memory(m2)) == record_fingerprint(src_m2)

        # Replaying from the completed head cursor is also a no-op.
        assert replay_into(src, target, cursor=res1.cursor) == 0

        # 3. Stepped replay (max_events=2) reaches the exact same terminal state,
        # and re-running any intermediate cursor is also idempotent without resurrection.
        step_cur = start_cursor
        step_cursors = [step_cur]
        while True:
            step_res = replay_with_cursor(src, target_stepped, cursor=step_cur, max_events=2)
            step_cur = step_res.cursor
            step_cursors.append(step_cur)
            if step_res.completed:
                break

        assert target_stepped.get_memory(m1) is None
        assert target_stepped.get_tombstone(m1) is not None
        assert target_stepped.count() == 1
        assert record_fingerprint(target_stepped.get_memory(m2)) == record_fingerprint(src_m2)

        # Replaying from an intermediate cursor (where m1 was still live at seq=2)
        # into target_stepped (where m1 is already tombstoned at seq=7) must NOT
        # resurrect m1.
        mid_repeat = replay_with_cursor(src, target_stepped, cursor=step_cursors[1])
        assert mid_repeat.applied == 0
        assert target_stepped.get_memory(m1) is None
        assert target_stepped.count() == 1
    finally:
        src.close()
        target.close()
        target_stepped.close()


def test_lifecycle_promotion_mutations_replay_as_reconstructing_updates(tmp_path: Path):
    """#98 review: promotion/candidate portable state replay via memory.updated
    while the promotion/candidate signal events remain observational."""
    from hotmem.events import EventType, is_reconstructing_event, query_events, replay_with_cursor
    from hotmem.interchange.fingerprint import record_fingerprint
    from hotmem.lifecycle import mark_candidate, transition

    src = MemoryDB(tmp_path / "lifecycle_src.sqlite")
    target = MemoryDB(tmp_path / "lifecycle_target.sqlite")
    target_silent = MemoryDB(tmp_path / "lifecycle_target_silent.sqlite")
    try:
        created = _emit_created_fact(src, 1, namespace="ops")
        mid = created["memory_id"]
        transition(src, mid, "READY", reason="vetted", actor="analyst")
        mark_candidate(src, mid, True, reason="strong lead")
        transition(src, mid, "PROMOTED", emit_event=False)

        source_row = src.get_memory(mid)
        assert source_row is not None

        res = replay_with_cursor(src, target)
        target_row = target.get_memory(mid)
        assert target_row is not None
        assert res.applied == 4
        assert target_row["promotion_state"] == "PROMOTED"
        assert target_row["promotion_candidate"] == 1
        assert target_row["updated_at"] == source_row["updated_at"]
        assert record_fingerprint(target_row) == record_fingerprint(source_row)

        events = query_events(src, limit=20)["events"]
        assert [e["event_type"] for e in events] == [
            EventType.MEMORY_CREATED,
            EventType.MEMORY_UPDATED,
            EventType.MEMORY_PROMOTION,
            EventType.MEMORY_UPDATED,
            EventType.MEMORY_CANDIDATE,
            EventType.MEMORY_UPDATED,
        ]
        assert [e["reconstructing"] for e in events] == [
            True,
            True,
            False,
            True,
            False,
            True,
        ]
        assert is_reconstructing_event(events[2]) is False

        silent_replay = replay_with_cursor(src, target_silent)
        silent_row = target_silent.get_memory(mid)
        assert silent_row is not None
        assert silent_replay.applied == 4
        assert silent_row["promotion_state"] == "PROMOTED"
        assert silent_row["promotion_candidate"] == 1
        assert record_fingerprint(silent_row) == record_fingerprint(source_row)
    finally:
        src.close()
        target.close()
        target_silent.close()


def test_observational_events_are_non_reconstructing_and_rejected_in_cursor_scope(
    tmp_path: Path,
):
    """#98 criteria 5 & 11: observational events do not reconstruct state, and
    cursors requesting observational event_types are rejected."""
    from hotmem.events import (
        OBSERVATIONAL_EVENT_TYPES,
        ReplayCursor,
        ReplayCursorError,
        append_event,
        replay_with_cursor,
        validate_replay_cursor,
    )
    from hotmem.interchange.fingerprint import record_fingerprint

    src = MemoryDB(tmp_path / "obs_src.sqlite")
    target = MemoryDB(tmp_path / "obs_target.sqlite")
    try:
        created = _emit_created_fact(src, 1)
        mid = created["memory_id"]
        initial_fp = record_fingerprint(src.get_memory(mid))

        for etype in sorted(OBSERVATIONAL_EVENT_TYPES):
            append_event(
                src,
                event_type=etype,
                memory_id=mid,
                payload={"id": mid, "fact_text": "OBSERVATIONAL SHOULD NOT APPLY"},
            )

        res = replay_with_cursor(src, target)
        assert res.applied == 1
        assert res.events_scanned == 1 + len(OBSERVATIONAL_EVENT_TYPES)
        assert record_fingerprint(target.get_memory(mid)) == initial_fp

        ident = src.mount_identity()
        bad_cursor = ReplayCursor(
            mount_id=ident.mount_id,
            replica_id=ident.replica_id,
            history_id=ident.history_id,
            event_types=("memory.created", "memory.promotion"),
            seq=0,
            anchor_event_id="",
        ).encode()
        with pytest.raises(ReplayCursorError) as exc_info:
            validate_replay_cursor(src, bad_cursor)
        assert exc_info.value.reason == "non_reconstructing_event_type"
    finally:
        src.close()
        target.close()


def test_replay_pre_mutation_failure_and_atomicity_guarantees(tmp_path: Path):
    """#98 criteria 8 & 12: missing base, unknown schema version, invalid order,
    resurrection attempts, and identity mismatches fail before partial application."""
    from hotmem.events import (
        EventType,
        ReplayExecutionError,
        _build_memory_created_payload,
        _build_memory_deleted_payload,
        _build_memory_updated_payload,
        append_event,
        apply_event_range,
        delete_memory_record,
        issue_replay_cursor,
        replay_with_cursor,
        update_memory_record,
    )

    # 1. Missing target record (update or delete after valid create of another record)
    # must fail before partial application (m1 is NOT inserted into target).
    for bad_op in ("update_missing", "delete_missing"):
        src = MemoryDB(tmp_path / f"{bad_op}_src.sqlite")
        target = MemoryDB(tmp_path / f"{bad_op}_target.sqlite")
        try:
            e1 = _emit_created_fact(src, 1)
            row1 = src.get_memory(e1["memory_id"])
            assert row1 is not None
            ghost_row = {**row1, "id": "mem-ghost-9999"}
            if bad_op == "update_missing":
                append_event(
                    src,
                    event_type=EventType.MEMORY_UPDATED,
                    memory_id="mem-ghost-9999",
                    payload=_build_memory_updated_payload(ghost_row, before_record=ghost_row),
                )
            else:
                append_event(
                    src,
                    event_type=EventType.MEMORY_DELETED,
                    memory_id="mem-ghost-9999",
                    payload=_build_memory_deleted_payload(ghost_row),
                )
            with pytest.raises(ReplayExecutionError) as exc_missing:
                replay_with_cursor(src, target)
            assert exc_missing.value.reason == "missing_target_record"
            assert exc_missing.value.event_seq == 2
            assert target.count() == 0
            assert target.list_tombstones() == []
        finally:
            src.close()
            target.close()

    # 2. Unknown or missing payload_schema_version fails before partial application.
    for ver_case, bad_payload_mod, expected_reason in (
        ("future_v99", {"payload_schema_version": 99}, "unsupported_payload_version"),
        ("zero_v0", {"payload_schema_version": 0}, "unsupported_payload_version"),
        ("bool_ver", {"payload_schema_version": True}, "unsupported_payload_version"),
        ("str_ver", {"payload_schema_version": "1"}, "unsupported_payload_version"),
    ):
        src = MemoryDB(tmp_path / f"{ver_case}_src.sqlite")
        target = MemoryDB(tmp_path / f"{ver_case}_target.sqlite")
        try:
            e1 = _emit_created_fact(src, 1)
            row1 = src.get_memory(e1["memory_id"])
            assert row1 is not None
            bad_p = {**_build_memory_updated_payload(row1, before_record=row1), **bad_payload_mod}
            append_event(
                src,
                event_type=EventType.MEMORY_UPDATED,
                memory_id=row1["id"],
                payload=bad_p,
            )
            with pytest.raises(ReplayExecutionError) as exc_ver:
                replay_with_cursor(src, target)
            assert exc_ver.value.reason == expected_reason
            assert target.count() == 0
        finally:
            src.close()
            target.close()

    # Update/delete missing payload_schema_version entirely also fails closed.
    src_no_ver = MemoryDB(tmp_path / "no_ver_src.sqlite")
    target_no_ver = MemoryDB(tmp_path / "no_ver_target.sqlite")
    try:
        e1 = _emit_created_fact(src_no_ver, 1)
        row1 = src_no_ver.get_memory(e1["memory_id"])
        assert row1 is not None
        p_no_ver = _build_memory_deleted_payload(row1)
        del p_no_ver["payload_schema_version"]
        append_event(
            src_no_ver,
            event_type=EventType.MEMORY_DELETED,
            memory_id=row1["id"],
            payload=p_no_ver,
        )
        with pytest.raises(ReplayExecutionError) as exc_no_ver:
            replay_with_cursor(src_no_ver, target_no_ver)
        assert exc_no_ver.value.reason == "missing_payload_version"
        assert target_no_ver.count() == 0
    finally:
        src_no_ver.close()
        target_no_ver.close()

    # 3. Invalid transition order after tombstone:
    #    - create after delete -> tombstoned_record_resurrection
    #    - update after delete -> tombstoned_record_mutation
    #    - delete after delete -> already_tombstoned
    for post_del_case, expected_reason in (
        ("resurrect_create", "tombstoned_record_resurrection"),
        ("mutate_deleted", "tombstoned_record_mutation"),
        ("double_delete", "already_tombstoned"),
    ):
        src = MemoryDB(tmp_path / f"{post_del_case}_src.sqlite")
        target = MemoryDB(tmp_path / f"{post_del_case}_target.sqlite")
        try:
            e1 = _emit_created_fact(src, 1)
            mid = e1["memory_id"]
            row1 = src.get_memory(mid)
            assert row1 is not None
            delete_memory_record(src, mid, reason="initial delete")
            if post_del_case == "resurrect_create":
                append_event(
                    src,
                    event_type=EventType.MEMORY_CREATED,
                    memory_id=mid,
                    payload=_build_memory_created_payload(row1),
                )
            elif post_del_case == "mutate_deleted":
                append_event(
                    src,
                    event_type=EventType.MEMORY_UPDATED,
                    memory_id=mid,
                    payload=_build_memory_updated_payload(row1, before_record=row1),
                )
            else:
                append_event(
                    src,
                    event_type=EventType.MEMORY_DELETED,
                    memory_id=mid,
                    payload=_build_memory_deleted_payload(row1),
                )
            with pytest.raises(ReplayExecutionError) as exc_order:
                replay_with_cursor(src, target)
            assert exc_order.value.reason == expected_reason
            assert target.count() == 0
            assert target.list_tombstones() == []
        finally:
            src.close()
            target.close()

    # 4. Non-monotonic sequence order in apply_event_range fails before mutation.
    src_ord = MemoryDB(tmp_path / "ord_src.sqlite")
    target_ord = MemoryDB(tmp_path / "ord_target.sqlite")
    try:
        ev1 = _emit_created_fact(src_ord, 1)
        ev2 = _emit_created_fact(src_ord, 2)
        with pytest.raises(ReplayExecutionError) as exc_seq:
            apply_event_range(target_ord, [ev2, ev1])
        assert exc_seq.value.reason == "invalid_event_order"
        assert target_ord.count() == 0
    finally:
        src_ord.close()
        target_ord.close()

    # 5. Identity & base-state mismatches (tampered content_hash, wrong previous_content_hash,
    #    envelope/payload id mismatch, origin history mismatch, incomplete scope).
    src_id = MemoryDB(tmp_path / "id_mismatch_src.sqlite")
    target_id = MemoryDB(tmp_path / "id_mismatch_target.sqlite")
    try:
        e1 = _emit_created_fact(src_id, 1, namespace="ops")
        mid = e1["memory_id"]
        row1 = src_id.get_memory(mid)
        assert row1 is not None

        # Wrong previous_content_hash on update fails with base_state_mismatch.
        from hotmem.interchange.canonical import compute_content_hash

        mut_row1 = {
            **row1,
            "fact_text": "updated text with wrong prior hash",
            "content_hash": compute_content_hash(
                row1["identifier"], "updated text with wrong prior hash"
            ),
        }
        bad_upd = _build_memory_updated_payload(mut_row1, before_record=row1)
        bad_upd["previous_content_hash"] = "f" * 64
        bad_upd["origin"] = e1["payload"]["origin"]
        with pytest.raises(ReplayExecutionError) as exc_base:
            apply_event_range(
                target_id,
                [
                    e1,
                    {
                        "seq": 2,
                        "event_id": "evt-bad-base",
                        "memory_id": mid,
                        "namespace": "ops",
                        "event_type": EventType.MEMORY_UPDATED,
                        "occurred_at": "2026-11-03T12:00:00Z",
                        "payload": bad_upd,
                    },
                ],
            )
        assert exc_base.value.reason == "base_state_mismatch"
        assert target_id.count() == 0

        # Envelope memory_id != payload.id fails with identity_mismatch.
        with pytest.raises(ReplayExecutionError) as exc_env:
            apply_event_range(
                target_id,
                [
                    {
                        **e1,
                        "memory_id": "different-envelope-id",
                    }
                ],
            )
        assert exc_env.value.reason == "identity_mismatch"
        assert target_id.count() == 0

        # Restricted event_types=("memory.created",) when range contains update/delete
        # fails with incomplete_reconstructing_scope.
        update_memory_record(src_id, mid, fact_text="updated fact")
        c_narrow = issue_replay_cursor(
            src_id,
            position="start",
            namespace="ops",
            event_types=(EventType.MEMORY_CREATED,),
        ).encode()
        with pytest.raises(ReplayExecutionError) as exc_narrow:
            replay_with_cursor(
                src_id,
                target_id,
                cursor=c_narrow,
                event_types=(EventType.MEMORY_CREATED,),
            )
        assert exc_narrow.value.reason == "incomplete_reconstructing_scope"
        assert target_id.count() == 0
    finally:
        src_id.close()
        target_id.close()


def test_v1_envelope_preconditions_category_and_unknown_event_rejection(tmp_path: Path):
    """#98 review: v1 update/delete preconditions, origin/fingerprint identity,
    category integrity, and the documented unknown-event fail-closed policy."""
    from hotmem.events import (
        EventType,
        ReplayExecutionError,
        _build_memory_created_payload,
        _build_memory_deleted_payload,
        _build_memory_updated_payload,
        append_event,
        apply_event_range,
        replay_with_cursor,
    )

    def _seed(db: MemoryDB, mid: str = "env-1") -> tuple[dict, dict]:
        created = _emit_created_fact(db, 1, namespace="ops")
        row = db.get_memory(created["memory_id"])
        assert row is not None
        return created, row

    # Update missing previous_* / record_fingerprint / origin is rejected.
    for strip_keys, expected in (
        (("previous_content_hash", "previous_record_fingerprint"), "malformed_event_payload"),
        (("record_fingerprint",), "malformed_event_payload"),
        (("origin",), "malformed_event_payload"),
    ):
        src = MemoryDB(tmp_path / f"v1_missing_{strip_keys[0]}.sqlite")
        target = MemoryDB(tmp_path / f"v1_missing_target_{strip_keys[0]}.sqlite")
        try:
            created, row = _seed(src)
            after = {**row, "fact_text": "precondition update", "content_hash": "e" * 64}
            payload = _build_memory_updated_payload(after, before_record=row)
            for key in strip_keys:
                payload.pop(key, None)
            with pytest.raises(ReplayExecutionError) as exc:
                apply_event_range(
                    target,
                    [
                        created,
                        {
                            "seq": 2,
                            "event_id": "evt-precondition",
                            "memory_id": row["id"],
                            "namespace": "ops",
                            "event_type": EventType.MEMORY_UPDATED,
                            "occurred_at": "2026-11-03T12:00:00Z",
                            "payload": payload,
                        },
                    ],
                )
            assert exc.value.reason == expected
            assert target.count() == 0
        finally:
            src.close()
            target.close()

    # Delete identifier, content hash, and record fingerprint are mandatory and identity-checked.
    src_del = MemoryDB(tmp_path / "v1_del_src.sqlite")
    target_del = MemoryDB(tmp_path / "v1_del_target.sqlite")
    try:
        created, row = _seed(src_del, "env-del")
        delete_payload = _build_memory_deleted_payload(row)
        delete_payload["identifier"] = "wrong/identifier"
        append_event(
            src_del,
            event_type=EventType.MEMORY_DELETED,
            memory_id=row["id"],
            namespace="ops",
            payload=delete_payload,
        )
        with pytest.raises(ReplayExecutionError) as exc_del:
            replay_with_cursor(src_del, target_del)
        assert exc_del.value.reason == "identity_mismatch"
        assert target_del.count() == 0
    finally:
        src_del.close()
        target_del.close()

    # A reconstructing event cannot downgrade itself to observational.
    src_cat = MemoryDB(tmp_path / "v1_cat_src.sqlite")
    target_cat = MemoryDB(tmp_path / "v1_cat_target.sqlite")
    try:
        created, row = _seed(src_cat, "env-cat")
        payload = _build_memory_created_payload(row)
        payload["event_category"] = "observational"
        append_event(
            src_cat,
            event_type=EventType.MEMORY_CREATED,
            memory_id=row["id"],
            namespace="ops",
            payload=payload,
        )
        with pytest.raises(ReplayExecutionError) as exc_cat:
            replay_with_cursor(src_cat, target_cat)
        assert exc_cat.value.reason == "malformed_event_payload"
        assert target_cat.count() == 0
    finally:
        src_cat.close()
        target_cat.close()

    # Unknown event types fail closed by contract rather than silently applying or hiding state.
    src_unknown = MemoryDB(tmp_path / "v1_unknown_src.sqlite")
    target_unknown = MemoryDB(tmp_path / "v1_unknown_target.sqlite")
    try:
        _seed(src_unknown, "env-unknown")
        append_event(
            src_unknown,
            event_type="memory.archived",
            memory_id="env-unknown",
            namespace="ops",
            payload={"id": "env-unknown"},
        )
        with pytest.raises(ReplayExecutionError) as exc_unknown:
            replay_with_cursor(src_unknown, target_unknown)
        assert exc_unknown.value.reason == "unsupported_event_type"
        assert target_unknown.count() == 0
    finally:
        src_unknown.close()
        target_unknown.close()


def test_file_backed_update_uses_canonical_reference_identity(tmp_path: Path):
    """#98/#100 review: file-backed updates use the canonical reference hash,
    preserve dedupe identity, and replay validates relative reference hashes."""
    from hotmem.events import (
        _build_memory_updated_payload,
        append_event,
        replay_with_cursor,
        update_memory_record,
    )
    from hotmem.memory import (
        FileRef,
        add_file_backed,
        compute_file_content_hash,
        find_existing_file_record,
    )

    backing = tmp_path / "doc.txt"
    backing.write_text("0123456789abcdefghijklmnopqrstuvwxyz", encoding="utf-8")
    src = MemoryDB(tmp_path / "file_identity_src.sqlite")
    target = MemoryDB(tmp_path / "file_identity_target.sqlite")
    try:
        ref = FileRef(
            source_uri="doc.txt",
            byte_offset=0,
            byte_length=10,
            source_format="text/plain",
            source_checksum="a" * 64,
        )
        mid, initial_hash = add_file_backed(
            src,
            "docs/doc",
            ref,
            base_dir=str(tmp_path),
            summary="initial file summary",
        )
        assert initial_hash == compute_file_content_hash("docs/doc", ref, base_dir=str(tmp_path))
        from hotmem.events import _build_memory_created_payload

        initial_row = src.get_memory(mid)
        assert initial_row is not None
        append_event(
            src,
            event_type="memory.created",
            memory_id=mid,
            namespace=initial_row["namespace"],
            payload=_build_memory_created_payload(initial_row),
        )

        update_memory_record(
            src,
            mid,
            byte_offset=5,
            byte_length=20,
            fact_summary="updated file summary",
            source_checksum="b" * 64,
            base_dir=str(tmp_path),
        )
        row = src.get_memory(mid)
        assert row is not None
        new_ref = FileRef(
            source_uri=row["source_uri"],
            byte_offset=row["byte_offset"],
            byte_length=row["byte_length"],
            source_format=row["source_format"],
            source_checksum=row["source_checksum"],
        )
        expected_hash = compute_file_content_hash(
            row["identifier"], new_ref, base_dir=str(tmp_path)
        )
        assert row["content_hash"] == expected_hash
        assert (
            find_existing_file_record(
                src, row["namespace"], row["identifier"], new_ref, base_dir=str(tmp_path)
            )
            is not None
        )
        assert (
            add_file_backed(
                src,
                row["identifier"],
                new_ref,
                base_dir=str(tmp_path),
                summary="updated file summary",
            )[0]
            == mid
        )

        res = replay_with_cursor(src, target)
        assert res.applied == 2
        replayed = target.get_memory(mid)
        assert replayed is not None
        assert replayed["content_hash"] == expected_hash
        assert replayed["byte_offset"] == 5
        assert replayed["byte_length"] == 20
        assert replayed["source_checksum"] == "b" * 64

        tampered_after = {
            **row,
            "content_hash": "f" * 64,
        }
        tampered = _build_memory_updated_payload(tampered_after, before_record=row)
        append_event(
            src,
            event_type="memory.updated",
            memory_id=mid,
            namespace=row["namespace"],
            payload=tampered,
        )
        with pytest.raises(Exception) as exc_hash:
            replay_with_cursor(src, target, cursor=res.cursor)
        assert getattr(exc_hash.value, "reason", "") == "identity_mismatch"
        assert target.get_memory(mid)["content_hash"] == expected_hash
    finally:
        src.close()
        target.close()


def test_legacy_created_events_and_file_backed_transitions_replay_cleanly(tmp_path: Path):
    """#98 criteria 9 & 12: legacy memory.created events (no payload_schema_version)
    and file-backed record updates/deletes replay deterministically."""
    from hotmem.events import (
        EventType,
        ReplayExecutionError,
        _build_memory_updated_payload,
        append_event,
        delete_memory_record,
        replay_with_cursor,
        update_memory_record,
    )
    from hotmem.interchange.canonical import compute_content_hash
    from hotmem.memory import FileRef, compute_file_content_hash

    src = MemoryDB(tmp_path / "legacy_mix_src.sqlite")
    target = MemoryDB(tmp_path / "legacy_mix_target.sqlite")
    try:
        # 1. Insert a legacy memory.created event (no payload_schema_version, no origin).
        mid_leg = "mem-legacy-01"
        chash_leg = compute_content_hash("legacy/topic", "Legacy fact v0")
        src.insert(
            id=mid_leg,
            identifier="legacy/topic",
            fact_text="Legacy fact v0",
            embedding=b"",
            content_hash=chash_leg,
            namespace="ops",
        )
        append_event(
            src,
            event_type=EventType.MEMORY_CREATED,
            memory_id=mid_leg,
            namespace="ops",
            payload={
                "id": mid_leg,
                "identifier": "legacy/topic",
                "fact_text": "Legacy fact v0",
                "content_hash": chash_leg,
                "namespace": "ops",
            },
        )
        # Follow with a v1 update on the legacy-created record.
        update_memory_record(
            src,
            mid_leg,
            fact_text="Upgraded legacy fact v1",
            importance=0.0,
            schema_version=2,
        )

        # 2. Insert a file-backed record, update its byte window/summary, then delete leg.
        mid_file = "mem-file-01"
        file_chash = compute_file_content_hash(
            "docs/runbook",
            FileRef(
                source_uri="docs/runbook.md",
                byte_offset=0,
                byte_length=256,
                source_format="text/markdown",
                source_checksum="c" * 64,
            ),
        )
        src.insert_file_backed(
            id=mid_file,
            identifier="docs/runbook",
            source_uri="docs/runbook.md",
            source_format="text/markdown",
            source_checksum="c" * 64,
            byte_offset=0,
            byte_length=256,
            fact_summary="Initial file summary",
            embedding=b"",
            content_hash=file_chash,
            namespace="ops",
        )
        file_row = src.get_memory(mid_file)
        assert file_row is not None
        from hotmem.events import _build_memory_created_payload

        append_event(
            src,
            event_type=EventType.MEMORY_CREATED,
            memory_id=mid_file,
            namespace="ops",
            payload=_build_memory_created_payload(file_row),
        )
        update_memory_record(
            src,
            mid_file,
            byte_offset=64,
            byte_length=512,
            fact_summary="Updated file summary",
            source_checksum="d" * 64,
        )
        delete_memory_record(src, mid_leg, reason="retired legacy record")

        res = replay_with_cursor(src, target, namespace="ops")
        assert res.applied == 5
        assert target.get_memory(mid_leg) is None
        assert target.get_tombstone(mid_leg) is not None
        replayed_file = target.get_memory(mid_file)
        assert replayed_file is not None
        assert replayed_file["memory_type"] == "file"
        assert replayed_file["source_uri"] == "docs/runbook.md"
        assert replayed_file["byte_offset"] == 64
        assert replayed_file["byte_length"] == 512
        assert replayed_file["source_checksum"] == "d" * 64
        assert replayed_file["fact_summary"] == "Updated file summary"

        # Invalid file-backed field (negative byte_offset) in a replayed update fails closed.
        bad_file_upd = _build_memory_updated_payload(replayed_file, before_record=replayed_file)
        bad_file_upd["byte_offset"] = -5
        append_event(
            src,
            event_type=EventType.MEMORY_UPDATED,
            memory_id=mid_file,
            namespace="ops",
            payload=bad_file_upd,
        )
        with pytest.raises(ReplayExecutionError) as exc_bad_file:
            replay_with_cursor(src, target, cursor=res.cursor)
        assert exc_bad_file.value.reason == "malformed_event_payload"
        assert target.get_memory(mid_file)["byte_offset"] == 64
    finally:
        src.close()
        target.close()


# -- #98 WP3: Tombstone retention & compaction preconditions ------------------


def test_hydration_and_history_replacement_reconcile_replay_state(tmp_path: Path):
    """#98 review: authoritative hydration clears stale tombstones/watermarks,
    and history replacement clears replay state while skipping old audit events."""
    from hotmem.events import (
        compact_tombstones,
        delete_memory_record,
        issue_replay_cursor,
        replay_with_cursor,
        update_memory_record,
    )
    from hotmem.snapshot import hydrate, snapshot

    src = MemoryDB(tmp_path / "restore_src.sqlite")
    snap_dir = tmp_path / "restore_snap"
    try:
        created = _emit_created_fact(src, 1, namespace="ops")
        mid = created["memory_id"]
        snapshot(src, snap_dir)
        deleted = delete_memory_record(src, mid, reason="restore probe")
        src.trim_events_before_seq(deleted["deleted_at_seq"] + 1)
        assert src.get_tombstone(mid) is not None

        hydrate(src, snap_dir)
        assert src.get_memory(mid) is not None
        assert src.get_tombstone(mid) is None
        compaction = compact_tombstones(
            src,
            through_seq=deleted["deleted_at_seq"],
            acked_cursor_seq=deleted["deleted_at_seq"],
        )
        assert compaction["compacted"] == 0
    finally:
        src.close()

    history_src = MemoryDB(tmp_path / "history_src.sqlite")
    history_target = MemoryDB(tmp_path / "history_target.sqlite")
    try:
        old = _emit_created_fact(history_src, 1, namespace="ops")
        old_mid = old["memory_id"]
        update_memory_record(history_src, old_mid, fact_text="old history fact")
        delete_memory_record(history_src, old_mid, reason="old history delete")
        assert history_src.list_tombstones()
        history_src.replace_history(keep_mount_id=True)
        assert history_src.list_tombstones() == []
        assert history_src.get_replay_watermarks() == {}

        new = _emit_created_fact(history_src, 2, namespace="ops")
        new_mid = new["memory_id"]
        cur = issue_replay_cursor(history_src, position="start", namespace="ops").encode()
        res = replay_with_cursor(history_src, history_target, cursor=cur)
        assert res.applied == 1
        assert history_target.count() == 1
        assert history_target.get_memory(new_mid) is not None
        assert history_target.get_memory(old_mid) is None
    finally:
        history_src.close()
        history_target.close()


def test_tombstone_retention_and_compaction_preconditions(tmp_path: Path):
    """#98 criteria 4 & 10: event trimming retains tombstones; tombstone
    compaction enforces trimmed-event, acked-cursor, and no-live-row
    preconditions and advances compacted_tombstones_through_seq."""
    from hotmem.events import (
        ReplayCursor,
        ReplayCursorError,
        TombstoneCompactionError,
        compact_tombstones,
        delete_memory_record,
        update_memory_record,
        validate_replay_cursor,
    )

    db = MemoryDB(tmp_path / "compact.sqlite")
    try:
        # Create and delete m1 (seq=1 create, seq=2 update, seq=3 delete)
        e1 = _emit_created_fact(db, 1, namespace="ops")
        m1 = e1["memory_id"]
        update_memory_record(db, m1, fact_text="m1 updated before delete")
        d1 = delete_memory_record(db, m1, reason="obsolete m1")
        assert d1["deleted_at_seq"] == 3

        # Create and delete m2 (seq=4 create, seq=5 delete)
        e2 = _emit_created_fact(db, 2, namespace="ops")
        m2 = e2["memory_id"]
        d2 = delete_memory_record(db, m2, reason="obsolete m2")
        assert d2["deleted_at_seq"] == 5

        # Create m3 (seq=6 create, remains live)
        _emit_created_fact(db, 3, namespace="ops")

        # 1. Precondition: cannot compact tombstones while pre-delete events remain in events.
        with pytest.raises(TombstoneCompactionError) as exc_untrimmed:
            compact_tombstones(db, through_seq=3)
        assert exc_untrimmed.value.reason == "events_not_trimmed_through_tombstone"
        assert len(db.list_tombstones()) == 2

        # Non-strict mode clamps to trimmed_through_seq (0) and compacts 0.
        res_clamped = compact_tombstones(db, through_seq=3, strict=False)
        assert res_clamped["compacted"] == 0
        assert res_clamped["remaining"] == 2

        # 2. Event trimming through seq=3 (trim_events_before_seq(4)) removes events 1..3
        #    but MUST retain tombstones in memory_tombstones!
        trimmed_count = db.trim_events_before_seq(4)
        assert trimmed_count == 3
        assert db.event_log_bounds()["trimmed_through_seq"] == 3
        assert db.get_tombstone(m1) is not None
        assert db.get_tombstone(m2) is not None

        # 3. Precondition: if acked_cursor_seq < through_seq, strict compaction is rejected.
        with pytest.raises(TombstoneCompactionError) as exc_unacked:
            compact_tombstones(db, through_seq=3, acked_cursor_seq=2)
        assert exc_unacked.value.reason == "unacknowledged_tombstone_horizon"
        assert db.get_tombstone(m1) is not None

        # 4. Precondition: if a rogue live row with id=m1 exists in memories, compaction fails.
        db.insert(
            id=m1,
            identifier="rogue/m1",
            fact_text="rogue live row",
            embedding=b"",
            content_hash="9" * 64,
            namespace="ops",
        )
        with pytest.raises(TombstoneCompactionError) as exc_live:
            compact_tombstones(db, through_seq=3, acked_cursor_seq=3)
        assert exc_live.value.reason == "live_record_conflict"
        db.delete_memory_row(m1)

        # 5. All preconditions met for through_seq=3 (trimmed_through_seq=3, acked_cursor_seq=4):
        #    m1 tombstone (deleted_at_seq=3) is compacted; m2 tombstone (deleted_at_seq=5) remains!
        comp_res = compact_tombstones(db, through_seq=3, acked_cursor_seq=4)
        assert comp_res == {
            "compacted": 1,
            "remaining": 1,
            "compacted_through_seq": 3,
        }
        assert db.get_tombstone(m1) is None
        assert db.get_tombstone(m2) is not None
        assert int(db.get_meta("compacted_tombstones_through_seq") or 0) == 3

        # 6. Any cursor prior to compacted_tombstones_through_seq (including seq=0 start cursor)
        #    is rejected by validate_replay_cursor so compacted tombstones can never be bypassed.
        ident = db.mount_identity()
        stale_start = ReplayCursor(
            mount_id=ident.mount_id,
            replica_id=ident.replica_id,
            history_id=ident.history_id,
            seq=0,
            anchor_event_id="",
        ).encode()
        with pytest.raises(ReplayCursorError) as exc_stale:
            validate_replay_cursor(db, stale_start)
        assert exc_stale.value.reason == "stale_base"
    finally:
        db.close()
