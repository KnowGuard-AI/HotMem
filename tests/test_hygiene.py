"""Tests for #51 — Local hygiene and store growth warnings."""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from hotmem.db import MemoryDB
from hotmem.embed import embed_text, pack_embedding
from hotmem.hygiene import check_hygiene


@pytest.fixture
def app_client_with_data(tmp_path: Path, fixture_file: Path):
    """A TestClient with one inline + one file-backed memory."""
    from hotmem.server import create_app

    mount = tmp_path / "mount"
    mount.mkdir()
    target = mount / fixture_file.name
    target.write_bytes(fixture_file.read_bytes())

    app = create_app(db_path=mount / "hotmem.sqlite", base_dir=mount)
    with TestClient(app) as c:
        c.mount_dir = mount  # type: ignore[attr-defined]
        c.fixture_path = target  # type: ignore[attr-defined]
        c.post("/v1/add", json={"identifier": "vendor_x", "fact": "inline fact about acme"})
        import hashlib

        chk = hashlib.sha256(fixture_file.read_bytes()[0:20]).hexdigest()
        resp = c.post(
            "/v1/add",
            json={
                "identifier": "dataset",
                "file_uri": fixture_file.name,
                "byte_offset": 0,
                "byte_length": 20,
                "source_format": "bin",
                "source_checksum": chk,
                "summary": "acme data slice",
            },
        )
        c._file_backed_id = resp.json()["memory_id"]  # type: ignore[attr-defined]
        yield c


# ── Hygiene checks ────────────────────────────────────────────────────────────


def test_no_warnings_for_small_store(app_client_with_data: TestClient):
    resp = app_client_with_data.get("/v1/hygiene")
    assert resp.status_code == 200
    body = resp.json()
    assert body["warning_count"] == 0
    assert body["stats"]["total_memories"] >= 2


def test_detects_missing_backing_file(app_client_with_data: TestClient):
    Path(app_client_with_data.fixture_path).unlink()  # type: ignore[attr-defined]
    resp = app_client_with_data.get("/v1/hygiene")
    body = resp.json()
    errors = [w for w in body["warnings"] if w["severity"] == "error"]
    assert len(errors) >= 1
    assert any("not found" in w["message"].lower() for w in errors)


def test_detects_large_inline(tmp_path: Path):
    """Large inline payloads (> 128 KB) produce warnings."""
    db = MemoryDB(tmp_path / "big.sqlite")
    big_text = "x" * (130 * 1024)
    blob = pack_embedding(embed_text(big_text))
    db.insert(id="big1", identifier="big", fact_text=big_text, embedding=blob)
    report = check_hygiene(db)
    db.close()
    large = [w for w in report.warnings if w.category == "large_inline"]
    assert len(large) >= 1
    assert large[0].severity == "warn"


def test_detects_stale_bundle_index(tmp_path: Path):
    """Stale bundle index entries (path no longer exists) produce warnings."""
    db = MemoryDB(tmp_path / "stale.sqlite")

    # Manually insert a bundle index entry pointing at a nonexistent path
    from hotmem.bundle_index import BundleIndexEntry

    entry = BundleIndexEntry(
        path="/nonexistent/bundle",
        primary_file="memory.md",
        identifier="ghost",
    )
    db.upsert_bundle_index(entry)
    report = check_hygiene(db)
    db.close()
    stale = [w for w in report.warnings if w.category == "stale_bundle"]
    assert len(stale) >= 1


def test_hygiene_respects_bundle_authority_and_does_not_bind_sessions(tmp_path):
    from hotmem.bundle_index import BundleIndexEntry
    from hotmem.server import create_app

    path = tmp_path / "store.sqlite"
    db = MemoryDB(path)
    db.upsert_bundle_index(BundleIndexEntry(str(tmp_path / "hidden"), "private.md", "ghost"))
    db.close()
    with TestClient(create_app(db_path=path, policy=_hygiene_policy())) as client:
        for token, can_manage in (("tok-ro", False), ("tok-mgmt", True)):
            headers = {
                "Authorization": f"Bearer {token}",
                "X-HotMem-Store-Id": "store-hyg",
                "X-HotMem-Session-Id": "hygiene-only",
            }
            report = client.get("/v1/hygiene", headers=headers).raise_for_status().json()
            assert any(w["category"] == "stale_bundle" for w in report["warnings"]) == can_manage
            if not can_manage:
                assert "private.md" not in str(report)
    assert not path.with_name(path.name + ".session-modes.sqlite3").exists()


def test_no_warning_for_normal_small_store(tmp_db: MemoryDB):
    """A normal small store with no issues produces no warnings."""
    blob = pack_embedding(embed_text("small inline fact"))
    tmp_db.insert(id="s1", identifier="x", fact_text="small inline fact", embedding=blob)
    report = check_hygiene(tmp_db)
    assert len(report.warnings) == 0
    assert report.stats["total_memories"] == 1
    assert report.stats["inline_count"] == 1
    assert report.stats["file_backed_count"] == 0


def test_hygiene_report_to_dict(tmp_db: MemoryDB):
    """HygieneReport.to_dict() produces a serializable dict."""
    report = check_hygiene(tmp_db)
    d = report.to_dict()
    assert "warnings" in d
    assert "stats" in d
    assert "warning_count" in d
    assert "error_count" in d
    assert "warn_count" in d
    assert "info_count" in d


def _hygiene_policy():
    from hotmem.policy import CallerCredential, PolicyConfig

    def cred(token: str, caller: str, ops: tuple[str, ...], **kw):
        return CallerCredential.from_token(
            token=token, caller_id=caller, store_id="store-hyg", operations=ops, **kw
        )

    return PolicyConfig(
        store_id="store-hyg",
        require_auth=True,
        credentials=[
            cred("tok-rw", "rw", ("read", "write"), namespaces=("ops/a", "ops/b")),
            cred("tok-ro", "ro", ("read",), namespaces=("ops/a",)),
            cred("tok-scoped", "scoped", ("read", "write"), namespaces=("ops/b",)),
            cred("tok-mgmt", "mgmt", ("read",), namespaces=("*",), is_management=True),
        ],
    )


@pytest.mark.parametrize("token", [None, "tok-rw", "tok-ro", "tok-scoped", "tok-mgmt"])
def test_hygiene_get_never_changes_durable_state(tmp_path: Path, token: str | None, durable_state):
    """#168: repeated hygiene GETs leave rows, events and metadata byte-identical,
    including across a restart, for every caller class and with no policy."""
    from hotmem.events import EventType, append_event
    from hotmem.server import create_app

    mount = tmp_path / "mount"
    mount.mkdir()
    db_path = mount / "hotmem.sqlite"
    backing = mount / "backing.bin"
    backing.write_bytes(b"0123456789abcdefghij")
    policy = _hygiene_policy() if token else None
    headers = (
        {"Authorization": f"Bearer {token}", "X-HotMem-Store-Id": "store-hyg"} if token else {}
    )
    writer = (
        {
            "Authorization": "Bearer tok-rw",
            "X-HotMem-Store-Id": "store-hyg",
            "X-HotMem-Namespace": "ops/a",
            "X-HotMem-Session-Id": "sess-hyg",
        }
        if token
        else {}
    )

    def app():
        return create_app(db_path=db_path, base_dir=mount, policy=policy)

    with TestClient(app()) as c:
        assert c.post(
            "/v1/add", headers=writer, json={"identifier": "a", "fact": "alpha"}
        ).is_success
        assert c.post(
            "/v1/add",
            headers=writer,
            json={
                "identifier": "f",
                "file_uri": backing.name,
                "byte_offset": 0,
                "byte_length": 20,
                "summary": "backing slice",
            },
        ).is_success
        # More than the old 10,000-event trim threshold, in one transaction.
        rt_db = c.app.state.runtime.db
        for i in range(10_050):
            append_event(
                rt_db, event_type=EventType.MEMORY_CREATED, payload={"i": i}, _commit=False
            )
        rt_db._conn.commit()
    backing.unlink()  # produces an error-severity warning (missing backing file)

    before = durable_state(db_path)
    assert len(before["events"]) > 10_000
    with TestClient(app()) as c:
        first = c.get("/v1/hygiene", headers=headers)
        assert first.status_code == 200, first.text
        bodies = [first.json()] + [c.get("/v1/hygiene", headers=headers).json() for _ in range(2)]
    assert all(body == bodies[0] for body in bodies), "repeated hygiene reads must be stable"
    assert {"warnings", "stats", "warning_count", "error_count"} <= set(bodies[0])
    assert durable_state(db_path) == before

    # Restart and read back: the durable store still matches the pre-GET capture.
    with TestClient(app()) as c:
        assert c.get("/v1/hygiene", headers=headers).json() == bodies[0]
    assert durable_state(db_path) == before


def test_warnings_do_not_alter_existing_api(app_client_with_data: TestClient):
    """Hygiene warnings don't change existing API behavior."""
    # Run hygiene
    app_client_with_data.get("/v1/hygiene")

    # Existing endpoints still work
    assert (
        app_client_with_data.post("/v1/search", json={"query": "acme", "top_k": 5}).status_code
        == 200
    )
    assert app_client_with_data.post("/v1/hydrate", json={}).status_code == 200
