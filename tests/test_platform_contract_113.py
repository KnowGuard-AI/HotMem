"""Shared qualification contract for #113 platform showcases.

Every platform path (native, sidecar or portable handoff) reaches HotMem
through one of three surfaces: HTTP, the CLI against a daemon (``--url``) or
the MCP relay. This suite runs the same synthetic incident through all three
and asserts they agree, so per-platform adapters only need translation tests.

It also pins the explicit, actionable failure for each case #113 names:
unavailable export, revoked permission, corrupt package, version drift,
partial capture and unsupported fields. Every failure is fail-closed: no
partial hydration.
"""

from __future__ import annotations

import asyncio
import json
import shutil
from pathlib import Path

import httpx
import pytest
from click.testing import CliRunner
from fastapi.testclient import TestClient

from hotmem.cli import main
from hotmem.client import AsyncHotMemClient
from hotmem.server import create_app

FIXTURE = Path(__file__).parent / "fixtures" / "codex_export"
CONSENT = "I consent to this synthetic qualification handoff."
QUERY = "resume brief handoff showcase"


def _prepare(out: Path, source: Path = FIXTURE) -> Path:
    result = CliRunner().invoke(
        main,
        ["handoff", "prepare", "--source", str(source), "--out", str(out), "--consent", CONSENT],
    )
    assert result.exit_code == 0, result.output
    return out


@pytest.fixture
def package(tmp_path: Path) -> Path:
    return _prepare(tmp_path / "pkg")


def _row_count(db_path: Path) -> int:
    import sqlite3

    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        return conn.execute("SELECT COUNT(*) FROM memories").fetchone()[0]
    finally:
        conn.close()


# -- the three surfaces ------------------------------------------------------------


def _via_http(client: TestClient, package: Path) -> dict:
    resp = client.post("/v1/handoff/hydrate", json={"package": str(package)})
    body = resp.json()
    if resp.status_code != 200:
        return {"error": body}
    hits = client.post("/v1/search", json={"query": QUERY, "top_k": 5}).json()["memories"]
    return {"hydrate": body, "hits": hits}


def _via_cli(app, package: Path, monkeypatch) -> dict:
    import hotmem.cli as cli_mod
    from hotmem.client import HotMemClient

    def factory(_url, **kwargs):
        real = HotMemClient("http://testserver", **kwargs)
        headers = dict(real._client.headers)
        real._client.close()
        real._client = TestClient(app, base_url="http://testserver", headers=headers)
        return real

    monkeypatch.setattr(cli_mod, "_make_daemon_client", factory)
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
        ],
    )
    if result.exit_code != 0:
        return {"error": result.output}
    report = json.loads(result.stdout)
    hydrate = {"mode": report["mode"], **report["hydrate"]}
    return {"hydrate": hydrate, "hits": report["searches"][0]["memories"]}


def _via_mcp_relay(app, package: Path) -> dict:
    from mcp.types import CallToolRequest, CallToolRequestParams

    from hotmem.mcp_server import create_relay_server

    async def run():
        client = AsyncHotMemClient()
        client._client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver"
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
            return {
                "hydrate": json.loads(hydrated.content[0].text),
                "hits": json.loads(hits.content[0].text)["memories"],
            }
        finally:
            await client.close()

    return asyncio.run(run())


def _summary(result: dict) -> dict:
    hydrate = result["hydrate"]
    return {
        "mode": hydrate["mode"],
        "loaded": hydrate["loaded"],
        "skipped": hydrate["skipped"],
        "invalid": hydrate["invalid"],
        "already_applied": hydrate["already_applied"],
        "hits": sorted(
            (h["identifier"], h["content"], h["trust"], h["current"]) for h in result["hits"]
        ),
        "provenance": sorted(json.dumps(h["provenance"], sort_keys=True) for h in result["hits"]),
    }


def test_http_cli_and_mcp_relay_agree_on_the_same_incident(tmp_path: Path, package, monkeypatch):
    results = {}
    for surface in ("http", "cli", "mcp"):
        app = create_app(db_path=tmp_path / f"{surface}.sqlite", base_dir=tmp_path)
        with TestClient(app) as client:
            if surface == "http":
                first = _via_http(client, package)
                again = _via_http(client, package)
            elif surface == "cli":
                first = _via_cli(app, package, monkeypatch)
                again = _via_cli(app, package, monkeypatch)
            else:
                first = _via_mcp_relay(app, package)
                again = _via_mcp_relay(app, package)
        assert "error" not in first, (surface, first)
        assert again["hydrate"]["already_applied"] is True, surface
        assert again["hydrate"]["loaded"] == 0, surface
        results[surface] = _summary(first)

    assert results["http"] == results["cli"] == results["mcp"]
    summary = results["http"]
    assert summary["mode"] == "resume" and summary["loaded"] == 3
    identifiers = {hit[0] for hit in summary["hits"]}
    assert "handoff/hotmem-showcase-planning/resume-brief" in identifiers
    # Recall is typed, untrusted data with handoff provenance (#164).
    assert {hit[2] for hit in summary["hits"]} == {"untrusted"}
    assert all("sess-7f3a2b" in prov for prov in summary["provenance"])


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
    manifest = json.loads((pkg / "manifest.json").read_text())
    manifest.update(changes)
    (pkg / "manifest.json").write_text(json.dumps(manifest))


def _failure_cases(tmp_path: Path, package: Path) -> dict[str, tuple[Path, str]]:
    corrupt = tmp_path / "corrupt"
    shutil.copytree(package, corrupt)
    stream = corrupt / "session.jsonl"
    stream.write_text(stream.read_text().replace("handoff", "hand0ff", 1))

    drift = tmp_path / "drift"
    shutil.copytree(package, drift)
    _break_manifest(drift, schema_version=99)

    unsupported = tmp_path / "unsupported"
    shutil.copytree(package, unsupported)
    _break_manifest(unsupported, format="hotmem-handoff-v9")

    partial = tmp_path / "partial"
    shutil.copytree(package, partial)
    (partial / "memories.jsonl").unlink()

    return {
        "unavailable export": (tmp_path / "never-exported", "missing_manifest"),
        "corrupt package": (corrupt, "digest_mismatch"),
        "version drift": (drift, "unsupported_schema"),
        "unsupported fields": (unsupported, "unsupported_format"),
        "partial capture": (partial, "missing_file"),
    }


def test_each_failure_is_explicit_and_fail_closed_on_every_surface(
    tmp_path: Path, package, monkeypatch
):
    cases = _failure_cases(tmp_path, package)
    for name, (pkg, reason) in cases.items():
        for surface in ("http", "cli", "mcp"):
            db_path = tmp_path / f"fail-{surface}-{reason}.sqlite"
            app = create_app(db_path=db_path, base_dir=tmp_path)
            with TestClient(app) as client:
                if surface == "http":
                    result = _via_http(client, pkg)
                    assert result["error"]["error"] == "handoff_invalid", name
                    assert result["error"]["reason"] == reason, (name, result)
                elif surface == "cli":
                    result = _via_cli(app, pkg, monkeypatch)
                    # The CLI refuses a missing package path before any call.
                    expected = "does not exist" if reason == "missing_manifest" else reason
                    assert expected in result["error"], (name, result)
                else:
                    result = _via_mcp_relay(app, pkg)
                    assert reason in result["error"], (name, result)
            assert _row_count(db_path) == 0, f"{name} via {surface} wrote rows"


def test_partial_source_capture_is_explicit(tmp_path: Path):
    """Unsupported source fields are listed in coverage, never dropped silently;
    an unreadable capture line is rejected with its location."""
    package = _prepare(tmp_path / "p")
    coverage = json.loads((package / "manifest.json").read_text())["coverage"]
    assert coverage["omitted_count"] == len(coverage["omitted"]) > 0
    assert "unsupported source field" in {o["reason"] for o in coverage["omitted"]}

    source = tmp_path / "source"
    shutil.copytree(FIXTURE, source)
    stream = source / "session.jsonl"
    stream.write_text(stream.read_text() + "{not json}\n")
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


def test_revoked_permission_blocks_every_surface(tmp_path: Path, package, monkeypatch):
    from hotmem.policy import CallerCredential, PolicyConfig

    policy = PolicyConfig(
        store_id="store-113",
        require_auth=True,
        credentials=[
            CallerCredential.from_token(
                token="tok-agent",
                caller_id="agent",
                store_id="store-113",
                namespaces=("ops/handoff",),
                operations=("read", "write", "hydrate"),
            ),
            CallerCredential.from_token(
                token="tok-ops",
                caller_id="ops",
                store_id="store-113",
                namespaces=("*",),
                operations=("read",),
                is_management=True,
            ),
        ],
    )
    db_path = tmp_path / "revoked.sqlite"
    app = create_app(db_path=db_path, policy=policy, base_dir=tmp_path)
    agent = {
        "Authorization": "Bearer tok-agent",
        "X-HotMem-Store-Id": "store-113",
        "X-HotMem-Namespace": "ops/handoff",
    }
    with TestClient(app) as client:
        revoke = client.post(
            "/v1/policy/revoke",
            headers={"Authorization": "Bearer tok-ops", "X-HotMem-Store-Id": "store-113"},
            json={"caller_id": "agent"},
        )
        assert revoke.status_code == 200, revoke.text
        http = client.post("/v1/handoff/hydrate", headers=agent, json={"package": str(package)})
        assert http.status_code == 403, http.text
        assert http.json()["error"] == "revoked_credential"

        async def relay():
            from mcp.types import CallToolRequest, CallToolRequestParams

            from hotmem.mcp_server import create_relay_server

            async_client = AsyncHotMemClient(token="tok-agent", expected_store_id="store-113")
            async_client._client = httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="http://testserver",
                headers=async_client._client.headers,
            )
            server, _ = create_relay_server(client=async_client)
            req = CallToolRequest(
                method="tools/call",
                params=CallToolRequestParams(
                    name="handoff_hydrate", arguments={"package": str(package)}
                ),
            )
            try:
                return (await server.request_handlers[CallToolRequest](req)).root
            finally:
                await async_client.close()

        mcp_result = asyncio.run(relay())
        assert mcp_result.isError
        assert "403" in mcp_result.content[0].text or "revoked" in mcp_result.content[0].text
    assert _row_count(db_path) == 0
