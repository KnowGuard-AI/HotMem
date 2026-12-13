"""Acceptance tests for #166 -- explicit current and historical memory views.

Correcting a fact must not leave the superseded claim presented as current.
The default view (``view="current"``) shows correction heads only; the
explicit historical view (``view="history"``) shows every version with its
lineage (``current``, ``supersedes``, ``superseded_by``) and timestamps.
Valid-time and recorded-time selectors, same-identifier rules, competing
corrections, portable snapshot/delta/event replay and legacy rows all keep
working, and no result or diagnostic lets a caller infer a row it cannot see.
Deletion stays separate from correction.
"""

from __future__ import annotations

import json
from contextlib import closing
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from hotmem.corrections import CORRECTION_KEY, VIEWS
from hotmem.db import MemoryDB
from hotmem.interchange.canonical import compute_content_hash
from hotmem.policy import CallerCredential, PolicyConfig, ShareApproval
from hotmem.search import search_memories
from hotmem.server import create_app
from hotmem.temporal import normalize_timestamp

START = "2026-01-01T00:00:00Z"
RECORDED = "2026-02-01T00:00:00Z"
CORRECTED = "2026-03-01T00:00:00Z"
SECOND = "2026-04-01T00:00:00Z"


def _ts(value: str) -> str:
    """Stored timestamps are normalized (#142)."""
    return normalize_timestamp(value, "t")


def test_views_are_explicit():
    assert VIEWS == ("current", "history")


def _seed_library(db: MemoryDB) -> None:
    from hotmem.corrections import write_correction

    db.insert(
        "a",
        "claim",
        "The release window is Tuesday",
        b"",
        namespace="team",
        content_hash=compute_content_hash("claim", "The release window is Tuesday"),
        valid_from=START,
        recorded_at=RECORDED,
    )
    write_correction(
        db,
        version_id="b",
        supersedes="a",
        namespace="team",
        identifier="claim",
        fact="The release window is Thursday",
        recorded_at=CORRECTED,
    )
    db.commit()


def test_library_default_is_current_and_history_shows_lineage(tmp_db):
    _seed_library(tmp_db)
    current = search_memories(tmp_db, "release window", top_k=5)
    assert [r["memory_id"] for r in current] == ["b"]
    assert current[0]["current"] is True

    history = search_memories(tmp_db, "release window", top_k=5, view="history")
    by_id = {r["memory_id"]: r for r in history}
    assert set(by_id) == {"a", "b"}
    assert by_id["a"]["current"] is False
    assert by_id["a"]["superseded_by"] == ["b"]
    assert by_id["b"]["supersedes"] == "a"
    assert by_id["a"]["recorded_at"] == _ts(RECORDED)
    assert by_id["b"]["recorded_at"] == _ts(CORRECTED)
    assert by_id["b"]["valid_from"] == _ts(START)  # inherited from the predecessor

    with pytest.raises(ValueError, match="view"):
        search_memories(tmp_db, "q", view="all")


def test_library_correction_view_alias_still_maps(tmp_db):
    _seed_library(tmp_db)
    assert {r["memory_id"] for r in search_memories(tmp_db, "release", correction_view=True)} == {
        "b"
    }
    assert {r["memory_id"] for r in search_memories(tmp_db, "release", correction_view=False)} == {
        "a",
        "b",
    }
    with pytest.raises(ValueError, match="conflicts"):
        search_memories(tmp_db, "release", correction_view=True, view="history")


def test_legacy_rows_are_unchanged_in_both_views(tmp_db):
    tmp_db.insert(
        "legacy-1",
        "legacy",
        "A legacy fact with no correction metadata",
        b"",
        content_hash=compute_content_hash("legacy", "A legacy fact with no correction metadata"),
    )
    current = search_memories(tmp_db, "legacy fact", top_k=3)
    history = search_memories(tmp_db, "legacy fact", top_k=3, view="history")
    assert [r["memory_id"] for r in current] == ["legacy-1"]
    assert [r["memory_id"] for r in history] == ["legacy-1"]
    assert current[0]["current"] is True and history[0]["current"] is True
    assert "supersedes" not in history[0] and "superseded_by" not in history[0]
    assert current[0]["content"] == history[0]["content"]


# -- HTTP, no policy -------------------------------------------------------------


@pytest.fixture
def client(tmp_path: Path):
    app = create_app(db_path=tmp_path / "views.sqlite", base_dir=tmp_path)
    with TestClient(app) as c:
        c.mount_dir = tmp_path
        yield c


def _add(c: TestClient, identifier: str, fact: str, headers=None, **fields) -> str:
    resp = c.post(
        "/v1/add", headers=headers or {}, json={"identifier": identifier, "fact": fact, **fields}
    )
    assert resp.status_code == 200, resp.text
    return resp.json()["memory_id"]


def _correct(
    c: TestClient,
    version: str,
    prior: str,
    fact: str,
    recorded=CORRECTED,
    headers=None,
    identifier="claim",
):
    resp = c.post(
        "/v1/corrections",
        headers=headers or {},
        json={
            "version_id": version,
            "supersedes": prior,
            "identifier": identifier,
            "fact": fact,
            "recorded_at": recorded,
        },
    )
    assert resp.status_code == 200, resp.text
    return resp.json()


def test_http_default_view_returns_successor_and_history_returns_both(client: TestClient):
    original = _add(
        client, "claim", "Deploys freeze on Friday", valid_from=START, recorded_at=RECORDED
    )
    _correct(client, "claim-v2", original, "Deploys freeze on Thursday")

    search = client.post("/v1/search", json={"query": "deploys freeze", "top_k": 5}).json()
    assert [m["memory_id"] for m in search["memories"]] == ["claim-v2"]
    assert search["view"] == "current"
    listing = client.get("/v1/memories", params={"identifier": "claim"}).json()
    assert [m["id"] for m in listing["memories"]] == ["claim-v2"]
    assert listing["view"] == "current"

    hist_search = client.post(
        "/v1/search", json={"query": "deploys freeze", "top_k": 5, "view": "history"}
    ).json()
    hist_list = client.get("/v1/memories", params={"identifier": "claim", "view": "history"}).json()
    for rows, key in ((hist_search["memories"], "memory_id"), (hist_list["memories"], "id")):
        by_id = {r[key]: r for r in rows}
        assert set(by_id) == {original, "claim-v2"}
        assert by_id[original]["current"] is False
        assert by_id[original]["superseded_by"] == ["claim-v2"]
        assert by_id["claim-v2"]["current"] is True
        assert by_id["claim-v2"]["supersedes"] == original
        assert by_id[original]["recorded_at"] == _ts(RECORDED)
        assert by_id["claim-v2"]["recorded_at"] == _ts(CORRECTED)

    got_old = client.get(f"/v1/memory/{original}").json()
    got_new = client.get("/v1/memory/claim-v2").json()
    assert got_old["current"] is False and got_old["superseded_by"] == ["claim-v2"]
    assert got_new["current"] is True and got_new["supersedes"] == original


def test_http_rejects_unknown_view(client: TestClient):
    assert client.post("/v1/search", json={"query": "q", "view": "all"}).status_code == 422
    assert client.get("/v1/memories", params={"identifier": "x", "view": "all"}).status_code == 422
    assert (
        client.get(
            "/v1/memories",
            params={"identifier": "x", "view": "history", "correction_view": True},
        ).status_code
        == 400
    )


def test_http_valid_and_recorded_time_in_both_views(client: TestClient):
    original = _add(client, "claim", "Original claim", valid_from=START, recorded_at=RECORDED)
    _correct(client, "v2", original, "Corrected claim")

    def ids(view: str, **selectors) -> set[str]:
        body = client.post(
            "/v1/search", json={"query": "claim", "top_k": 5, "view": view, **selectors}
        ).json()
        return {m["memory_id"] for m in body["memories"]}

    # Before the correction was recorded, the original was the current claim.
    assert ids("current", known_as_of="2026-02-15T00:00:00Z") == {original}
    assert ids("current", known_as_of=CORRECTED) == {"v2"}
    assert ids("history", known_as_of="2026-02-15T00:00:00Z") == {original}
    assert ids("history", known_as_of=CORRECTED) == {original, "v2"}
    # Business validity is applied after correction visibility.
    assert ids("current", valid_as_of=RECORDED) == {"v2"}
    assert ids("current", valid_as_of="2025-12-01T00:00:00Z") == set()
    # Lineage in a recorded-time history query only names versions known by then.
    early = client.post(
        "/v1/search",
        json={"query": "claim", "view": "history", "known_as_of": "2026-02-15T00:00:00Z"},
    ).json()["memories"]
    assert early[0]["current"] is True and "superseded_by" not in early[0]


def test_http_same_identifier_rule_and_conflicts(client: TestClient):
    original = _add(client, "claim", "Original", recorded_at=RECORDED)
    other = client.post(
        "/v1/corrections",
        json={
            "version_id": "x1",
            "supersedes": original,
            "identifier": "another",
            "fact": "Mismatch",
            "recorded_at": CORRECTED,
        },
    )
    assert other.status_code == 400
    _correct(client, "c1", original, "First correction")
    _correct(client, "c2", original, "Competing correction")
    retry = client.post(
        "/v1/corrections",
        json={
            "version_id": "c1",
            "supersedes": original,
            "identifier": "claim",
            "fact": "Different text",
            "recorded_at": CORRECTED,
        },
    )
    assert retry.status_code == 409
    # Competing corrections are both current: HotMem does not pick a winner.
    current = client.get("/v1/memories", params={"identifier": "claim"}).json()["memories"]
    assert {m["id"] for m in current} == {"c1", "c2"}
    old = client.get(f"/v1/memory/{original}").json()
    assert sorted(old["superseded_by"]) == ["c1", "c2"]


def test_correction_chain_and_deletion_stay_distinct(client: TestClient):
    a = _add(client, "claim", "Version A", recorded_at=RECORDED)
    _correct(client, "b", a, "Version B")
    _correct(client, "d", "b", "Version D", recorded=SECOND)

    def current_ids():
        return {
            m["id"]
            for m in client.get("/v1/memories", params={"identifier": "claim"}).json()["memories"]
        }

    assert current_ids() == {"d"}
    history = client.get("/v1/memories", params={"identifier": "claim", "view": "history"}).json()
    assert {m["id"]: m["current"] for m in history["memories"]} == {a: False, "b": False, "d": True}

    # Deleting the head is a separate operation: the predecessor becomes
    # current again because its successor no longer exists.
    assert client.delete("/v1/memory/d").status_code == 200
    assert current_ids() == {"b"}
    assert client.get("/v1/memory/b").json()["current"] is True


def test_portable_snapshot_and_event_replay_keep_the_default_view(
    client: TestClient, tmp_path: Path
):
    from hotmem.events import replay_into

    original = _add(client, "claim", "Original claim", recorded_at=RECORDED)
    _correct(client, "claim-v2", original, "Corrected claim")
    snap = str(client.mount_dir / "views-snapshot")
    client.post("/v1/snapshot", json={"path": snap}).raise_for_status()

    restored = tmp_path / "restored.sqlite"
    with TestClient(create_app(db_path=restored, base_dir=client.mount_dir)) as target:
        target.post("/v1/hydrate", json={"path": snap}).raise_for_status()
        rows = target.get("/v1/memories", params={"identifier": "claim"}).json()["memories"]
        assert [m["id"] for m in rows] == ["claim-v2"]
        hist = target.get("/v1/memories", params={"identifier": "claim", "view": "history"}).json()
        assert {m["id"] for m in hist["memories"]} == {original, "claim-v2"}

    with (
        closing(MemoryDB(client.mount_dir / "views.sqlite", read_only=True)) as source,
        closing(MemoryDB(tmp_path / "replay.sqlite")) as replayed,
    ):
        assert replay_into(source, replayed) == 2
        assert [r["memory_id"] for r in search_memories(replayed, "claim")] == ["claim-v2"]


def test_delta_replay_keeps_view_and_rejects_broken_links(tmp_path: Path):
    from hotmem.interchange.delta import DeltaConflictError, apply_delta, produce_delta
    from hotmem.interchange.hydrate import hydrate_package
    from hotmem.interchange.package import write_package

    src_path = tmp_path / "src.sqlite"
    with closing(MemoryDB(src_path)) as src:
        src.insert(
            "a",
            "claim",
            "Original claim",
            b"",
            namespace="team",
            content_hash=compute_content_hash("claim", "Original claim"),
            recorded_at=RECORDED,
        )
        src.commit()
        base = tmp_path / "base"
        write_package(src, base)
        from hotmem.corrections import write_correction

        write_correction(
            src,
            version_id="b",
            supersedes="a",
            namespace="team",
            identifier="claim",
            fact="Corrected claim",
            recorded_at=CORRECTED,
        )
        src.commit()
        delta = tmp_path / "delta"
        produce_delta(src, base, delta)

    with closing(MemoryDB(tmp_path / "target.sqlite")) as target:
        hydrate_package(target, base)
        apply_delta(target, delta)
        assert [r["memory_id"] for r in search_memories(target, "claim")] == ["b"]
        history = search_memories(target, "claim", view="history")
        assert {r["memory_id"]: r["current"] for r in history} == {"a": False, "b": True}
        assert apply_delta(target, delta).skipped == 1

    # A delta whose correction points at a predecessor the receiver lacks
    # is a conflict, and nothing is applied.
    with closing(MemoryDB(tmp_path / "orphan.sqlite")) as orphan:
        with pytest.raises(DeltaConflictError) as err:
            apply_delta(orphan, delta)
        assert {c.reason for c in err.value.conflicts} == {"invalid_record"}
        assert orphan.count() == 0


# -- inference of inaccessible history -----------------------------------------


def _policy(**share) -> PolicyConfig:
    return PolicyConfig(
        store_id="store-166",
        require_auth=True,
        credentials=[
            CallerCredential.from_token(
                token="tok-owner",
                caller_id="owner",
                store_id="store-166",
                namespaces=("ops/a",),
                operations=("read", "write"),
                allowed_sessions=("sess-owner",),
            ),
            CallerCredential.from_token(
                token="tok-reader",
                caller_id="reader",
                store_id="store-166",
                namespaces=("ops/reader",),
                operations=("read", "write"),
                allowed_sessions=("sess-reader",),
                share_approvals=(
                    ShareApproval(
                        approval_id="share-166",
                        namespace="ops/a",
                        audience=("reader",),
                        operations=("read",),
                        **share,
                    ),
                ),
            ),
        ],
    )


_OWNER = {
    "Authorization": "Bearer tok-owner",
    "X-HotMem-Store-Id": "store-166",
    "X-HotMem-Namespace": "ops/a",
    "X-HotMem-Session-Id": "sess-owner",
}
_READER = {"Authorization": "Bearer tok-reader", "X-HotMem-Store-Id": "store-166"}
_READER_WRITE = {
    **_READER,
    "X-HotMem-Namespace": "ops/reader",
    "X-HotMem-Session-Id": "sess-reader",
}


def _shared_store(tmp_path: Path, **share):
    app = create_app(db_path=tmp_path / "inf.sqlite", policy=_policy(**share), base_dir=tmp_path)
    return TestClient(app)


def _seed_owner_claim(tmp_path: Path, *, metadata=None) -> tuple[str, str]:
    """Write the original and its correction as the owner (no reader share)."""
    with _shared_store(tmp_path, identifiers=("nothing-shared",)) as c:
        extra = {"metadata": metadata} if metadata else {}
        original = _add(
            c, "claim", "Private original claim", headers=_OWNER, recorded_at=RECORDED, **extra
        )
        successor = _correct(c, "v2", original, "Corrected claim", headers=_OWNER)
    return original, successor["memory_id"]


def test_successor_shared_without_predecessor_hides_the_link(tmp_path: Path):
    """The reader may see the correction but not the claim it replaced."""
    original, successor = _seed_owner_claim(tmp_path)
    with _shared_store(tmp_path, memory_ids=(successor,)) as c:
        bodies = (
            [
                c.post("/v1/search", headers=_READER, json={"query": "claim", "view": view}).json()
                for view in VIEWS
            ]
            + [
                c.get(
                    "/v1/memories", headers=_READER, params={"identifier": "claim", "view": view}
                ).json()
                for view in VIEWS
            ]
            + [
                c.get(f"/v1/memory/{successor}", headers=_READER).json(),
                c.get("/v1/events", headers=_READER).json(),
            ]
        )
        for body in bodies:
            dumped = json.dumps(body)
            assert original not in dumped, body
            assert "Private original" not in dumped
            assert CORRECTION_KEY not in dumped
        for body in bodies[:4]:
            assert [m.get("memory_id", m.get("id")) for m in body["memories"]] == [successor]
            assert body["memories"][0]["current"] is True
            assert "supersedes" not in body["memories"][0]
            # The superseded row is not a disclosure omission the reader can count.
            assert body["disclosure"]["omitted_count"] == 0
        got = bodies[4]
        assert got["current"] is True and "supersedes" not in got
        assert got["metadata"] == {}


def test_disclosed_lineage_does_not_reintroduce_redacted_predecessor_id(tmp_path: Path):
    sensitive_id = "lineage@example.test"
    with _shared_store(tmp_path, identifiers=("claim",), secret_action="redact") as client:
        original = _add(client, "claim", "Original", headers=_OWNER, recorded_at=RECORDED)
        intermediate = _correct(client, sensitive_id, original, "Intermediate", headers=_OWNER)
        latest = _correct(
            client, "latest", intermediate["memory_id"], "Final", recorded=SECOND, headers=_OWNER
        )
        responses = (
            client.post("/v1/search", headers=_READER, json={"query": "Final"}),
            client.get("/v1/memories", headers=_READER, params={"identifier": "claim"}),
            client.get(f"/v1/memory/{latest['memory_id']}", headers=_READER),
        )
        for response in responses:
            assert response.status_code == 200
            assert latest["memory_id"] in response.text
            assert sensitive_id not in response.text


def test_predecessor_shared_without_successor_is_not_suppressed(tmp_path: Path):
    """A hidden successor never hides the visible predecessor (no inference)."""
    original, successor = _seed_owner_claim(tmp_path)
    with _shared_store(tmp_path, memory_ids=(original,)) as c:
        for view in VIEWS:
            rows = c.get(
                "/v1/memories", headers=_READER, params={"identifier": "claim", "view": view}
            ).json()["memories"]
            assert [m["id"] for m in rows] == [original]
            assert rows[0]["current"] is True
            assert "superseded_by" not in rows[0]
            hits = c.post(
                "/v1/search", headers=_READER, json={"query": "claim", "view": view}
            ).json()["memories"]
            assert [m["memory_id"] for m in hits] == [original]
        got = c.get(f"/v1/memory/{original}", headers=_READER).json()
        assert got["current"] is True and "superseded_by" not in got
        assert successor not in json.dumps(c.get("/v1/events", headers=_READER).json())
        # The owner sees the real lineage.
        owner_view = c.get(f"/v1/memory/{original}", headers=_OWNER).json()
        assert owner_view["superseded_by"] == [successor] and owner_view["current"] is False


def test_fail_closed_classification_on_a_hidden_version_does_not_leak(tmp_path: Path):
    """A private-classified predecessor under fail_closed never breaks, or
    leaks through, the default view of its visible successor.

    Explicit history does not report a withheld superseded version either.
    """
    original, successor = _seed_owner_claim(tmp_path, metadata={"classification": "private"})
    with _shared_store(
        tmp_path, identifiers=("claim",), private_classification_action="fail_closed"
    ) as c:
        listing = c.get("/v1/memories", headers=_READER, params={"identifier": "claim"})
        search = c.post("/v1/search", headers=_READER, json={"query": "claim"})
        got = c.get(f"/v1/memory/{successor}", headers=_READER)
        for resp in (listing, search, got):
            assert resp.status_code == 200, resp.text
            assert original not in resp.text, resp.text
            assert "Private original" not in resp.text
        assert [m["id"] for m in listing.json()["memories"]] == [successor]
        assert "supersedes" not in listing.json()["memories"][0]
        assert "supersedes" not in got.json()

        history = c.get(
            "/v1/memories", headers=_READER, params={"identifier": "claim", "view": "history"}
        )
        history_search = c.post(
            "/v1/search", headers=_READER, json={"query": "claim", "view": "history"}
        )
        for response in (history, history_search):
            assert response.status_code == 200
            assert response.json()["disclosure"]["omitted_count"] == 0
            assert original not in response.text


def test_visible_legacy_correction_id_remains_retry_compatible(tmp_path: Path):
    original, _ = _seed_owner_claim(tmp_path)
    from hotmem.corrections import write_correction

    with closing(MemoryDB(tmp_path / "inf.sqlite")) as db:
        write_correction(
            db,
            version_id="v2",
            supersedes=original,
            namespace="ops/a",
            identifier="claim",
            fact="Corrected claim",
            recorded_at=CORRECTED,
        )
        db.commit()
    with _shared_store(tmp_path, identifiers=("nothing-shared",)) as c:
        retried = c.post(
            "/v1/corrections",
            headers=_OWNER,
            json={
                "version_id": "v2",
                "supersedes": original,
                "identifier": "claim",
                "fact": "Corrected claim",
                "recorded_at": CORRECTED,
            },
        )
    assert retried.status_code == 200, retried.text
    assert retried.json()["memory_id"] == "v2"
    assert retried.json()["deduplicated"] is True


def test_version_id_collision_in_another_scope_is_not_an_existence_oracle(tmp_path: Path):
    """A caller-chosen ID is a scoped idempotency key, not a global ID probe."""
    hidden_id, _ = _seed_owner_claim(tmp_path)
    with _shared_store(tmp_path, identifiers=("nothing-shared",)) as c:
        mine = _add(c, "mine", "Reader claim", headers=_READER_WRITE, recorded_at=RECORDED)

        def propose(version_id: str, fact: str = "Reader correction"):
            return c.post(
                "/v1/corrections",
                headers=_READER_WRITE,
                json={
                    "version_id": version_id,
                    "supersedes": mine,
                    "identifier": "mine",
                    "fact": fact,
                    "recorded_at": CORRECTED,
                },
            )

        # This reader's chosen key is literally a hidden owner's memory ID.
        # It must take the same success path as an unused key.
        taken = propose(hidden_id)
        assert taken.status_code == 200, taken.text
        taken_id = taken.json()["memory_id"]
        assert taken_id != hidden_id
        assert hidden_id not in taken.text
        assert "Private" not in taken.text and "Corrected claim" not in taken.text

        unused = propose("unused-key")
        assert unused.status_code == 200, unused.text
        assert unused.json()["memory_id"] != "unused-key"

        # The scoped key remains stable across exact retries; changing its
        # payload is rejected without disclosing any other row.
        own = propose("reader-v2")
        assert own.status_code == 200, own.text
        own_id = own.json()["memory_id"]
        assert own_id != "reader-v2"
        retry = propose("reader-v2")
        assert retry.status_code == 200
        assert retry.json()["memory_id"] == own_id
        assert retry.json()["deduplicated"] is True
        own_conflict = propose("reader-v2", fact="Changed text")
        assert own_conflict.status_code == 409
        assert own_conflict.json()["error"] == "version_id_unavailable"
        assert "Private" not in own_conflict.text and "Corrected claim" not in own_conflict.text


# -- surface parity ----------------------------------------------------------------


def test_mcp_and_python_client_expose_the_same_views(tmp_path: Path):
    import asyncio

    pytest.importorskip("mcp", reason="requires the optional [mcp] extra")
    from mcp.types import CallToolRequest, CallToolRequestParams

    from hotmem.client import HotMemClient
    from hotmem.embed import HashEmbedder
    from hotmem.mcp_server import _build_tool_list, _ServerState, create_server

    db_path = tmp_path / "parity.sqlite"
    with closing(MemoryDB(db_path)) as db:
        _seed_library(db)

    state = _ServerState()
    state.db_path = str(db_path)
    state.db = MemoryDB(state.db_path)
    try:
        server = create_server(state.db_path, state=state, embedder=HashEmbedder())

        def call(name: str, arguments: dict):
            req = CallToolRequest(
                method="tools/call", params=CallToolRequestParams(name=name, arguments=arguments)
            )
            result = asyncio.run(server.request_handlers[CallToolRequest](req))
            return json.loads(result.root.content[0].text)

        assert [
            m["memory_id"] for m in call("search_memories", {"query": "release"})["memories"]
        ] == ["b"]
        assert {m["id"] for m in call("list_memories", {"identifier": "claim"})["memories"]} == {
            "b"
        }
        assert {
            m["id"]
            for m in call("list_memories", {"identifier": "claim", "view": "history"})["memories"]
        } == {"a", "b"}
        assert {
            m["memory_id"]
            for m in call("search_memories", {"query": "release", "view": "history"})["memories"]
        } == {"a", "b"}
    finally:
        state.db.close()
    tools = {t.name: t for t in _build_tool_list()}
    for name in ("search_memories", "list_memories"):
        assert tools[name].inputSchema["properties"]["view"] == {
            "type": "string",
            "enum": ["current", "history"],
        }

    app = create_app(db_path=db_path)
    with TestClient(app) as transport:
        client = HotMemClient.__new__(HotMemClient)
        client.base_url = "http://testserver"
        client._client = transport
        assert [m["memory_id"] for m in client.search("release")] == ["b"]
        assert {m["memory_id"] for m in client.search("release", view="history")} == {"a", "b"}
        assert {m["id"] for m in client.list("claim")} == {"b"}
        assert {m["id"] for m in client.list("claim", view="history")} == {"a", "b"}


def test_cli_search_and_list_default_to_current(tmp_path: Path):
    from click.testing import CliRunner

    from hotmem.cli import main

    db_path = tmp_path / "cli.sqlite"
    with closing(MemoryDB(db_path)) as db:
        _seed_library(db)
    runner = CliRunner()
    common = ["--db", str(db_path), "--embedder", "hash", "--json"]
    current = json.loads(runner.invoke(main, ["search", "release window", *common]).stdout)
    history = json.loads(
        runner.invoke(main, ["search", "release window", "--view", "history", *common]).stdout
    )
    assert [r["memory_id"] for r in current] == ["b"]
    assert {r["memory_id"] for r in history} == {"a", "b"}
