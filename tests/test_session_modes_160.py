"""Acceptance tests for #160 -- read-only and amnesia session modes.

A session starts in one explicit mode, sent as ``X-HotMem-Session-Mode``:

- ``read-only``: recall allowed by the caller's existing namespace and
  disclosure policy; every durable mutation is rejected, and no query text,
  recalled content or task event is persisted in the store, logs or the
  task-sync retry queue.
- ``amnesia``: HotMem performs no memory operation for the session.

The mode is enforced at the HotMem operation boundary (the daemon) as well
as by the MCP relay, embedded MCP server and task-sync hook, and it cannot
change silently within a session. Live Codex and Claude app evidence is
recorded separately; nothing here mocks a host privacy signal.
"""

from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import httpx
import pytest
from click.testing import CliRunner
from fastapi.testclient import TestClient

from hotmem.cli import main
from hotmem.client import AsyncHotMemClient, HotMemClient
from hotmem.policy import SESSION_MODES, CallerCredential, PolicyConfig
from hotmem.server import create_app

QUERY = "zebra-canary-query deploy freeze"
RECALLED = "Deploy freeze starts Friday at noon"


def test_session_modes_are_explicit():
    assert SESSION_MODES == ("read-only", "amnesia")


def _hdr(mode: str | None, session: str = "sess-private", **extra) -> dict[str, str]:
    headers = {"X-HotMem-Session-Id": session, **extra}
    if mode is not None:
        headers["X-HotMem-Session-Mode"] = mode
    return headers


# Every mutation route, with a minimal body that would succeed for an
# unrestricted caller (or at least reach the operation boundary).
MUTATIONS = [
    ("post", "/v1/add", {"identifier": "ops/new", "fact": "new fact"}),
    (
        "post",
        "/v1/corrections",
        {
            "version_id": "v2",
            "supersedes": "SEED",
            "identifier": "ops/seed",
            "fact": "x",
            "recorded_at": "2099-01-01T00:00:00Z",
        },
    ),
    ("delete", "/v1/memory/SEED", None),
    ("post", "/v1/snapshot", {"path": "snap"}),
    ("post", "/v1/hydrate", {"path": "snap"}),
    ("post", "/v1/handoff/prepare", {"source": "src", "output": "out", "consent": "yes"}),
    ("post", "/v1/handoff/hydrate", {"package": "pkg"}),
    ("post", "/v1/discover", {"root": "."}),
    ("post", "/v1/memory/SEED/promote", {"to_state": "WARM"}),
    ("post", "/v1/memory/SEED/candidate", {"candidate": True}),
    ("post", "/v1/vector-index/rebuild", None),
    ("delete", "/v1/vector-index", None),
    ("post", "/v1/policy/reload", None),
    ("post", "/v1/policy/revoke", {"caller_id": "someone"}),
    ("post", "/v1/policy/unrevoke", {"caller_id": "someone"}),
]

READS = [
    ("post", "/v1/search", {"query": QUERY, "top_k": 5}),
    ("get", "/v1/memories?identifier=ops/seed", None),
    ("get", "/v1/memory/SEED", None),
    ("get", "/v1/memory/SEED/lineage", None),
    ("get", "/v1/events", None),
    ("get", "/v1/hygiene", None),
    ("get", "/v1/health", None),
]


def _call(client: TestClient, method: str, path: str, body, headers, seed: str):
    path = path.replace("SEED", seed)
    if body is not None:
        body = json.loads(json.dumps(body).replace("SEED", seed))
    kwargs = {"headers": headers}
    if body is not None:
        kwargs["json"] = body
    return getattr(client, method)(path, **kwargs)


@pytest.fixture
def store(tmp_path: Path):
    db_path = tmp_path / "modes.sqlite"
    app = create_app(db_path=db_path, base_dir=tmp_path)
    with TestClient(app) as client:
        seeded = client.post(
            "/v1/add",
            headers=_hdr(None, "sess-writer"),
            json={"identifier": "ops/seed", "fact": RECALLED},
        )
        assert seeded.status_code == 200, seeded.text
        client.db_path = db_path
        client.seed = seeded.json()["memory_id"]
        client.app_ref = app
        yield client


def test_read_only_recalls_and_rejects_every_mutation(store, durable_state, hotmem_logs):
    before = durable_state(store.db_path)
    hits = store.post("/v1/search", headers=_hdr("read-only"), json={"query": QUERY}).json()
    assert [m["content"] for m in hits["memories"]] == [RECALLED]
    for method, path, body in READS:
        resp = _call(store, method, path, body, _hdr("read-only"), store.seed)
        assert resp.status_code == 200, (path, resp.text)
    for method, path, body in MUTATIONS:
        resp = _call(store, method, path, body, _hdr("read-only"), store.seed)
        assert resp.status_code == 403, (path, resp.status_code, resp.text)
        assert resp.json()["error"] == "session_read_only", path
    assert durable_state(store.db_path) == before
    assert "zebra-canary" not in hotmem_logs.text
    assert RECALLED not in hotmem_logs.text


def test_amnesia_performs_no_memory_operation(store, durable_state, hotmem_logs):
    before = durable_state(store.db_path)
    for method, path, body in READS + MUTATIONS:
        resp = _call(store, method, path, body, _hdr("amnesia"), store.seed)
        assert resp.status_code == 403, (path, resp.status_code, resp.text)
        assert resp.json()["error"] == "session_amnesia", path
        assert RECALLED not in resp.text
    assert durable_state(store.db_path) == before
    assert "zebra-canary" not in hotmem_logs.text
    assert RECALLED not in hotmem_logs.text


@pytest.mark.parametrize("mode", SESSION_MODES)
def test_explicit_mode_is_frozen_even_when_hygiene_is_first(store, mode, durable_state):
    before = durable_state(store.db_path)
    first = store.get("/v1/hygiene", headers=_hdr(mode))
    assert first.status_code == (403 if mode == "amnesia" else 200)
    dropped = store.post("/v1/add", headers=_hdr(None), json={"identifier": "x", "fact": QUERY})
    assert dropped.status_code == 409 and dropped.json()["error"] == "session_mode_changed"
    assert durable_state(store.db_path) == before


def test_mode_is_frozen_for_the_session(store):
    ok = store.post("/v1/search", headers=_hdr("read-only", "s1"), json={"query": QUERY})
    assert ok.status_code == 200
    for changed in (None, "amnesia"):
        resp = store.post("/v1/search", headers=_hdr(changed, "s1"), json={"query": QUERY})
        assert resp.status_code == 409, changed
        assert resp.json()["error"] == "session_mode_changed"
    # An unrestricted session cannot become restricted midway either.
    assert store.post("/v1/search", headers=_hdr(None, "s2"), json={"query": QUERY}).is_success
    resp = store.post("/v1/search", headers=_hdr("amnesia", "s2"), json={"query": QUERY})
    assert resp.status_code == 409
    # Reconnect: a new client connection with the same session and mode works.
    with TestClient(store.app_ref) as reconnected:
        again = reconnected.post(
            "/v1/search", headers=_hdr("read-only", "s1"), json={"query": QUERY}
        )
        assert again.status_code == 200
        writes = reconnected.post(
            "/v1/add", headers=_hdr("read-only", "s1"), json={"identifier": "x", "fact": "y"}
        )
        assert writes.json()["error"] == "session_read_only"
    # Other sessions are independent.
    assert store.post("/v1/search", headers=_hdr("amnesia", "s3"), json={"query": QUERY}).json()[
        "error"
    ] == ("session_amnesia")


@pytest.mark.parametrize("mode", SESSION_MODES)
def test_mode_is_frozen_across_daemon_restart(tmp_path, durable_state, mode):
    db = tmp_path / "restart.sqlite"
    native_session = "raw-session-identifier-canary"
    write = {"identifier": "ops/task", "fact": "private-task-canary"}
    with TestClient(create_app(db, base_dir=tmp_path)) as c:
        assert c.get("/v1/health", headers=_hdr(mode, native_session)).status_code == (
            403 if mode == "amnesia" else 200
        )
    before = durable_state(db)
    with TestClient(create_app(db, base_dir=tmp_path)) as c:
        omitted = c.post("/v1/add", headers=_hdr(None, native_session), content=b"malformed")
        assert omitted.status_code == 409
        assert omitted.json()["error"] == "session_mode_changed"
        body_only = c.post("/v1/add", json={**write, "session_id": native_session})
        assert body_only.status_code == 409
        assert body_only.json()["error"] == "session_mode_changed"
        resumed = c.get("/v1/health", headers=_hdr(mode, native_session))
        assert resumed.status_code == (403 if mode == "amnesia" else 200)
    assert durable_state(db) == before
    registry = tmp_path / "restart.sqlite.session-modes.sqlite3"
    assert native_session.encode() not in registry.read_bytes()
    assert b"private-task-canary" not in registry.read_bytes()


def test_http_trace_never_contains_raw_path_or_query(store, hotmem_logs):
    for mode in (None, *SESSION_MODES):
        headers = _hdr(mode, f"trace-{mode}")
        store.get("/v1/memory/raw-path-canary?identifier=raw-query-canary", headers=headers)
        store.get("/v1/unmatched/raw-unknown-canary", headers=headers)
    assert all(
        canary not in hotmem_logs.text
        for canary in ("raw-path-canary", "raw-query-canary", "raw-unknown-canary")
    )
    assert "/v1/memory/{memory_id}" in hotmem_logs.text


@pytest.mark.parametrize(
    "extra",
    [
        [("X-HotMem-Session-Mode", ""), ("x-hotmem-session-mode", "amnesia")],
        [("X-HotMem-Session-Mode", "read-only"), ("x-hotmem-session-mode", "amnesia")],
        [("x-hotmem-session-id", "other")],
    ],
)
def test_ambiguous_session_headers_never_bind_or_write(store, extra):
    headers = [("X-HotMem-Session-Id", "ambiguous"), *extra]
    for path in ("/v1/add", "/v1/search"):
        response = store.post(path, headers=headers, json={"identifier": "probe", "fact": QUERY})
        assert response.status_code == 400
        assert QUERY not in response.text
    assert store.get("/v1/health", headers=_hdr("amnesia", "ambiguous")).status_code == 403


def test_mode_requires_a_session_and_a_known_value(store):
    no_session = store.post(
        "/v1/search", headers={"X-HotMem-Session-Mode": "read-only"}, json={"query": QUERY}
    )
    assert no_session.status_code == 400
    assert no_session.json()["error"] == "session_id_required"
    for bad in ("incognito", "READ-ONLY", "normal", ""):
        resp = store.post("/v1/search", headers=_hdr(bad, "s-bad"), json={"query": QUERY})
        if bad == "":
            assert resp.status_code == 200  # an empty header means no mode
            continue
        assert resp.status_code == 400, bad
        assert resp.json()["error"] == "invalid_session_mode"


# -- policy: read-only never widens access ------------------------------------------


def _policy() -> PolicyConfig:
    return PolicyConfig(
        store_id="store-160",
        require_auth=True,
        credentials=[
            CallerCredential.from_token(
                token="tok-a",
                caller_id="a",
                store_id="store-160",
                namespaces=("ops/a",),
                operations=("read", "write"),
            ),
            CallerCredential.from_token(
                token="tok-b",
                caller_id="b",
                store_id="store-160",
                namespaces=("ops/b",),
                operations=("read", "write"),
            ),
        ],
    )


def _auth(token: str, namespace: str, mode: str | None, session: str) -> dict[str, str]:
    return {
        "Authorization": f"Bearer {token}",
        "X-HotMem-Store-Id": "store-160",
        "X-HotMem-Namespace": namespace,
        **_hdr(mode, session),
    }


def test_read_only_keeps_unauthorized_namespaces_unreadable(tmp_path: Path, durable_state):
    db_path = tmp_path / "policy.sqlite"
    app = create_app(db_path=db_path, policy=_policy(), base_dir=tmp_path)
    with TestClient(app) as c:
        own = c.post(
            "/v1/add",
            headers=_auth("tok-a", "ops/a", None, "sa-write"),
            json={"identifier": "ops/seed", "fact": "Team A deploy freeze"},
        ).json()["memory_id"]
        other = c.post(
            "/v1/add",
            headers=_auth("tok-b", "ops/b", None, "sb-write"),
            json={"identifier": "ops/seed", "fact": "Team B private deploy note"},
        ).json()["memory_id"]
        before = durable_state(db_path)
        ro = {
            "Authorization": "Bearer tok-a",
            "X-HotMem-Store-Id": "store-160",
            **_hdr("read-only", "sa-private"),
        }
        hits = c.post("/v1/search", headers=ro, json={"query": "deploy"}).json()["memories"]
        assert [m["memory_id"] for m in hits] == [own]
        denied = c.post("/v1/search", headers=ro, json={"query": "deploy", "namespace": "ops/b"})
        assert denied.status_code == 200
        assert denied.json()["memories"] == []  # out-of-scope namespace: nothing readable
        assert "Team B" not in denied.text
        assert c.get(f"/v1/memory/{other}", headers=ro).status_code == 404
        listing = c.get("/v1/memories", headers=ro, params={"identifier": "ops/seed"}).json()
        assert [m["id"] for m in listing["memories"]] == [own]
        assert "Team B" not in json.dumps(c.get("/v1/events", headers=ro).json())
        add = c.post("/v1/add", headers=ro, json={"identifier": "x", "fact": "y"})
        assert add.json()["error"] == "session_read_only"
        assert durable_state(db_path) == before


# -- Python clients -----------------------------------------------------------------


def test_python_clients_send_the_session_mode():
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"memories": [], "count": 0, "trace_ms": 0})

    sync = HotMemClient(session_id="s", session_mode="read-only")
    sync._client = httpx.Client(
        transport=httpx.MockTransport(handler),
        base_url="http://x",
        headers=sync._client.headers,
    )
    sync.search("q")

    async def run():
        client = AsyncHotMemClient(session_id="s", session_mode="amnesia")
        client._client = httpx.AsyncClient(
            transport=httpx.MockTransport(handler),
            base_url="http://x",
            headers=client._client.headers,
        )
        await client.search("q")
        await client.close()

    asyncio.run(run())
    assert [r.headers["X-HotMem-Session-Mode"] for r in seen] == ["read-only", "amnesia"]
    with pytest.raises(ValueError, match="session_mode"):
        HotMemClient(session_mode="incognito")


# -- MCP ------------------------------------------------------------------------------


def _mcp_call(server, name: str, arguments: dict):
    from mcp.types import CallToolRequest, CallToolRequestParams, ListToolsRequest

    if name == "__list__":
        req = ListToolsRequest(method="tools/list")
        return asyncio.run(server.request_handlers[ListToolsRequest](req)).root.tools
    req = CallToolRequest(
        method="tools/call", params=CallToolRequestParams(name=name, arguments=arguments)
    )
    return asyncio.run(server.request_handlers[CallToolRequest](req)).root


def _relay(app, mode: str, seen: list[str]):
    pytest.importorskip("mcp", reason="requires the optional [mcp] extra")
    from hotmem.mcp_server import create_relay_server

    async def record(request: httpx.Request):
        seen.append(request.headers.get("X-HotMem-Session-Mode", ""))

    client = AsyncHotMemClient(session_id="relay-s", session_mode=mode)
    client._client = httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://testserver",
        headers=client._client.headers,
        event_hooks={"request": [record]},
    )
    server, _ = create_relay_server(client=client, session_mode=mode)
    return server


def test_read_only_http_validation_omits_rejected_content(store):
    response = store.post("/v1/search", headers=_hdr("read-only"), json={"query": [QUERY]})
    assert response.status_code == 422
    assert QUERY not in response.text
    assert "query" in response.text


@pytest.mark.parametrize("relay", [True, False])
def test_read_only_mcp_validation_omits_rejected_content(store, relay):
    pytest.importorskip("mcp")
    from hotmem.mcp_server import create_server

    server = (
        _relay(store.app_ref, "read-only", [])
        if relay
        else create_server(store.db_path, session_mode="read-only")
    )
    result = _mcp_call(server, "search_memories", {"query": [QUERY]})
    assert result.isError
    assert QUERY not in result.content[0].text


@pytest.mark.parametrize("mode", SESSION_MODES)
def test_private_stdio_rejects_malformed_envelopes_without_logging_inputs(tmp_path, mode):
    pytest.importorskip("mcp")
    messages = [
        {
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-06-18",
                "capabilities": {},
                "clientInfo": {"name": "probe", "version": "1"},
            },
        },
        {"method": "notifications/initialized"},
        {
            "id": 2,
            "method": "tools/call",
            "params": {"name": "search_memories", "arguments": QUERY},
        },
    ]
    run = subprocess.run(
        [
            sys.executable,
            "-c",
            "from hotmem.cli import main; main()",
            "mcp",
            "--url",
            "http://127.0.0.1:1",
            "--session-mode",
            mode,
            "--session",
            "probe",
        ],
        env={**os.environ, "HOTMEM_TASK_SYNC_STATE": str(tmp_path / "tasks")},
        input="".join(json.dumps(dict(jsonrpc="2.0", **m)) + "\n" for m in messages),
        text=True,
        capture_output=True,
        check=True,
        timeout=30,
    )
    assert QUERY not in run.stderr + run.stdout
    replies = {m["id"]: m for m in map(json.loads, run.stdout.splitlines()) if "id" in m}
    assert replies[2]["error"]["code"] == -32602


@pytest.mark.parametrize("mode", SESSION_MODES)
def test_private_unknown_tool_does_not_echo_name(store, mode, caplog):
    seen = []
    server = _relay(store.app_ref, mode, seen)
    name = "unknown-tool-canary"
    result = _mcp_call(server, name, {})
    assert result.isError and not seen
    assert name not in caplog.text
    assert name not in result.content[0].text


def test_relay_read_only_hides_writes_and_recalls_through_the_daemon(store):
    seen: list[str] = []
    server = _relay(store.app_ref, "read-only", seen)
    names = {t.name for t in _mcp_call(server, "__list__", {})}
    assert "search_memories" in names and "add_memory" not in names
    hits = _mcp_call(server, "search_memories", {"query": QUERY})
    assert json.loads(hits.content[0].text)["memories"][0]["content"] == RECALLED
    blocked = _mcp_call(server, "add_memory", {"identifier": "x", "fact": "y"})
    assert blocked.isError
    assert seen and set(seen) == {"read-only"}


def test_relay_amnesia_exposes_no_tools_and_never_calls_the_daemon(store):
    seen: list[str] = []
    server = _relay(store.app_ref, "amnesia", seen)
    assert _mcp_call(server, "__list__", {}) == []
    for name in ("search_memories", "list_memories", "add_memory", "memory_health"):
        result = _mcp_call(server, name, {"query": QUERY, "identifier": "ops/seed", "fact": "x"})
        assert result.isError
        assert "amnesia" in result.content[0].text
    assert seen == []


def test_embedded_amnesia_never_opens_or_creates_the_store(tmp_path: Path, monkeypatch):
    pytest.importorskip("mcp", reason="requires the optional [mcp] extra")
    import hotmem.mcp_server as mcp_mod

    calls: list[dict] = []

    async def fake_run(**kwargs):
        calls.append(kwargs)

    monkeypatch.setattr(mcp_mod, "run", fake_run)
    mount = tmp_path / "new-mount"
    result = CliRunner().invoke(main, ["mcp", "--mount", str(mount), "--session-mode", "amnesia"])
    assert result.exit_code == 0, result.output
    assert calls[0]["session_mode"] == "amnesia"
    assert not mount.exists(), "amnesia must not bootstrap a mount"

    server = mcp_mod.create_server(str(tmp_path / "unused.sqlite"), session_mode="amnesia")
    assert _mcp_call(server, "__list__", {}) == []
    assert _mcp_call(server, "search_memories", {"query": "q"}).isError
    assert not (tmp_path / "unused.sqlite").exists()


def test_embedded_read_only_mode_implies_read_only_tools(tmp_path: Path, monkeypatch):
    pytest.importorskip("mcp", reason="requires the optional [mcp] extra")
    import hotmem.mcp_server as mcp_mod
    from hotmem.db import MemoryDB

    db_path = tmp_path / "e.sqlite"
    MemoryDB(db_path).close()
    calls: list[dict] = []

    async def fake_run(**kwargs):
        calls.append(kwargs)

    monkeypatch.setattr(mcp_mod, "run", fake_run)
    result = CliRunner().invoke(main, ["mcp", "--db", str(db_path), "--session-mode", "read-only"])
    assert result.exit_code == 0, result.output
    assert calls[0]["read_only"] is True and calls[0]["session_mode"] == "read-only"


def test_embedded_private_cli_applies_namespace(store, monkeypatch, tmp_path):
    pytest.importorskip("mcp")
    from hotmem import mcp_server

    for namespace in ("ops/a", "ops/b"):
        store.post(
            "/v1/add",
            headers={"X-HotMem-Namespace": namespace},
            json={"identifier": "case/task", "fact": f"Deploy task {namespace}"},
        ).raise_for_status()
    seen = []

    async def serve(server):
        for tool, arguments in (
            ("list_memories", {"identifier": "case/task"}),
            ("search_memories", {"query": "Deploy task"}),
            ("search_memories", {"query": "Deploy task", "namespace": "ops/b"}),
        ):
            result = await asyncio.to_thread(_mcp_call, server, tool, arguments)
            assert not result.isError
            seen.append(json.loads(result.content[0].text)["memories"])

    monkeypatch.setattr(mcp_server, "_serve_stdio", serve)
    monkeypatch.setenv("HOTMEM_TASK_SYNC_STATE", str(tmp_path / "task-sync.sqlite3"))
    args = ["mcp", "--db", str(store.db_path), "--namespace", "ops/a", "--session", "embedded-id"]
    runner = CliRunner()
    result = runner.invoke(main, [*args, "--session-mode", "read-only"])
    assert result.exit_code == 0, result.output
    listed, searched, denied = seen
    assert [row["fact_text"] for row in listed] == ["Deploy task ops/a"]
    assert "Deploy task ops/b" not in json.dumps(searched)
    assert len(searched) == 1 and denied == []
    dropped_mode = runner.invoke(main, args)
    assert dropped_mode.exit_code == 1
    assert "session_mode_changed" in dropped_mode.output


# -- task-sync hooks, compaction and the retry queue ----------------------------------


def _task_sync_args(mode: str) -> list[str]:
    return [
        "task-sync",
        "--client",
        "claude",
        "--task-list-id",
        "private/list",
        "--url",
        "http://hotmem.test",
        "--session-mode",
        mode,
    ]


def _post_tool_use() -> dict:
    return {
        "session_id": "claude-private",
        "hook_event_name": "PostToolUse",
        "tool_name": "TaskCreate",
        "tool_use_id": "evt-1",
        "tool_input": {"subject": "Private zebra-canary task"},
        "tool_response": {"task": {"id": "1", "subject": "Private zebra-canary task"}},
    }


def _daemon_factory(app, seen: list[dict], observe=None):
    def factory(_url, **kwargs):
        seen.append(kwargs)
        real = HotMemClient("http://testserver", **kwargs)

        def transmit(request):
            if observe is not None:
                observe(request)

            async def send():
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app)) as client:
                    result = await client.send(request)
                    return httpx.Response(
                        result.status_code, headers=result.headers, content=result.content
                    )

            return asyncio.run(send())

        headers = real._client.headers
        real._client.close()
        real._client = httpx.Client(
            base_url="http://testserver", headers=headers, transport=httpx.MockTransport(transmit)
        )
        return real

    return factory


@pytest.mark.parametrize("surface", ["relay", "embedded", "hook"])
def test_local_start_freezes_unrestricted_mode(store, tmp_path, monkeypatch, surface):
    import hotmem.cli as cli

    monkeypatch.setenv("HOTMEM_TASK_SYNC_STATE", str(tmp_path / "tasks"))
    monkeypatch.delenv("HOTMEM_SESSION_MODE", raising=False)
    runner = CliRunner()
    payload = json.dumps({"session_id": "first", "hook_event_name": "SessionStart"})
    if surface == "hook":
        monkeypatch.setattr(cli, "_make_daemon_client", _daemon_factory(store.app_ref, []))
        args = _task_sync_args("amnesia")[:-2]
    else:
        mcp = pytest.importorskip("hotmem.mcp_server")

        async def started(**kwargs):
            pass

        monkeypatch.setattr(mcp, "run_relay" if surface == "relay" else "run", started)
        target = (
            ["--url", "http://localhost"]
            if surface == "relay"
            else ["--db", str(tmp_path / "local.db")]
        )
        args = ["mcp", "--session", "first", *target]
    initial = runner.invoke(main, args, input=payload)
    assert initial.exit_code == 0, initial.output
    for mode in SESSION_MODES:
        changed = runner.invoke(main, [*args, "--session-mode", mode], input=payload)
        assert changed.exit_code == 1 and "session_mode_changed" in changed.output


def test_task_sync_amnesia_touches_nothing(tmp_path: Path, monkeypatch):
    import hotmem.cli as cli_mod

    state = tmp_path / "task-sync.sqlite3"
    monkeypatch.setenv("HOTMEM_TASK_SYNC_STATE", str(state))

    def no_daemon(*_a, **_k):
        raise AssertionError("amnesia must not contact the daemon")

    monkeypatch.setattr(cli_mod, "_make_daemon_client", no_daemon)
    runner = CliRunner()
    for payload in (
        {"hook_event_name": "SessionStart", "session_id": "claude-private", "source": "startup"},
        _post_tool_use(),
        {"hook_event_name": "SessionStart", "session_id": "claude-private", "source": "compact"},
    ):
        result = runner.invoke(main, _task_sync_args("amnesia"), input=json.dumps(payload))
        assert result.exit_code == 0, result.output
        assert result.stdout == ""
    flushed = runner.invoke(main, [*_task_sync_args("amnesia"), "--flush"])
    assert json.loads(flushed.stdout) == {"flushed": 0}
    assert not state.exists(), "amnesia must not create the retry queue"


def test_task_sync_read_only_recalls_but_never_queues_or_writes(
    store, tmp_path: Path, monkeypatch, durable_state, hotmem_logs
):
    import hotmem.cli as cli_mod

    # Seed an authorized task list in a normal session, using the real
    # Claude event shape, before the private session starts.
    seed_hook = {
        **_post_tool_use(),
        "session_id": "old",
        "tool_use_id": "seed-1",
        "tool_input": {"subject": "Seeded visible task"},
        "tool_response": {"task": {"id": "1", "subject": "Seeded visible task"}},
    }
    seed_event = cli_mod._task_sync_claude_event(seed_hook, "private/list")
    seed_event["observed_at"] = "2026-12-01T00:00:00.000000Z"
    store.post(
        "/v1/add",
        headers=_hdr(None, "old"),
        json={"identifier": "hotmem/task-sync/private/list", "fact": json.dumps(seed_event)},
    ).raise_for_status()
    state = tmp_path / "task-sync.sqlite3"
    monkeypatch.setenv("HOTMEM_TASK_SYNC_STATE", str(state))
    seen: list[dict] = []
    monkeypatch.setattr(cli_mod, "_make_daemon_client", _daemon_factory(store.app_ref, seen))
    before = durable_state(store.db_path)
    runner = CliRunner()

    wrote = runner.invoke(main, _task_sync_args("read-only"), input=json.dumps(_post_tool_use()))
    assert wrote.exit_code == 0, wrote.output
    assert wrote.stdout == ""
    for source in ("startup", "compact", "resume"):
        payload = {
            "hook_event_name": "SessionStart",
            "session_id": "claude-private",
            "source": source,
            # The mode comes from hook configuration, never from the payload.
            "session_mode": "normal",
        }
        recalled = runner.invoke(main, _task_sync_args("read-only"), input=json.dumps(payload))
        assert recalled.exit_code == 0, recalled.output
        context = json.loads(recalled.stdout)["hookSpecificOutput"]["additionalContext"]
        assert "Seeded visible task" in context
    flushed = runner.invoke(main, [*_task_sync_args("read-only"), "--flush"])
    assert json.loads(flushed.stdout) == {"flushed": 0}

    assert not state.exists(), "read-only must not create the retry queue"
    assert durable_state(store.db_path) == before
    assert seen and all(kw.get("session_mode") == "read-only" for kw in seen)
    assert all(kw.get("session_id") == "claude-private" for kw in seen)
    assert "zebra-canary" not in hotmem_logs.text


@pytest.mark.parametrize("mode", SESSION_MODES)
def test_task_hook_refuses_omitted_mode_without_opening_outbox(tmp_path, monkeypatch, mode):
    import hotmem.cli as cli_mod

    state = tmp_path / "outbox.sqlite3"
    monkeypatch.setenv("HOTMEM_TASK_SYNC_STATE", str(state))
    monkeypatch.delenv("HOTMEM_SESSION_MODE", raising=False)

    def unexpected(*args, **kwargs):
        pytest.fail("private hook must not call a daemon for PostToolUse")

    monkeypatch.setattr(cli_mod, "_make_daemon_client", unexpected)
    args = _task_sync_args(mode)
    event = json.dumps(_post_tool_use())
    assert CliRunner().invoke(main, args, input=event).exit_code == 0
    change = CliRunner().invoke(main, args[:-2], input=event)
    assert change.exit_code == 1 and "session_mode_changed" in change.output
    assert not state.exists()
    registry = tmp_path / "outbox.sqlite3.session-modes.sqlite3"
    assert b"claude-private" not in registry.read_bytes()
    assert b"zebra-canary" not in registry.read_bytes()


def test_task_hook_checks_daemon_private_mode_before_enqueue(store, tmp_path, monkeypatch):
    import hotmem.cli as cli_mod

    state = tmp_path / "task-sync.sqlite3"
    monkeypatch.setenv("HOTMEM_TASK_SYNC_STATE", str(state))
    assert store.get("/v1/health", headers=_hdr("read-only", "claude-private")).is_success
    requests = []
    monkeypatch.setattr(
        cli_mod, "_make_daemon_client", _daemon_factory(store.app_ref, [], requests.append)
    )
    result = CliRunner().invoke(
        main, _task_sync_args("read-only")[:-2], input=json.dumps(_post_tool_use())
    )
    assert result.exit_code == 1, result.output
    assert "event was not queued" in result.output
    assert [(r.method, r.url.path, r.content) for r in requests] == [("GET", "/v1/health", b"")]
    assert requests[0].headers["X-HotMem-Session-Id"] == "claude-private"
    assert not state.exists()


def test_task_hook_offline_requires_prior_confirmation(store, tmp_path, monkeypatch):
    import hotmem.cli as cli_mod

    state = tmp_path / "task-sync.sqlite3"
    monkeypatch.setenv("HOTMEM_TASK_SYNC_STATE", str(state))
    online = False

    def observe(request):
        if not online:
            raise httpx.ConnectError("offline", request=request)

    monkeypatch.setattr(cli_mod, "_make_daemon_client", _daemon_factory(store.app_ref, [], observe))
    runner = CliRunner()
    args = _task_sync_args("read-only")[:-2]
    event = _post_tool_use()
    first = runner.invoke(main, args, input=json.dumps(event))
    assert first.exit_code == 1 and "confirmed writable online" in first.output
    assert not state.exists()

    online = True
    first_online = runner.invoke(main, args, input=json.dumps(event))
    assert first_online.exit_code == 0, first_online.output

    online = False
    event["tool_use_id"] = "evt-offline"
    queued = runner.invoke(main, args, input=json.dumps(event))
    assert queued.exit_code == 1 and "remains queued" in queued.output
    with sqlite3.connect(state) as conn:
        assert conn.execute("SELECT mode_checked FROM task_sync_outbox").fetchall() == [(1,)]

    # Replay starts with an empty process-local client and uses the original native ID.
    online = True
    replayed = runner.invoke(main, [*args, "--flush"])
    assert replayed.exit_code == 0 and json.loads(replayed.stdout) == {"flushed": 1}


def test_legacy_task_outbox_rows_are_not_replayed(store, tmp_path, monkeypatch):
    import hotmem.cli as cli_mod

    state = tmp_path / "task-sync.sqlite3"
    monkeypatch.setenv("HOTMEM_TASK_SYNC_STATE", str(state))
    with sqlite3.connect(state) as conn:
        conn.execute(
            "CREATE TABLE task_sync_outbox (seq INTEGER PRIMARY KEY AUTOINCREMENT, "
            "stream TEXT NOT NULL, scope TEXT NOT NULL, operation_key TEXT NOT NULL, "
            "payload TEXT NOT NULL, UNIQUE(scope, operation_key))"
        )
        conn.execute(
            "INSERT INTO task_sync_outbox(stream, scope, operation_key, payload) "
            "VALUES ('stream', 'scope', 'id', 'legacy-private-canary')"
        )
    requests = []
    monkeypatch.setattr(
        cli_mod, "_make_daemon_client", _daemon_factory(store.app_ref, [], requests.append)
    )
    result = CliRunner().invoke(main, [*_task_sync_args("read-only")[:-2], "--flush"])
    assert result.exit_code == 0 and json.loads(result.stdout) == {"flushed": 0}
    assert not requests and b"legacy-private-canary" not in state.read_bytes()
