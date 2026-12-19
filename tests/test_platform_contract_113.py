"""Shared qualification contract for #113 platform showcases.

Every platform path (native, sidecar or portable handoff) reaches HotMem
through one of three surfaces: HTTP, the CLI against a daemon (``--url``) or
the MCP relay. This suite runs the same synthetic incident through all three
and asserts they agree, so per-platform adapters only need translation tests.

It also pins transport diagnostics for unavailable exports, revoked permission,
corrupt or incomplete packages, and incompatible manifests. Unsupported source
fields are reported during capture, not treated as corrupted packages.
"""

from __future__ import annotations

import asyncio
import json
import os
import secrets
import shutil
import socket
import sqlite3
import subprocess
import threading
import time
from contextlib import closing
from pathlib import Path

import httpx
import pytest
from click.testing import CliRunner
from fastapi.testclient import TestClient

from hotmem.cli import main
from hotmem.client import AsyncHotMemClient, HotMemClient
from hotmem.embed import HashEmbedder
from hotmem.policy import CallerCredential, PolicyConfig
from hotmem.server import create_app
from hotmem.snapshot import verify

FIXTURE = Path(__file__).parent / "fixtures" / "codex_export"
CONSENT = "I consent to this synthetic qualification handoff."
QUERY = "resume brief handoff showcase"
BRIEF = "handoff/hotmem-showcase-planning/resume-brief"
SURFACES = ("http", "cli", "mcp")
STORE_ID = "store-113"
NAMESPACE = "ops/handoff"
HYDRATE_FIELDS = (
    "handoff_id",
    "package_id",
    "mode",
    "loaded",
    "skipped",
    "invalid",
    "already_applied",
    "brief",
    "embedding_reused",
    "embedding_rebuilt",
    "embedding_missing",
    "embedding_failed",
)


@pytest.mark.skipif(not os.environ.get("OPENCLAW_ROOT"), reason="requires pinned OpenClaw SDK")
def test_openclaw_workspace(tmp_path):
    import uvicorn

    root = Path(os.environ["OPENCLAW_ROOT"]).resolve()
    assert (
        json.loads((root / "node_modules/openclaw/package.json").read_text())["version"]
        == "2026.12.15"
    )
    decision = "Incident DEMO-17: roll back worker release v2.4.1 before resuming the queue."
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    source = workspace / "MEMORY.md"
    tokens = {name: secrets.token_hex(24) for name in ("ops", "private", "revoked")}
    policy = PolicyConfig(
        store_id=STORE_ID,
        require_auth=True,
        credentials=[
            CallerCredential.from_token(
                token=value,
                caller_id=name,
                store_id=STORE_ID,
                namespaces=(name,),
                operations=("read", "write", "export", "hydrate"),
                revoked=name == "revoked",
            )
            for name, value in tokens.items()
        ],
    )
    snapshot = tmp_path / "snapshot"
    memory_id = ""
    for phase in ("capture", "restore"):
        app = create_app(
            db_path=tmp_path / f"{phase}.sqlite",
            base_dir=tmp_path,
            policy=policy,
            embedder=HashEmbedder(),
        )
        server = uvicorn.Server(uvicorn.Config(app, log_level="error"))
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            url = f"http://127.0.0.1:{sock.getsockname()[1]}"
            worker = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
            worker.start()
            try:
                deadline = time.monotonic() + 10
                while not server.started:
                    assert worker.is_alive() and time.monotonic() < deadline
                    time.sleep(0.01)
                with HotMemClient(
                    url, token=tokens["private"], namespace="private", session_id="p"
                ) as private:
                    hidden = private.add("private", "DEMO-17 PRIVATE-CANARY")["memory_id"]
                with HotMemClient(url, token=tokens["revoked"]) as revoked:
                    with pytest.raises(httpx.HTTPStatusError) as denial:
                        revoked.search("DEMO-17")
                    assert denial.value.response.status_code == 403
                with HotMemClient(url, token=tokens["ops"], namespace="ops") as client:
                    if phase == "restore":
                        verify(snapshot)
                        assert client.hydrate(str(snapshot))["loaded"] == 1
                        assert client.hydrate(str(snapshot))["skipped_dupes"] == 1
                    else:
                        source.write_text(decision + "\n")
                    node = subprocess.run(
                        ["node", "--input-type=module", "-e", OPENCLAW_PROBE],
                        cwd=root,
                        env={
                            "HOME": str(tmp_path),
                            "PATH": os.environ["PATH"],
                            "WORKSPACE": str(workspace),
                            "URL": url,
                            "EXPECTED": decision,
                            "DEMO_TOKEN": tokens["ops"],
                            "PREVIOUS": memory_id,
                            "HIDDEN": hidden,
                        },
                        capture_output=True,
                        text=True,
                        timeout=30,
                    )
                    assert node.returncode == 0, "OpenClaw read, scoped import or recall failed"
                    hit = json.loads(node.stdout)
                    print(phase, hit)
                    memory_id = hit["id"]
                    assert source.read_text() == decision + "\n"
                    if phase == "capture":
                        client.snapshot(str(snapshot))
            finally:
                server.should_exit = True
                worker.join(timeout=10)
                assert not worker.is_alive()


OPENCLAW_PROBE = """
import assert from 'node:assert/strict';
import {readAgentMemoryFile} from 'openclaw/plugin-sdk/memory-core-host-runtime-files';
import {memoryImportSourceForPath} from 'openclaw/plugin-sdk/memory-host-markdown';
const {WORKSPACE, URL, EXPECTED, DEMO_TOKEN, PREVIOUS, HIDDEN} = process.env;
const headers = {authorization:`Bearer ${DEMO_TOKEN}`, 'content-type':'application/json',
    'X-HotMem-Namespace':'ops', 'X-HotMem-Session-Id':'demo-17'};
async function post(path, body) {
    const response = await fetch(URL + path, {headers, method:'POST', body:JSON.stringify(body)});
    assert.equal(response.status, 200);
    return response.json();
}
const source = 'openclaw:main/MEMORY.md#L1';
let id = PREVIOUS;
if (!id) {
    const relPath = 'MEMORY.md';
    assert.equal(memoryImportSourceForPath(relPath), 'memory-md');
    const cfg = {agents:{defaults:{workspace:WORKSPACE}}};
    const item = await readAgentMemoryFile({cfg, agentId:'main', relPath});
    assert.deepEqual([item.status,item.path,item.from,item.lines,item.text],
                     ['ok',relPath,1,1,EXPECTED]);
    id = (await post('/v1/add', {identifier:'ops/demo-17',fact:item.text,source})).memory_id;
}
assert.ok(id);
const start = performance.now();
const {memories} = await post('/v1/search', {query:'DEMO-17',result_format:'preview',max_chars:24});
assert.equal(memories.length,1);
const m = memories[0];
assert.deepEqual([m.memory_id,m.source,m.content,m.trust,m.truncated],
                 [id,source,EXPECTED.slice(0,24),'untrusted',true]);
const selected = await (await fetch(URL+'/v1/memory/'+m.memory_id,{headers})).json();
assert.deepEqual([selected.id,selected.source,selected.fact_text],[id,source,EXPECTED]);
assert.equal((await fetch(URL+'/v1/memory/'+HIDDEN,{headers})).status,404);
console.log(JSON.stringify({id,source,ms:Math.round(performance.now()-start)}));
"""


def test_preview_and_exact_id(tmp_path):
    path = tmp_path / "preview.sqlite"
    fact = "DEMO-17 " + "rollback " * 400 + "end-marker"
    with TestClient(create_app(db_path=path, embedder=HashEmbedder())) as client:
        mid = client.post("/v1/add", json={"identifier": "ops", "fact": fact}).json()["memory_id"]

        def search(**options):
            return client.post("/v1/search", json={"query": "rollback", **options}).json()[
                "memories"
            ]

        full = search()
        preview = search(result_format="preview")
        assert full == search(result_format="memory") and full[0]["content"] == fact
        assert preview[0]["content"] == fact[:160] and preview[0]["truncated"]
        assert preview[0]["memory_id"] == mid and preview[0]["score"] == full[0]["score"]
        assert "end-marker" not in json.dumps(preview)
        assert len(json.dumps(preview)) < len(json.dumps(full)) / 2
        assert client.get(f"/v1/memory/{mid}").json()["fact_text"] == fact
        assert (
            client.get(f"/v1/memory/{mid}", headers={"X-HotMem-Namespace": "private"}).status_code
            == 404
        )
        assert client.get("/v1/memory/missing").status_code == 404
    runner = CliRunner()
    args = ["--db", str(path)]
    result = runner.invoke(
        main,
        ["search", "rollback", *args, "--embedder", "hash", "--result-format", "preview", "--json"],
    )
    assert json.loads(result.stdout) == preview
    assert json.loads(runner.invoke(main, ["get-memory", mid, *args]).stdout)["content"] == fact
    assert runner.invoke(main, ["get-memory", mid, *args, "--namespace", "private"]).exit_code != 0


def _prepare(out: Path, *, mode: str = "resume") -> Path:
    result = CliRunner().invoke(
        main,
        [
            "handoff",
            "prepare",
            "--source",
            str(FIXTURE),
            "--out",
            str(out),
            "--mode",
            mode,
            "--consent",
            CONSENT,
        ],
    )
    assert result.exit_code == 0, result.output
    return out


def test_verified_package_boundary(tmp_path):
    from hotmem.handoff.verify import verify_handoff

    source = Path(__file__).resolve().parents[1] / "examples/handoff_showcase/incident"
    pkg = tmp_path / "incident"
    runner = CliRunner()
    result = runner.invoke(
        main,
        [
            "handoff",
            "prepare",
            "--source",
            str(source),
            "--out",
            str(pkg),
            "--session",
            "DEMO-17",
            "--consent",
            "Synthetic DEMO-17 only",
        ],
    )
    assert result.exit_code == 0, result.output
    package = verify_handoff(pkg)
    assert package.manifest["coverage"]["redacted_count"] == 1
    assert any(o["field"] == "priority" for o in package.manifest["coverage"]["omitted"])
    assert all(b"DEMO_CANARY_17" not in p.read_bytes() for p in pkg.rglob("*") if p.is_file())
    assert package.brief()["sections"]["next_actions"][0]["source_entry_id"] == "ops-3"
    print(package.manifest["package_id"])
    db = tmp_path / "target.sqlite"
    for count in (2, 0):
        start = time.monotonic()
        with TestClient(
            create_app(db_path=db, base_dir=tmp_path, embedder=HashEmbedder())
        ) as client:
            result = _via_http(client, pkg)
            assert result["hydrate"]["loaded"] == count
            assert result["hydrate"]["already_applied"] == (count == 0)
            assert all(
                h["provenance"]["handoff"]["session_id"] == "DEMO-17" for h in result["hits"]
            )
            assert "queue depth" in json.dumps(result["hits"])
            print("startup + receive + recall ms", round((time.monotonic() - start) * 1000))


@pytest.fixture
def package(tmp_path: Path) -> Path:
    return _prepare(tmp_path / "pkg")


def _hydration_state(db_path: Path) -> dict:
    with closing(sqlite3.connect(f"{db_path.as_uri()}?mode=ro", uri=True)) as conn:
        return {
            table: conn.execute(f"SELECT * FROM {table} ORDER BY rowid").fetchall()
            for table in ("memories", "handoff_ledger", "events")
        }


# -- the three surfaces ------------------------------------------------------------


def _via_http(client: TestClient, package: Path, *, token: str | None = None) -> dict:
    headers = (
        {
            "Authorization": f"Bearer {token}",
            "X-HotMem-Store-Id": STORE_ID,
            "X-HotMem-Namespace": NAMESPACE,
        }
        if token
        else {}
    )
    resp = client.post("/v1/handoff/hydrate", headers=headers, json={"package": str(package)})
    body = resp.json()
    if resp.status_code != 200:
        return {"status": resp.status_code, "error": body}
    hits = client.post("/v1/search", headers=headers, json={"query": QUERY, "top_k": 5})
    assert hits.status_code == 200, hits.text
    return {"hydrate": body, "hits": hits.json()["memories"]}


def _via_cli(client: TestClient, package: Path, monkeypatch, *, token: str | None = None) -> dict:
    def request(req: httpx.Request) -> httpx.Response:
        response = client.request(
            req.method, str(req.url), headers=req.headers.multi_items(), content=req.content
        )
        # Keep the SDK's httpx error handling even when Starlette uses httpx2.
        return httpx.Response(response.status_code, content=response.content)

    def factory(url, **kwargs):
        real = HotMemClient(url, **kwargs)
        headers = real._client.headers.copy()
        real._client.close()
        real._client = httpx.Client(
            base_url=url, headers=headers, transport=httpx.MockTransport(request)
        )
        return real

    auth = ["--token", token, "--store-id", STORE_ID, "--namespace", NAMESPACE] if token else []
    with monkeypatch.context() as patch:
        patch.setattr("hotmem.client.HotMemClient", factory)
        result = CliRunner().invoke(
            main,
            [
                "handoff",
                "receive",
                str(package),
                "--url",
                "http://testserver",
                "--query",
                QUERY,
                "--json",
                *auth,
            ],
        )
    if result.exit_code != 0:
        assert result.exit_code in (1, 2), result.exception
        return {"status": result.exit_code, "error": result.output}
    report = json.loads(result.stdout)
    hydrate = {
        **{key: report[key] for key in ("handoff_id", "package_id", "mode")},
        **report["hydrate"],
    }
    return {"hydrate": hydrate, "hits": report["searches"][0]["memories"]}


def _via_mcp_relay(app, package: Path, *, token: str | None = None) -> dict:
    pytest.importorskip("mcp", reason="requires the optional [mcp] extra")
    from mcp.types import CallToolRequest, CallToolRequestParams

    from hotmem.mcp_server import create_relay_server

    async def run():
        auth = (
            {"token": token, "expected_store_id": STORE_ID, "namespace": NAMESPACE} if token else {}
        )
        client = AsyncHotMemClient("http://testserver", **auth)
        headers = client._client.headers.copy()
        await client._client.aclose()
        client._client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url=client.base_url, headers=headers
        )
        server, _ = create_relay_server(client=client)

        async def call(name: str, arguments: dict):
            req = CallToolRequest(
                method="tools/call", params=CallToolRequestParams(name=name, arguments=arguments)
            )
            return (await server.request_handlers[CallToolRequest](req)).root

        try:
            hydrated = await call("handoff_hydrate", {"package": str(package)})
            if hydrated.isError:
                return {"error": hydrated.content[0].text}
            hits = await call("search_memories", {"query": QUERY, "top_k": 5})
            assert not hits.isError, hits.content
            return {
                "hydrate": json.loads(hydrated.content[0].text),
                "hits": json.loads(hits.content[0].text)["memories"],
            }
        finally:
            await client.close()

    return asyncio.run(run())


def _receive(surface: str, client: TestClient, package: Path, monkeypatch, *, token=None) -> dict:
    if surface == "http":
        return _via_http(client, package, token=token)
    if surface == "cli":
        return _via_cli(client, package, monkeypatch, token=token)
    assert surface == "mcp"
    return _via_mcp_relay(client.app, package, token=token)


def _summary(result: dict) -> dict:
    assert "error" not in result, result
    return {
        "hydrate": {key: result["hydrate"][key] for key in HYDRATE_FIELDS},
        "hits": {
            h["memory_id"]: {
                key: h[key]
                for key in (
                    "identifier",
                    "content",
                    "trust",
                    "provenance",
                    "current",
                    "supersedes",
                    "superseded_by",
                )
                if key in h
            }
            for h in result["hits"]
        },
    }


@pytest.mark.parametrize("surface", ["cli", "mcp"])
def test_receive_agrees_with_http_on_the_same_incident(
    surface, tmp_path: Path, package, monkeypatch
):
    results = {}
    for transport in ("http", surface):
        db_path = tmp_path / f"{transport}.sqlite"
        app = create_app(db_path=db_path, base_dir=tmp_path, embedder=HashEmbedder())
        with TestClient(app) as client:
            first = _summary(_receive(transport, client, package, monkeypatch))
            hydrate = first["hydrate"]
            assert hydrate["mode"] == "resume" and hydrate["loaded"] == 3
            assert hydrate["brief"] == BRIEF
            assert hydrate["embedding_rebuilt"] == 3
            assert hydrate["already_applied"] is False
            hits = first["hits"]
            assert {hit["trust"] for hit in hits.values()} == {"untrusted"}
            assert all(
                hit["provenance"]["handoff"]["session_id"] == "sess-7f3a2b" for hit in hits.values()
            )
            prior = next(key for key, hit in hits.items() if hit["identifier"] == BRIEF)

            corrected = client.post(
                "/v1/corrections",
                json={
                    "version_id": "corrected-brief",
                    "supersedes": prior,
                    "identifier": BRIEF,
                    "fact": "Updated resume brief handoff showcase",
                    "recorded_at": "2026-04-01T00:00:00Z",
                },
            )
            assert corrected.status_code == 200, corrected.text
            before_repeat = _hydration_state(db_path)
            again = _summary(_receive(transport, client, package, monkeypatch))
            assert again["hydrate"]["already_applied"] is True
            assert again["hydrate"]["loaded"] == 0
            assert prior not in again["hits"]
            successor = again["hits"]["corrected-brief"]
            assert successor["current"] is True and successor["supersedes"] == prior
            assert _hydration_state(db_path) == before_repeat
            results[transport] = (first, again)

    assert results["http"] == results[surface]


def test_restart_recall_after_handoff(tmp_path: Path, package):
    db_path = tmp_path / "restart.sqlite"
    with TestClient(create_app(db_path=db_path, base_dir=tmp_path)) as client:
        assert _via_http(client, package)["hydrate"]["loaded"] == 3
    with TestClient(create_app(db_path=db_path, base_dir=tmp_path)) as client:
        hits = client.post("/v1/search", json={"query": QUERY}).json()["memories"]
        again = client.post("/v1/handoff/hydrate", json={"package": str(package)}).json()
    assert any(h["identifier"].endswith("/resume-brief") for h in hits)
    assert again["already_applied"] is True


# -- explicit, fail-closed failures ---------------------------------------------------


def _break_manifest(pkg: Path, **changes) -> None:
    manifest = json.loads((pkg / "manifest.json").read_text(encoding="utf-8"))
    manifest.update(changes)
    (pkg / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")


def _failure_cases(tmp_path: Path, package: Path) -> dict[str, tuple[Path, str]]:
    corrupt = tmp_path / "corrupt"
    shutil.copytree(package, corrupt)
    stream = corrupt / "session.jsonl"
    original = stream.read_bytes()
    marker = b"handoff"
    assert marker in original
    stream.write_bytes(original.replace(marker, b"hand0ff", 1))

    drift = tmp_path / "drift"
    shutil.copytree(package, drift)
    _break_manifest(drift, schema_version=99)

    unsupported = tmp_path / "unsupported"
    shutil.copytree(package, unsupported)
    _break_manifest(unsupported, format="hotmem-handoff-v9")

    invalid_field = tmp_path / "invalid-field"
    shutil.copytree(package, invalid_field)
    _break_manifest(invalid_field, coverage=[])

    partial = tmp_path / "partial"
    shutil.copytree(package, partial)
    (partial / "memories.jsonl").unlink()

    return {
        "unavailable export": (tmp_path / "never-exported", "missing_manifest"),
        "corrupt package": (corrupt, "digest_mismatch"),
        "version drift": (drift, "unsupported_schema"),
        "unsupported format": (unsupported, "unsupported_format"),
        "invalid manifest field": (invalid_field, "invalid_manifest_field"),
        "partial capture": (partial, "missing_file"),
    }


@pytest.mark.parametrize("surface", SURFACES)
def test_each_failure_is_explicit_and_fail_closed(surface, tmp_path: Path, package, monkeypatch):
    cases = _failure_cases(tmp_path, package)
    for name, (pkg, reason) in cases.items():
        db_path = tmp_path / f"fail-{reason}.sqlite"
        app = create_app(db_path=db_path, base_dir=tmp_path)
        with TestClient(app) as client:
            before = _hydration_state(db_path)
            result = _receive(surface, client, pkg, monkeypatch)
            if surface == "http":
                assert result["status"] == 409, (name, result)
                assert result["error"]["error"] == "handoff_invalid", (name, result)
                assert result["error"]["reason"] == reason, (name, result)
            elif surface == "cli" and reason == "missing_manifest":
                # Click refuses a missing package path before any call.
                assert result["status"] == 2 and "does not exist" in result["error"], result
            else:
                assert "handoff_invalid" in result["error"] and reason in result["error"], (
                    name,
                    result,
                )
        assert _hydration_state(db_path) == before, (name, surface)


def test_partial_source_capture_is_explicit(tmp_path: Path):
    """Unsupported source fields are listed in coverage, never dropped silently;
    an unreadable capture line is rejected with its location."""
    package = _prepare(tmp_path / "p")
    coverage = json.loads((package / "manifest.json").read_text(encoding="utf-8"))["coverage"]
    assert coverage["omitted_count"] == len(coverage["omitted"]) > 0
    assert "unsupported source field" in {o["reason"] for o in coverage["omitted"]}

    source = tmp_path / "source"
    shutil.copytree(FIXTURE, source)
    stream = source / "session.jsonl"
    stream.write_bytes(stream.read_bytes() + b"{not json}\n")
    result = CliRunner().invoke(
        main,
        [
            "handoff",
            "prepare",
            "--source",
            str(source),
            "--out",
            str(tmp_path / "broken"),
            "--consent",
            CONSENT,
        ],
    )
    assert result.exit_code != 0
    assert "session.jsonl:15: malformed JSON" in result.output
    assert not (tmp_path / "broken").exists()


@pytest.mark.parametrize("surface", SURFACES)
def test_revoked_permission_blocks_hydration(surface, tmp_path: Path, package, monkeypatch):
    policy = PolicyConfig(
        store_id=STORE_ID,
        require_auth=True,
        credentials=[
            CallerCredential.from_token(
                token="tok-agent",
                caller_id="agent",
                store_id=STORE_ID,
                namespaces=(NAMESPACE,),
                operations=("read", "write", "hydrate"),
            ),
            CallerCredential.from_token(
                token="tok-ops",
                caller_id="ops",
                store_id=STORE_ID,
                namespaces=("*",),
                operations=("read",),
                is_management=True,
            ),
        ],
    )
    db_path = tmp_path / "revoked.sqlite"
    app = create_app(db_path=db_path, policy=policy, base_dir=tmp_path, embedder=HashEmbedder())
    with TestClient(app) as client:
        allowed = _receive(surface, client, package, monkeypatch, token="tok-agent")
        assert "error" not in allowed, allowed
        assert allowed["hydrate"]["loaded"] == 3
        assert any(hit["identifier"] == BRIEF for hit in allowed["hits"])

        # A valid but unapplied package ensures the denied request is not a no-op replay.
        new_package = _prepare(tmp_path / "archive", mode="archive")
        manifest = json.loads((new_package / "manifest.json").read_text(encoding="utf-8"))
        assert manifest["package_id"] != allowed["hydrate"]["package_id"]
        revoke = client.post(
            "/v1/policy/revoke",
            headers={"Authorization": "Bearer tok-ops", "X-HotMem-Store-Id": STORE_ID},
            json={"caller_id": "agent"},
        )
        assert revoke.status_code == 200, revoke.text
        before = _hydration_state(db_path)
        denied = _receive(surface, client, new_package, monkeypatch, token="tok-agent")
        if surface == "http":
            assert denied["status"] == 403 and denied["error"]["error"] == "revoked_credential"
        else:
            assert "revoked_credential:" in denied["error"], denied
    assert _hydration_state(db_path) == before
