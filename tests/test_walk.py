import json
from types import SimpleNamespace

import pytest

from hotmem.db import MemoryDB
from hotmem.importers.okf import iter_okf_records
from hotmem.interchange.delta import DeltaConflictError, apply_delta, produce_delta
from hotmem.interchange.fingerprint import lineage_record_fingerprint
from hotmem.interchange.hydrate import hydrate_package
from hotmem.interchange.package import write_package
from hotmem.snapshot import hydrate
from hotmem.snapshot.reader import verify_manifest
from hotmem.snapshot.writer import write_snapshot_v2
from hotmem.swap import add_memory
from hotmem.walk import WalkRequest, memory_walk, set_links


@pytest.fixture
def store(tmp_path):
    db = MemoryDB(tmp_path / "links.sqlite")
    try:
        yield db
    finally:
        db.close()


def test_link_precondition_and_event(store):
    a, b, c = [add_memory(store, "demo", text)[0] for text in ("one", "two", "three")]
    foreign = add_memory(store, "demo", "two", namespace="other")[0]
    before = lineage_record_fingerprint(store.get_memory(a))
    count = len(store.query_events())
    after = set_links(store, a, expected=before, parent_memory=b, related_memories=[c])
    assert before != after
    with pytest.raises(ValueError, match="stale"):
        set_links(store, a, expected=before)
    for links in ([a], [b, b], [foreign], ["unknown"], [b] * 65):
        with pytest.raises(ValueError):
            set_links(store, a, expected=after, related_memories=links)
    assert store.get_memory(a)["parent_memory"] == b
    assert json.loads(store.get_memory(a)["related_memories"]) == [c]
    assert len(store.query_events()) == count + 1
    set_links(store, a, expected=after)
    assert store.get_memory(a)["parent_memory"] == ""


def test_link_event_reconstruction_and_retry(store, tmp_path):
    from hotmem.events import EventType, _build_memory_created_payload, append_event, replay_into

    a, b = [add_memory(store, "demo", text)[0] for text in ("start", "end")]
    for mid in (a, b):
        append_event(
            store,
            event_type=EventType.MEMORY_CREATED,
            memory_id=mid,
            namespace="",
            payload=_build_memory_created_payload(store.get_memory(mid)),
        )
    link(store, a, b)
    target = MemoryDB(tmp_path / "replay.sqlite")
    try:
        assert replay_into(store, target) == 3
        assert walk(target, seed_id=a)["edges"][0]["to"] == b
        assert replay_into(store, target) == 0
        link(store, a)
        replay_into(store, target)
        assert not walk(target, seed_id=a)["edges"]
    finally:
        target.close()


def test_relationship_only_delta(store, tmp_path):
    a, b, c = [add_memory(store, "demo", text)[0] for text in ("one", "two", "three")]
    base, delta = tmp_path / "base", tmp_path / "delta"
    write_package(store, base)
    receiver = MemoryDB(tmp_path / "target.sqlite")
    try:
        hydrate_package(receiver, base)
        original = lineage_record_fingerprint(store.get_memory(a))
        linked = set_links(store, a, expected=original, related_memories=[b, c])
        produce_delta(store, base, delta)
        assert apply_delta(receiver, delta).applied == 1
        assert apply_delta(receiver, delta).applied == 0
        assert json.loads(receiver.get_memory(a)["related_memories"]) == [b, c]
        write_package(store, tmp_path / "linked")
        set_links(store, a, expected=linked)
        produce_delta(store, tmp_path / "linked", tmp_path / "clear")
        assert apply_delta(receiver, tmp_path / "clear").applied == 1
        set_links(receiver, a, expected=original, related_memories=[c, b])
        with pytest.raises(DeltaConflictError):
            apply_delta(receiver, delta)
        assert json.loads(receiver.get_memory(a)["related_memories"]) == [c, b]
    finally:
        receiver.close()


def test_opt_in_bundle_forward_resolution(tmp_path):
    for name, body in [("a", "[later](b.md) [missing](c.md)"), ("b", "target")]:
        (tmp_path / f"{name}.md").write_text(f"---\ntype: concept\n---\n{body}\n")
    original = list(iter_okf_records(tmp_path))
    a, b = iter_okf_records(tmp_path, resolve_links=True)
    assert original[0]["metadata"] == {"okf": a["metadata"]["okf"]}
    items = a["metadata"]["annotations"]["namespaces"]["org.hotmem.relationships"]
    assert [(i["id"], i["target_memory_id"]) for i in items] == [("b", b["id"]), ("c", None)]
    assert "[missing](c.md)" in a["fact_text"]


def walk(db, **kwargs):
    return memory_walk(db, WalkRequest(**kwargs))


def link(db, mid, *targets):
    return set_links(
        db,
        mid,
        expected=lineage_record_fingerprint(db.get_memory(mid)),
        related_memories=list(targets),
    )


def test_roots_and_budgets(store, monkeypatch):
    for opts in [
        {},
        {"query": " "},
        {"seed_id": "a", "query": "x"},
        {"seed_id": "a", "max_steps": 999},
    ]:
        with pytest.raises(ValueError):
            walk(store, **opts)
    assert walk(store, query="nothing")["termination"] == "no_results"
    assert walk(store, seed_id="missing")["termination"] == "seed_unavailable"
    a, b, c = [add_memory(store, "demo", text)[0] for text in ("hydraulic seals", "pear", "copper")]
    link(store, a, b, c)
    assert walk(store, query="hydraulic seals")["seed_ids"] == [a]
    for key, value in [("max_steps", 0), ("max_nodes", 1), ("max_edges", 1)]:
        r = walk(store, seed_id=a, **{key: value})
        assert r["truncated"] and r["termination"] == key and not r["edges"]
    store.update_metadata_json(a, json.dumps({"classification": "x" * 2000}))
    r = walk(store, seed_id=a, max_bytes=1024)
    assert r["termination"] == "max_bytes" and r["used"]["bytes"] <= 1024
    import hotmem.walk as module

    monkeypatch.setattr(module, "time", SimpleNamespace(monotonic=iter(range(10)).__next__))
    assert walk(store, seed_id=a, max_ms=1)["termination"] == "max_ms"


def test_scoped_diagnostics_and_annotation_evidence(store):
    from hotmem.events import update_memory_record

    foreign = add_memory(store, "demo", "hidden", namespace="other")[0]
    a, b, c = [add_memory(store, "demo", text)[0] for text in ("start", "finish", "archive")]
    update_memory_record(store, c, promotion_state="ARCHIVED")
    item = {"id": "ref", "target_memory_id": b, "confidence": 0.75, "evidence": [{"memory_id": b}]}
    envelope = {
        "schema_version": 1,
        "namespaces": {
            "org.hotmem.relationships": [item],
            "org.future.links": [{"id": "x", "target_memory_id": c}],
        },
    }
    update_memory_record(
        store,
        a,
        metadata={"annotations": envelope, "classification": "internal"},
        related_memories=[foreign, c, "missing", a],
    )
    r = walk(store, seed_id=a)
    assert r["edges"][0]["confidence"] == 0.75 and r["edges"][0]["evidence"] == item["evidence"]
    assert r["path"][0]["classification"] == "internal"
    assert foreign not in json.dumps(r) and c not in json.dumps(r)
    assert [d["reason"] for d in r["unresolved"]].count("unavailable") == 3
    assert (
        walk(store, seed_id=a, include_archived=True, relation_types=["related"])["edges"][0]["to"]
        == c
    )
    for items, reason in [
        ([item, item], "conflict"),
        ([dict(item, confidence=2)], "malformed_relationships"),
    ]:
        envelope["namespaces"]["org.hotmem.relationships"] = items
        store.update_metadata_json(a, json.dumps({"annotations": envelope}))
        before = store._conn.total_changes
        r = walk(store, seed_id=a, relation_types=["explicit_annotation"])
        assert r["unresolved"][0]["reason"] == reason and not r["edges"]
        assert store._conn.total_changes == before


@pytest.mark.parametrize("action", ["omit", "fail_closed"])
def test_disclosure_before_sampling_and_evidence(store, action):
    from hotmem.events import update_memory_record
    from hotmem.policy import CallerContext, CallerCredential

    secret = add_memory(store, "demo", "restricted", metadata={"classification": "private"})[0]
    a, b = [add_memory(store, "demo", text)[0] for text in ("start", "ok")]
    credential = CallerCredential("", "demo", private_classification_action=action)
    ctx = CallerContext(True, True, "demo", "local", credential=credential)
    update_memory_record(
        store,
        a,
        related_memories=[secret, secret],
        metadata={
            "annotations": {
                "schema_version": 1,
                "namespaces": {
                    "org.hotmem.relationships": [
                        {
                            "id": "edge",
                            "target_memory_id": b,
                            "evidence": [{"memory_id": secret}, {"memory_id": b}],
                        }
                    ]
                },
            }
        },
    )
    r = memory_walk(store, WalkRequest(seed_id=a), ctx=ctx)
    assert secret not in json.dumps(r) and "restricted" not in json.dumps(r)
    assert r["edges"][0]["evidence"] == [{"memory_id": b}]
    assert {d["reason"] for d in r["unresolved"]} == {
        "duplicate",
        "unavailable",
        "evidence_omitted",
    }
    assert memory_walk(store, WalkRequest(seed_id=secret), ctx=ctx)["seed_ids"] == []


@pytest.mark.parametrize("command", ["walk", "map"])
def test_traversal_daemon_and_cli(store, monkeypatch, command, tmp_path):
    from contextlib import nullcontext

    from click.testing import CliRunner
    from fastapi.testclient import TestClient

    from hotmem.cli import main
    from hotmem.client import HotMemClient
    from hotmem.policy import CallerCredential, PolicyConfig
    from hotmem.server import create_app

    a, b = [add_memory(store, "demo", text)[0] for text in ("start", "end")]
    link(store, a, b)
    foreign = add_memory(store, "demo", "end", namespace="other")[0]
    req = {"seed_id": a}
    if command == "walk":
        req["random_seed"] = 5
    policy = PolicyConfig(
        require_auth=True,
        credentials=[
            CallerCredential.from_token(token="walk-token", caller_id="demo", operations=["read"])
        ],
    )
    with TestClient(create_app(store.db_path, policy=policy)) as http:
        url = f"/v1/memory-{command}"
        assert http.post(url, json=req).status_code == 401
        http.headers["Authorization"] = "Bearer walk-token"
        assert http.post(url, json={**req, "query": "ambiguous"}).status_code in (400, 422)
        assert http.post(url, json={"seed_id": foreign}).json()["seed_ids"] == []
        expected = http.post(url, json=req).json()
        assert expected["edges"][0]["to"] == b
        assert http.post(url, json={"query": "start"}).json()["seed_ids"][0] == a
        client = HotMemClient()
        client.close()
        client._client = http
        monkeypatch.setattr(
            "hotmem.cli._make_daemon_client", lambda *args, **kw: nullcontext(client)
        )
        for flags in [["--db", str(store.db_path)], ["--url", "http://test"]]:
            extra = ["--random-seed", "5"] if command == "walk" else ["--max-depth", "4"]
            args = [command, *flags, "--seed-id", a, *extra, "--json"]
            r = CliRunner().invoke(main, args)
            assert r.exit_code == 0, r.output
            assert json.loads(r.stdout)["state_fingerprint"] == expected["state_fingerprint"]
            if command == "map":
                output = tmp_path / f"{flags[0]}.json"
                assert CliRunner().invoke(main, [*args, "--output", str(output)]).exit_code == 0
                assert json.loads(output.read_text())["edges"] == expected["edges"]
                assert CliRunner().invoke(main, [*args, "--output", str(output)]).exit_code != 0


@pytest.mark.parametrize(("tool", "collection"), [("memory_walk", "path"), ("memory_map", "nodes")])
def test_traversal_mcp_relay_and_embedded(store, tool, collection):
    import asyncio

    import httpx
    from fastapi.testclient import TestClient

    pytest.importorskip("mcp")
    from mcp.types import CallToolRequest, CallToolRequestParams

    from hotmem.client import AsyncHotMemClient
    from hotmem.mcp_server import _ServerState, create_relay_server, create_server
    from hotmem.server import create_app

    a, b = [add_memory(store, "demo", text)[0] for text in ("start", "end")]
    link(store, a, b)
    app = create_app(store.db_path)

    async def run():
        state = _ServerState()
        state.db = store
        embedded = create_server(store.db_path, state=state, read_only=True)
        client = AsyncHotMemClient()
        await client._client.aclose()
        async with httpx.AsyncClient(
            base_url="http://test", transport=httpx.ASGITransport(app=app)
        ) as http:
            client._client = http
            relay, _ = create_relay_server(client=client, read_only=True)
            for server in (embedded, relay):
                params = CallToolRequestParams(name=tool, arguments={"seed_id": a})
                reply = await server.request_handlers[CallToolRequest](
                    CallToolRequest(method="tools/call", params=params)
                )
                assert not reply.root.isError, reply.root.content[0].text
                if tool == "memory_map":
                    text = reply.root.content[0].text
                    assert len(text.encode()) == json.loads(text)["used"]["bytes"]
                assert [n["id"] for n in json.loads(reply.root.content[0].text)[collection]] == [
                    a,
                    b,
                ]

    with TestClient(app):
        asyncio.run(run())


def test_repeatable_read_only_and_portable(store, tmp_path):
    from hotmem.vector_index import NullVectorIndex

    a, b, c = [add_memory(store, "demo", text)[0] for text in ("start", "left", "right")]
    set_links(
        store,
        a,
        expected=lineage_record_fingerprint(store.get_memory(a)),
        parent_memory=b,
        related_memories=[c],
    )
    link(store, b, a)
    link(store, c, a)
    snap = tmp_path / "snap"
    write_snapshot_v2(store, snap)
    write_package(store, tmp_path / "package")
    index = NullVectorIndex(base_dir=tmp_path)
    fingerprint = store.fingerprint()
    index.apply_rebuild_marker({"db_fingerprint": fingerprint})
    marker = index.marker_path.read_bytes()
    before = store._conn.total_changes, store.event_log_bounds(), store.all_rows()
    first = walk(store, seed_id=a)
    assert first["termination"] == "cycle"
    assert {walk(store, seed_id=a, random_seed=i)["edges"][0]["to"] for i in range(10)} == {b, c}
    assert walk(store, seed_id=a, relation_types=["parent"])["edges"][0]["to"] == b
    assert before == (store._conn.total_changes, store.event_log_bounds(), store.all_rows())
    assert store.fingerprint() == fingerprint and index.marker_path.read_bytes() == marker
    write_snapshot_v2(store, tmp_path / "again")
    assert verify_manifest(tmp_path / "again").snapshot_id == verify_manifest(snap).snapshot_id
    for name, restore in [("snap", hydrate), ("package", hydrate_package)]:
        target = MemoryDB(tmp_path / f"{name}.sqlite")
        try:
            restore(target, tmp_path / name)
            replay = walk(target, seed_id=a, random_seed=first["random_seed"])
            for key in ("edges", "path", "state_fingerprint", "termination", "unresolved"):
                assert replay[key] == first[key]
        finally:
            target.close()
