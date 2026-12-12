"""Durable caller and share revocations across reload and restart (#163).

MVT-32 caller coverage plus Package D: share approvals, explicit unrevoke,
fault-injected persistence, store format compatibility and policy audit.
"""

from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path
from unittest import mock

import httpx
import pytest
from click.testing import CliRunner
from fastapi.testclient import TestClient

from hotmem import revocations
from hotmem.cli import main
from hotmem.policy import CallerCredential, PolicyConfig, ShareApproval, hash_token
from hotmem.revocations import (
    REVOCATIONS_FILENAME,
    STORE_SUFFIX,
    RevocationState,
    RevocationStore,
)
from hotmem.server import create_app

_TOKEN_A = "synthetic-caller-a-token-0123456789"
_TOKEN_B = "synthetic-caller-b-token-9876543210"
_TOKEN_OPS = "synthetic-ops-mgmt-token-abcdef0123"
_A = {"Authorization": f"Bearer {_TOKEN_A}"}
_B = {"Authorization": f"Bearer {_TOKEN_B}"}
_OPS = {"Authorization": f"Bearer {_TOKEN_OPS}"}
_SEARCH = {"query": "anything", "top_k": 1}
_SECRETS = (_TOKEN_A, _TOKEN_B, _TOKEN_OPS, *(hash_token(t) for t in (_TOKEN_A, _TOKEN_B)))


def _write_policy(path: Path) -> Path:
    PolicyConfig(
        store_id="s-163",
        require_auth=True,
        credentials=[
            CallerCredential.from_token(token=_TOKEN_A, caller_id="caller-a"),
            CallerCredential.from_token(token=_TOKEN_B, caller_id="caller-b"),
            CallerCredential.from_token(
                token=_TOKEN_OPS,
                caller_id="ops",
                operations=("read", "manage"),
                is_management=True,
            ),
        ],
    ).save(path)
    return path


def _app(mount: Path, **kwargs):
    policy_path = _write_policy(mount / "policy.json")
    return create_app(
        db_path=mount / "hotmem.sqlite",
        policy=PolicyConfig.load(policy_path),
        policy_path=str(policy_path),
        **kwargs,
    )


def _store_path(mount: Path, db_name: str = "hotmem.sqlite") -> Path:
    return mount / f"{db_name}{STORE_SUFFIX}"


def _assert_no_secrets(text: str) -> None:
    for secret in _SECRETS:
        assert secret not in text


def test_store_missing_means_no_revocations_and_creates_nothing(tmp_path: Path):
    store = RevocationStore.for_db(tmp_path / "hotmem.sqlite")
    assert store.load() == RevocationState()
    assert list(tmp_path.iterdir()) == []


def test_revoke_persists_ids_only_across_reload(tmp_path: Path):
    app = _app(tmp_path)
    with TestClient(app) as client:
        assert client.post("/v1/search", headers=_A, json=_SEARCH).status_code == 200
        res = client.post("/v1/policy/revoke", headers=_OPS, json={"caller_id": "caller-a"})
        assert res.status_code == 200, res.text
        assert res.json()["revoked"] == 1

        # Immediately denied; unrelated caller keeps access.
        denied = client.post("/v1/search", headers=_A, json=_SEARCH)
        assert denied.status_code == 403
        assert denied.json()["error"] == "revoked_credential"
        assert client.post("/v1/search", headers=_B, json=_SEARCH).status_code == 200

        # The source policy still lists caller-a as active; reload must not restore it.
        assert client.post("/v1/policy/reload", headers=_OPS).status_code == 200
        assert client.post("/v1/search", headers=_A, json=_SEARCH).status_code == 403
        assert client.post("/v1/search", headers=_B, json=_SEARCH).status_code == 200

        # Repeated revocation is safe and leaves one entry.
        again = client.post("/v1/policy/revoke", headers=_OPS, json={"caller_id": "caller-a"})
        assert again.status_code == 200
        assert again.json()["revoked"] == 0

    raw = _store_path(tmp_path).read_text(encoding="utf-8")
    assert json.loads(raw) == {
        "version": 2,
        "revoked_caller_ids": ["caller-a"],
        "revoked_approval_ids": [],
    }
    _assert_no_secrets(raw)
    assert not [p for p in tmp_path.iterdir() if p.name.endswith(".tmp")]


def test_new_runtime_on_same_mount_applies_store(tmp_path: Path):
    with TestClient(_app(tmp_path)) as client:
        client.post("/v1/policy/revoke", headers=_OPS, json={"caller_id": "caller-a"})
    with TestClient(_app(tmp_path)) as client:
        assert client.post("/v1/search", headers=_A, json=_SEARCH).status_code == 403
        assert client.post("/v1/search", headers=_B, json=_SEARCH).status_code == 200


def test_reissued_token_stays_revoked_until_authorized_unrevoke(tmp_path: Path):
    rotated = "synthetic-caller-a-rotated-token-24680"
    new_a = {"Authorization": f"Bearer {rotated}"}
    with TestClient(_app(tmp_path)) as client:
        client.post("/v1/policy/revoke", headers=_OPS, json={"caller_id": "caller-a"})
        policy = PolicyConfig.load(tmp_path / "policy.json")
        policy.credentials[0] = CallerCredential.from_token(token=rotated, caller_id="caller-a")
        policy.save(tmp_path / "policy.json")
        assert client.post("/v1/policy/reload", headers=_OPS).status_code == 200

        denied = client.post("/v1/search", headers=new_a, json=_SEARCH)
        assert denied.status_code == 403
        assert denied.json()["error"] == "revoked_credential"
        body = {"caller_id": "caller-a"}
        assert client.post("/v1/policy/unrevoke", headers=_B, json=body).status_code == 403
        assert client.post("/v1/search", headers=new_a, json=_SEARCH).status_code == 403

        res = client.post("/v1/policy/unrevoke", headers=_OPS, json=body)
        assert res.status_code == 200, res.text
        assert client.post("/v1/search", headers=new_a, json=_SEARCH).status_code == 200
        assert client.post("/v1/search", headers=_A, json=_SEARCH).status_code == 401
        assert client.post("/v1/search", headers=_B, json=_SEARCH).status_code == 200
    raw = _store_path(tmp_path).read_text(encoding="utf-8")
    _assert_no_secrets(raw)
    assert rotated not in raw and hash_token(rotated) not in raw


_TOKEN_OPS2 = "synthetic-ops2-mgmt-token-fedcba9876"


def test_revoking_last_management_caller_is_rejected_and_changes_nothing(tmp_path: Path):
    app = _app(tmp_path)
    with TestClient(app) as client:
        runtime = app.state.runtime
        before = runtime.policy.to_dict()
        for body in ({"caller_id": "ops"}, {"caller_id": "ops", "approval_id": "any"}):
            res = client.post("/v1/policy/revoke", headers=_OPS, json=body)
            assert res.status_code == 409, res.text
            assert res.json()["error"] == "last_management_caller"
        assert runtime.policy.to_dict() == before
        assert runtime._pinned == RevocationState()
        assert not _store_path(tmp_path).exists()
        assert client.post("/v1/policy/reload", headers=_OPS).status_code == 200

        # With a second manager loaded, the first can be revoked.
        policy = PolicyConfig.load(tmp_path / "policy.json")
        policy.credentials.append(
            CallerCredential.from_token(
                token=_TOKEN_OPS2, caller_id="ops2", operations=("manage",), is_management=True
            )
        )
        policy.save(tmp_path / "policy.json")
        assert client.post("/v1/policy/reload", headers=_OPS).status_code == 200
        res = client.post("/v1/policy/revoke", headers=_OPS, json={"caller_id": "ops"})
        assert res.status_code == 200, res.text
        assert client.post("/v1/policy/reload", headers=_OPS).json()["error"] == (
            "revoked_credential"
        )
        # ops2 is now the last manager.
        ops2 = {"Authorization": f"Bearer {_TOKEN_OPS2}"}
        res = client.post("/v1/policy/revoke", headers=ops2, json={"caller_id": "ops2"})
        assert res.status_code == 409
    assert RevocationStore.for_db(tmp_path / "hotmem.sqlite").load().callers == {"ops"}


@pytest.mark.parametrize("fail_at", ["write", "fsync", "replace"])
def test_persist_failure_keeps_memory_denial_and_reports_not_durable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fail_at: str
):
    app = _app(tmp_path)
    # A prior durable revocation must survive a failed later write intact.
    RevocationStore.for_db(tmp_path / "hotmem.sqlite").add_caller("old-caller")
    before = _store_path(tmp_path).read_bytes()

    with TestClient(app) as client:

        def boom(*_a, **_k):
            raise OSError("injected failure")

        if fail_at == "write":
            real_fdopen = os.fdopen

            def fdopen(fd, *a, **k):
                fh = real_fdopen(fd, *a, **k)
                fh.write = boom
                return fh

            monkeypatch.setattr(revocations.os, "fdopen", fdopen)
        elif fail_at == "fsync":
            monkeypatch.setattr(revocations.os, "fsync", boom)
        else:
            monkeypatch.setattr(revocations, "_replace_file", boom)

        res = client.post("/v1/policy/revoke", headers=_OPS, json={"caller_id": "caller-a"})
        assert res.status_code == 500
        body = res.json()
        assert body["error"] == "revocation_not_durable"
        assert body["durable"] is False and body["revoked_in_memory"] is True
        assert "could not be confirmed" in body["message"]
        assert "in-memory denial remains" in body["message"]
        assert "revoked" not in body
        _assert_no_secrets(res.text)

        assert client.post("/v1/search", headers=_A, json=_SEARCH).status_code == 403
        assert client.post("/v1/policy/reload", headers=_OPS).status_code == 200
        assert client.post("/v1/search", headers=_A, json=_SEARCH).status_code == 403
        assert client.post("/v1/search", headers=_B, json=_SEARCH).status_code == 200
        monkeypatch.undo()

    assert _store_path(tmp_path).read_bytes() == before
    assert not [p for p in tmp_path.iterdir() if p.name.endswith(".tmp")]


def test_retry_after_post_replace_dir_fsync_failure_reestablishes_durability(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    real_fsync_dir = revocations.fsync_dir
    synced: list[Path] = []

    def fail_dir_fsync(path: Path) -> None:
        raise OSError("injected directory fsync failure")

    def spy_dir_fsync(path: Path) -> None:
        real_fsync_dir(path)
        synced.append(path)

    with TestClient(_app(tmp_path)) as client:
        monkeypatch.setattr(revocations, "fsync_dir", fail_dir_fsync)
        res = client.post("/v1/policy/revoke", headers=_OPS, json={"caller_id": "caller-a"})
        assert res.status_code == 500
        body = res.json()
        assert body["error"] == "revocation_not_durable"
        assert body["durable"] is False and body["revoked_in_memory"] is True
        assert "could not be confirmed" in body["message"]
        assert "in-memory denial remains" in body["message"]
        # os.replace already ran, so the ID is present but not confirmed durable.
        assert "caller-a" in RevocationStore.for_db(tmp_path / "hotmem.sqlite").load().callers
        assert client.post("/v1/search", headers=_A, json=_SEARCH).status_code == 403
        assert client.post("/v1/search", headers=_B, json=_SEARCH).status_code == 200

        # The retry must run the directory sync before reporting success.
        monkeypatch.setattr(revocations, "fsync_dir", spy_dir_fsync)
        again = client.post("/v1/policy/revoke", headers=_OPS, json={"caller_id": "caller-a"})
        assert again.status_code == 200, again.text
        assert again.json()["revoked"] == 0
        assert synced == [tmp_path.resolve()]
        assert client.post("/v1/search", headers=_A, json=_SEARCH).status_code == 403
        assert client.post("/v1/search", headers=_B, json=_SEARCH).status_code == 200

    assert json.loads(_store_path(tmp_path).read_text(encoding="utf-8")) == {
        "version": 2,
        "revoked_caller_ids": ["caller-a"],
        "revoked_approval_ids": [],
    }


@pytest.mark.skipif(os.name == "nt", reason="POSIX fsync path")
def test_posix_retry_fsyncs_store_opened_for_write(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    store = RevocationStore.for_db(tmp_path / "hotmem.sqlite")
    store.add_caller("caller-a")
    before = store.path.read_bytes()
    real_open = os.open
    opened: list[int] = []

    def spy_open(path, flags, *a, **k):
        if Path(path) == store.path:
            opened.append(flags)
        return real_open(path, flags, *a, **k)

    monkeypatch.setattr(revocations.os, "open", spy_open)
    assert store.add_caller("caller-a") is False
    assert opened == [os.O_RDWR]
    assert store.path.read_bytes() == before


_REAL_REPLACE = os.replace


class _FakeMoveFileExW:
    def __init__(self, result: int, *, move: bool = True) -> None:
        self.result = result
        self.move = move
        self.calls: list[tuple[str, str, int]] = []
        self.argtypes = None
        self.restype = None

    def __call__(self, src: str, dst: str, flags: int) -> int:
        self.calls.append((src, dst, flags))
        if self.move:
            _REAL_REPLACE(src, dst)  # stand in for the real Win32 move
        return self.result


def _stub_windows(monkeypatch: pytest.MonkeyPatch, move_file: _FakeMoveFileExW) -> list:
    import ctypes

    loads: list = []

    def win_dll(name, **kwargs):
        loads.append((name, kwargs))
        return mock.Mock(MoveFileExW=move_file)

    def no_os_replace(*_a, **_k):
        raise AssertionError("Windows publish must not fall back to os.replace")

    monkeypatch.setattr(revocations, "_WINDOWS", True)
    monkeypatch.setattr(ctypes, "WinDLL", win_dll, raising=False)
    monkeypatch.setattr(revocations.os, "replace", no_os_replace)
    return loads


def test_windows_publish_uses_write_through_move(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from ctypes import wintypes

    store = RevocationStore.for_db(tmp_path / "hotmem.sqlite")
    move_file = _FakeMoveFileExW(result=1)
    loads = _stub_windows(monkeypatch, move_file)

    assert store.add_caller("caller-a") is True
    # A retry on Windows re-publishes through the same write-through move.
    assert store.add_caller("caller-a") is False

    # First write: the legacy migration marker, then the per-database store.
    assert loads == [("kernel32", {"use_last_error": True})] * 3
    assert move_file.argtypes == (wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD)
    assert move_file.restype is wintypes.BOOL
    assert [dst for _src, dst, _flags in move_file.calls] == [
        str(store.legacy_path),
        str(store.path),
        str(store.path),
    ]
    for src, dst, flags in move_file.calls:
        assert flags == 0x1 | 0x8  # MOVEFILE_REPLACE_EXISTING | MOVEFILE_WRITE_THROUGH
        assert Path(src).parent == store.path.parent
        assert Path(src).name.startswith(f".{Path(dst).name}.")
    assert store.load().callers == {"caller-a"}
    assert not [p for p in tmp_path.iterdir() if p.name.endswith(".tmp")]


def test_windows_move_failure_raises_win32_error_without_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    import ctypes

    store = RevocationStore.for_db(tmp_path / "hotmem.sqlite")
    store.add_caller("old-caller")
    before = store.path.read_bytes()

    move_file = _FakeMoveFileExW(result=0, move=False)
    _stub_windows(monkeypatch, move_file)
    win_error = OSError("synthetic Win32 error")
    errors: list[int] = []

    def fake_win_error(code):
        errors.append(code)
        return win_error

    monkeypatch.setattr(ctypes, "get_last_error", lambda: 5, raising=False)
    monkeypatch.setattr(ctypes, "WinError", fake_win_error, raising=False)

    with pytest.raises(OSError) as excinfo:
        store.add_caller("caller-a")
    assert excinfo.value is win_error
    assert errors == [5]  # ERROR_ACCESS_DENIED from GetLastError
    assert len(move_file.calls) == 1
    assert store.path.read_bytes() == before
    assert not [p for p in tmp_path.iterdir() if p.name.endswith(".tmp")]


class _TrackingLock:
    """Wrap a lock and signal when named threads try to take and take it."""

    def __init__(self, inner, *names: str) -> None:
        self._inner = inner
        self.attempted = {n: threading.Event() for n in names}
        self.acquired = {n: threading.Event() for n in names}
        self.order: list[str] = []
        self.holder: str | None = None

    def __enter__(self):
        name = threading.current_thread().name
        if name in self.attempted:
            self.attempted[name].set()
        self._inner.acquire()
        self.holder = name
        self.order.append(name)
        if name in self.acquired:
            self.acquired[name].set()
        return self

    def __exit__(self, *exc) -> None:
        self.holder = None
        self._inner.release()


def test_revoke_during_reload_cannot_be_undone_by_stale_swap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    from hotmem import runtime as runtime_mod

    app = _app(tmp_path)
    store = RevocationStore.for_db(tmp_path / "hotmem.sqlite")
    with TestClient(app) as client:
        rt = app.state.runtime
        ops = rt.resolve_caller(token=_TOKEN_OPS)
        lock = _TrackingLock(rt._policy_lock, "reload", "revoke")
        snapshot_taken = threading.Event()
        release_reload = threading.Event()
        held_during_snapshot: list[str | None] = []
        errors: list[BaseException] = []
        real_apply = runtime_mod.apply_persisted_revocations

        def apply_then_pause(*args, **kwargs):
            # Reload has snapshotted revocations; hold it here until released.
            result = real_apply(*args, **kwargs)
            held_during_snapshot.append(lock.holder)
            snapshot_taken.set()
            assert release_reload.wait(timeout=5)
            return result

        def run(fn, *args, **kwargs):
            try:
                fn(*args, **kwargs)
            except BaseException as err:  # surfaced below
                errors.append(err)

        with monkeypatch.context() as m:
            m.setattr(rt, "_policy_lock", lock)
            m.setattr(runtime_mod, "apply_persisted_revocations", apply_then_pause)
            reloader = threading.Thread(target=run, args=(rt.reload_policy, ops), name="reload")
            revoker = threading.Thread(
                target=run,
                args=(rt.revoke_policy, ops),
                kwargs={"caller_id": "caller-a"},
                name="revoke",
            )
            try:
                reloader.start()
                assert snapshot_taken.wait(timeout=5)
                assert lock.acquired["reload"].is_set()
                assert held_during_snapshot == ["reload"]
                revoker.start()
                assert lock.attempted["revoke"].wait(timeout=5)
                # Reload holds the lock, so revoke cannot have acquired it,
                # revoked in memory, or persisted anything yet.
                assert not lock.acquired["revoke"].is_set()
                assert revoker.is_alive()
                assert "caller-a" not in store.load().callers
            finally:
                release_reload.set()
                reloader.join(timeout=5)
                revoker.join(timeout=5)
            assert not reloader.is_alive() and not revoker.is_alive()
            assert errors == []
            # Revoke ran only after reload had swapped and released the lock.
            assert lock.order == ["reload", "revoke"]

        assert client.post("/v1/search", headers=_A, json=_SEARCH).status_code == 403
        assert client.post("/v1/search", headers=_B, json=_SEARCH).status_code == 200
        assert client.post("/v1/policy/reload", headers=_OPS).status_code == 200
        assert client.post("/v1/search", headers=_A, json=_SEARCH).status_code == 403
        assert client.post("/v1/search", headers=_B, json=_SEARCH).status_code == 200

    assert "caller-a" in store.load().callers


def test_corrupt_store_rejects_reload_and_keeps_current_policy(tmp_path: Path):
    app = _app(tmp_path)
    with TestClient(app) as client:
        client.post("/v1/policy/revoke", headers=_OPS, json={"caller_id": "caller-a"})
        revision = app.state.runtime.policy.revision
        _store_path(tmp_path).write_text("{not json", encoding="utf-8")
        res = client.post("/v1/policy/reload", headers=_OPS)
        assert res.status_code == 500
        assert res.json()["error"] == "revocation_store_unreadable"
        assert "previous policy kept" in res.json()["message"]
        assert app.state.runtime.policy.revision == revision
        assert client.post("/v1/search", headers=_A, json=_SEARCH).status_code == 403
        assert client.post("/v1/search", headers=_B, json=_SEARCH).status_code == 200


def _serve(tmp_path: Path, *extra: str):
    args = ["serve", "--mount", str(tmp_path), "--embedder", "hash", *extra]
    with mock.patch("uvicorn.run") as run:
        result = CliRunner().invoke(main, args)
    return result, run


@pytest.mark.parametrize(
    "content",
    ["{not json", json.dumps({"version": 1, "revoked_caller_ids": "caller-a"}), None],
    ids=["invalid-json", "bad-structure", "unreadable"],
)
def test_corrupt_or_unreadable_store_fails_startup_before_bootstrap(
    tmp_path: Path, content: str | None
):
    _write_policy(tmp_path / "policy.json")
    store = _store_path(tmp_path)
    if content is None:
        store.mkdir()  # a directory in place of the file is unreadable on every OS
    else:
        store.write_text(content, encoding="utf-8")
    result, run = _serve(tmp_path)
    assert result.exit_code != 0
    assert "revocation store" in result.output and "refusing to start" in result.output
    run.assert_not_called()
    assert not (tmp_path / "hotmem.sqlite").exists()


def test_remote_startup_does_not_count_stored_revoked_caller(tmp_path: Path):
    policy = tmp_path / "policy.json"
    PolicyConfig(
        store_id="s-163",
        require_auth=True,
        credentials=[CallerCredential.from_token(token=_TOKEN_A, caller_id="caller-a")],
    ).save(policy)
    RevocationStore.for_db(tmp_path / "hotmem.sqlite").add_caller("caller-a")
    result, run = _serve(tmp_path, "--remote")
    assert result.exit_code != 0
    assert "no active" in result.output
    _assert_no_secrets(result.output)
    run.assert_not_called()
    assert not (tmp_path / "hotmem.sqlite").exists()


# ── Real daemon process stop/start on the same mount ────────────────────


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _start(mount: Path, port: int, log: Path) -> subprocess.Popen:
    exe = shutil.which("hotmem", path=str(Path(sys.executable).parent))
    assert exe, "installed hotmem entry point must exist"
    with log.open("ab") as fh:
        proc = subprocess.Popen(
            [exe, "serve", "--mount", str(mount), "--port", str(port), "--embedder", "hash"],
            stdout=fh,
            stderr=fh,
        )
    deadline = time.monotonic() + 20.0
    while True:
        if proc.poll() is not None or time.monotonic() > deadline:
            _stop(proc)
            raise AssertionError(f"daemon failed to start: {log.read_text(errors='replace')}")
        try:
            if (
                httpx.get(f"http://127.0.0.1:{port}/v1/health", headers=_OPS, timeout=1).status_code
                == 200
            ):
                return proc
        except httpx.HTTPError:
            pass
        time.sleep(0.05)


def _stop(proc: subprocess.Popen) -> None:
    if proc.poll() is None:
        proc.terminate()
    try:
        proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait(timeout=5)


def test_revocation_survives_real_daemon_restart(tmp_path: Path):
    mount = tmp_path / "mount"
    mount.mkdir()
    _write_policy(mount / "policy.json")
    log = tmp_path / "daemon.log"

    port = _free_port()
    url = f"http://127.0.0.1:{port}"
    proc = _start(mount, port, log)
    try:
        assert httpx.post(f"{url}/v1/search", headers=_A, json=_SEARCH).status_code == 200
        res = httpx.post(f"{url}/v1/policy/revoke", headers=_OPS, json={"caller_id": "caller-a"})
        assert res.status_code == 200, res.text
        assert httpx.post(f"{url}/v1/search", headers=_A, json=_SEARCH).status_code == 403
    finally:
        _stop(proc)
    first_pid = proc.pid

    port = _free_port()
    url = f"http://127.0.0.1:{port}"
    proc = _start(mount, port, log)
    try:
        assert proc.pid != first_pid
        denied = httpx.post(f"{url}/v1/search", headers=_A, json=_SEARCH)
        assert denied.status_code == 403
        assert denied.json()["error"] == "revoked_credential"
        assert httpx.post(f"{url}/v1/search", headers=_B, json=_SEARCH).status_code == 200
        assert httpx.post(f"{url}/v1/policy/reload", headers=_OPS).status_code == 200
        assert httpx.post(f"{url}/v1/search", headers=_A, json=_SEARCH).status_code == 403
    finally:
        _stop(proc)

    _assert_no_secrets(_store_path(mount).read_text(encoding="utf-8"))
    _assert_no_secrets(log.read_text(errors="replace"))


# ── Package D: share approvals, unrevoke, fault injection, audit ────────

_TOKEN_W = "synthetic-share-writer-token-13579bdf"
_TOKEN_R = "synthetic-share-recipient-token-02468a"
_TOKEN_READER = "synthetic-wildcard-reader-token-5555aa"
_W = {"Authorization": f"Bearer {_TOKEN_W}"}
_R = {"Authorization": f"Bearer {_TOKEN_R}"}
_READER = {"Authorization": f"Bearer {_TOKEN_READER}"}
_ALL_SECRETS = (
    *_SECRETS,
    _TOKEN_W,
    _TOKEN_R,
    _TOKEN_READER,
    *(hash_token(t) for t in (_TOKEN_OPS, _TOKEN_W, _TOKEN_R, _TOKEN_READER)),
)
_POLICY_EVENTS = {"policy.revoked", "policy.unrevoked", "policy.persistence_failed"}


def _assert_no_any_secrets(text: str) -> None:
    for secret in _ALL_SECRETS:
        assert secret not in text


def _write_share_policy(
    path: Path, *, literal_share_y: bool = False, literal_caller_b: bool = False
) -> Path:
    PolicyConfig(
        store_id="s-163",
        require_auth=True,
        credentials=[
            CallerCredential.from_token(token=_TOKEN_A, caller_id="caller-a"),
            CallerCredential.from_token(
                token=_TOKEN_B, caller_id="caller-b", revoked=literal_caller_b
            ),
            CallerCredential.from_token(
                token=_TOKEN_W,
                caller_id="writer",
                namespaces=("team-x", "team-y"),
                operations=("read", "write"),
            ),
            CallerCredential.from_token(
                token=_TOKEN_R,
                caller_id="recipient",
                namespaces=("own-r",),
                operations=("read",),
                share_approvals=(
                    ShareApproval("share-x", "team-x", audience=("recipient",)),
                    ShareApproval(
                        "share-y", "team-y", audience=("recipient",), revoked=literal_share_y
                    ),
                ),
            ),
            CallerCredential.from_token(
                token=_TOKEN_READER, caller_id="reader", namespaces=("*",), operations=("read",)
            ),
            CallerCredential.from_token(
                token=_TOKEN_OPS,
                caller_id="ops",
                operations=("read", "manage"),
                is_management=True,
            ),
        ],
    ).save(path)
    return path


def _share_app(mount: Path, **policy_kwargs):
    policy_path = mount / "policy.json"
    if not policy_path.exists() or policy_kwargs:
        _write_share_policy(policy_path, **policy_kwargs)
    return create_app(
        db_path=mount / "hotmem.sqlite",
        policy=PolicyConfig.load(policy_path),
        policy_path=str(policy_path),
    )


def _seed(client) -> dict[str, str]:
    ids = {}
    for ns in ("team-x", "team-y"):
        res = client.post(
            "/v1/add",
            headers={**_W, "X-HotMem-Namespace": ns, "X-HotMem-Session-Id": "seed"},
            json={"identifier": f"{ns}/fact", "fact": f"shared fact in {ns}"},
        )
        assert res.status_code == 200, res.text
        ids[ns] = res.json()["memory_id"]
    return ids


def _access(client, ids: dict[str, str]) -> dict[str, int]:
    """Status codes for the share recipient's reads and caller-a/b searches."""
    return {
        "x": client.get(f"/v1/memory/{ids['team-x']}", headers=_R).status_code,
        "y": client.get(f"/v1/memory/{ids['team-y']}", headers=_R).status_code,
        "a": client.post("/v1/search", headers=_A, json=_SEARCH).status_code,
        "b": client.post("/v1/search", headers=_B, json=_SEARCH).status_code,
    }


_OPEN = {"x": 200, "y": 200, "a": 200, "b": 200}


def _stored(mount: Path) -> dict:
    return json.loads(_store_path(mount).read_text(encoding="utf-8"))


def _policy_events(client, headers) -> list[dict]:
    events = client.get("/v1/events", headers=headers, params={"limit": 500}).json()["events"]
    return [e for e in events if e["event_type"] in _POLICY_EVENTS]


def test_share_revocation_reload_restore_restart_and_unrevoke(tmp_path: Path):
    _write_share_policy(tmp_path / "policy.json")
    original_policy = (tmp_path / "policy.json").read_bytes()
    with TestClient(_share_app(tmp_path)) as client:
        ids = _seed(client)
        assert _access(client, ids) == _OPEN

        res = client.post("/v1/policy/revoke", headers=_OPS, json={"approval_id": "share-x"})
        assert res.status_code == 200, res.text
        assert res.json()["revoked"] == 1 and res.json()["durable"] is True
        denied = {**_OPEN, "x": 404}
        assert _access(client, ids) == denied

        assert client.post("/v1/policy/reload", headers=_OPS).status_code == 200
        assert _access(client, ids) == denied

        # Repeated revocation: one effective state, no duplicate entries.
        for _ in range(2):
            again = client.post("/v1/policy/revoke", headers=_OPS, json={"approval_id": "share-x"})
            assert again.status_code == 200 and again.json()["revoked"] == 0
        assert _stored(tmp_path) == {
            "version": 2,
            "revoked_caller_ids": [],
            "revoked_approval_ids": ["share-x"],
        }

        # Policy-file restoration: an edited file, then the pre-revocation file.
        _write_share_policy(tmp_path / "policy.json", literal_share_y=True)
        assert client.post("/v1/policy/reload", headers=_OPS).status_code == 200
        assert _access(client, ids) == {**denied, "y": 404}
        (tmp_path / "policy.json").write_bytes(original_policy)
        assert client.post("/v1/policy/reload", headers=_OPS).status_code == 200
        assert _access(client, ids) == denied

    # Daemon re-initialisation on the same mount (real restart tested below).
    with TestClient(_share_app(tmp_path)) as client:
        assert _access(client, ids) == denied
        before = _store_path(tmp_path).read_bytes()
        body = {"approval_id": "share-x"}
        assert client.post("/v1/policy/unrevoke", json=body).status_code == 401
        for headers in (_R, _READER, _A, _W):
            rejected = client.post("/v1/policy/unrevoke", headers=headers, json=body)
            assert rejected.status_code == 403, rejected.text
        assert client.post("/v1/policy/unrevoke", headers=_OPS, json={}).status_code == 400
        assert _store_path(tmp_path).read_bytes() == before
        assert _access(client, ids) == denied

        res = client.post("/v1/policy/unrevoke", headers=_OPS, json=body)
        assert res.status_code == 200, res.text
        out = res.json()
        assert out["unrevoked"] == 1 and out["durable"] is True
        assert out["still_revoked"] == {"caller_ids": [], "approval_ids": []}
        assert out["audit_recorded"] is True and "warning" not in out
        assert _access(client, ids) == _OPEN
        again = client.post("/v1/policy/unrevoke", headers=_OPS, json=body)
        assert again.status_code == 200 and again.json()["unrevoked"] == 0
        assert client.post("/v1/policy/reload", headers=_OPS).status_code == 200
        assert _access(client, ids) == _OPEN

    with TestClient(_share_app(tmp_path)) as client:
        assert _access(client, ids) == _OPEN
    assert _stored(tmp_path)["revoked_approval_ids"] == []
    _assert_no_any_secrets(_store_path(tmp_path).read_text(encoding="utf-8"))


def test_unrevoke_keeps_literal_source_revocation(tmp_path: Path):
    with TestClient(_share_app(tmp_path, literal_share_y=True, literal_caller_b=True)) as client:
        ids = _seed(client)
        literal = {**_OPEN, "y": 404, "b": 403}
        assert _access(client, ids) == literal

        res = client.post(
            "/v1/policy/revoke",
            headers=_OPS,
            json={"caller_id": "caller-b", "approval_id": "share-y"},
        )
        assert res.status_code == 200 and res.json()["revoked"] == 0
        res = client.post(
            "/v1/policy/unrevoke",
            headers=_OPS,
            json={"caller_id": "caller-b", "approval_id": "share-y"},
        )
        assert res.status_code == 200, res.text
        out = res.json()
        assert out["unrevoked"] == 2
        assert out["still_revoked"] == {"caller_ids": ["caller-b"], "approval_ids": ["share-y"]}
        assert "reload" in out["note"]
        assert _access(client, ids) == literal
        assert _stored(tmp_path)["revoked_caller_ids"] == []
        assert _stored(tmp_path)["revoked_approval_ids"] == []

        # A tombstone is never mistaken for a literal revocation after reload.
        client.post("/v1/policy/revoke", headers=_OPS, json={"caller_id": "caller-a"})
        assert client.post("/v1/policy/reload", headers=_OPS).status_code == 200
        res = client.post("/v1/policy/unrevoke", headers=_OPS, json={"caller_id": "caller-a"})
        assert res.json()["still_revoked"]["caller_ids"] == []
        assert _access(client, ids) == literal


def test_unrevoking_cascaded_caller_restores_its_share_approvals(tmp_path: Path):
    with TestClient(_share_app(tmp_path)) as client:
        ids = _seed(client)
        client.post("/v1/policy/revoke", headers=_OPS, json={"caller_id": "recipient"})
        assert client.get(f"/v1/memory/{ids['team-x']}", headers=_R).status_code == 403
        assert client.post("/v1/policy/reload", headers=_OPS).status_code == 200
        res = client.post("/v1/policy/unrevoke", headers=_OPS, json={"caller_id": "recipient"})
        assert res.status_code == 200, res.text
        assert _access(client, ids) == _OPEN


def _inject(monkeypatch: pytest.MonkeyPatch, fail_at: str, message: str = "injected") -> None:
    def boom(*_a, **_k):
        raise OSError(message)

    if fail_at == "write":
        real_fdopen = os.fdopen

        def fdopen(fd, *a, **k):
            fh = real_fdopen(fd, *a, **k)
            fh.write = boom
            return fh

        monkeypatch.setattr(revocations.os, "fdopen", fdopen)
    elif fail_at == "fsync":
        monkeypatch.setattr(revocations.os, "fsync", boom)
    elif fail_at == "replace":
        monkeypatch.setattr(revocations, "_replace_file", boom)
    else:
        monkeypatch.setattr(revocations, "fsync_dir", boom)


@pytest.mark.parametrize("fail_at", ["write", "fsync", "replace"])
def test_combined_revoke_is_all_or_nothing_and_pinned_through_unrelated_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fail_at: str
):
    with TestClient(_share_app(tmp_path)) as client:
        ids = _seed(client)
        client.post("/v1/policy/revoke", headers=_OPS, json={"approval_id": "share-y"})
        before = _store_path(tmp_path).read_bytes()

        with monkeypatch.context() as m:
            _inject(m, fail_at, message=f"leak {_TOKEN_A}")
            res = client.post(
                "/v1/policy/revoke",
                headers=_OPS,
                json={"caller_id": "caller-a", "approval_id": "share-x"},
            )
        assert res.status_code == 500
        body = res.json()
        assert body["error"] == "revocation_not_durable"
        assert body["durable"] is False and body["revoked_in_memory"] is True
        assert body["store_state"] == "unchanged" and body["audit_recorded"] is True
        assert "revoked" not in body
        _assert_no_any_secrets(res.text)
        # Neither tombstone persisted; both denied in memory and across reload.
        assert _store_path(tmp_path).read_bytes() == before
        assert not [p for p in tmp_path.iterdir() if p.name.endswith(".tmp")]
        denied = {"x": 404, "y": 404, "a": 403, "b": 200}
        assert _access(client, ids) == denied
        assert client.post("/v1/policy/reload", headers=_OPS).status_code == 200
        assert _access(client, ids) == denied

        # An unrelated unrevoke must not erase the pinned, unpersisted denials.
        res = client.post("/v1/policy/unrevoke", headers=_OPS, json={"approval_id": "share-y"})
        assert res.status_code == 200, res.text
        assert _stored(tmp_path) == {
            "version": 2,
            "revoked_caller_ids": ["caller-a"],
            "revoked_approval_ids": ["share-x"],
        }
        assert _access(client, ids) == {**denied, "y": 200}

        events = _policy_events(client, _OPS)
        failed = [e for e in events if e["event_type"] == "policy.persistence_failed"]
        assert [e["payload"] for e in failed] == [
            {
                "action": "revoke",
                "actor_caller_id": "ops",
                "target_caller_id": "caller-a",
                "target_approval_id": "share-x",
                "result": "not_durable",
                "store_state": "unchanged",
                "policy_revision": failed[0]["payload"]["policy_revision"],
                "error_class": "OSError",
            }
        ]
        _assert_no_any_secrets(json.dumps(events))

    with TestClient(_share_app(tmp_path)) as client:
        assert _access(client, ids) == {**denied, "y": 200}


@pytest.mark.parametrize("fail_at", ["write", "fsync", "replace"])
def test_unrevoke_failure_before_replace_keeps_denial_and_store(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fail_at: str
):
    with TestClient(_share_app(tmp_path)) as client:
        ids = _seed(client)
        client.post(
            "/v1/policy/revoke",
            headers=_OPS,
            json={"caller_id": "caller-a", "approval_id": "share-x"},
        )
        before = _store_path(tmp_path).read_bytes()
        denied = {**_OPEN, "x": 404, "a": 403}
        body = {"caller_id": "caller-a", "approval_id": "share-x"}

        with monkeypatch.context() as m:
            _inject(m, fail_at)
            res = client.post("/v1/policy/unrevoke", headers=_OPS, json=body)
        assert res.status_code == 500
        out = res.json()
        assert out["error"] == "unrevoke_not_durable"
        assert out["access_restored"] is False and out["durable"] is False
        assert out["store_state"] == "unchanged"
        assert "remains revoked" in out["message"] and "unrevoked" not in out
        assert _store_path(tmp_path).read_bytes() == before
        assert not [p for p in tmp_path.iterdir() if p.name.endswith(".tmp")]
        assert _access(client, ids) == denied
        assert client.post("/v1/policy/reload", headers=_OPS).status_code == 200
        assert _access(client, ids) == denied

        retry = client.post("/v1/policy/unrevoke", headers=_OPS, json=body)
        assert retry.status_code == 200, retry.text
        assert _access(client, ids) == _OPEN


def test_sync_failure_after_replace_is_reported_uncertain_not_restored(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    with TestClient(_share_app(tmp_path)) as client:
        ids = _seed(client)
        with monkeypatch.context() as m:
            _inject(m, "fsync_dir")
            res = client.post("/v1/policy/revoke", headers=_OPS, json={"approval_id": "share-x"})
        assert res.status_code == 500
        assert res.json()["store_state"] == "indeterminate"
        assert res.json()["durable"] is False
        assert _access(client, ids) == {**_OPEN, "x": 404}
        assert client.post(
            "/v1/policy/revoke", headers=_OPS, json={"approval_id": "share-x"}
        ).json()["durable"]

        with monkeypatch.context() as m:
            _inject(m, "fsync_dir")
            res = client.post("/v1/policy/unrevoke", headers=_OPS, json={"approval_id": "share-x"})
        assert res.status_code == 500
        out = res.json()
        assert out["error"] == "unrevoke_not_durable"
        assert out["store_state"] == "indeterminate" and out["access_restored"] is False
        assert "retry unrevoke" in out["message"]
        # The replaced file is valid and already omits the tombstone, but the
        # in-memory denial holds, including across reload, until confirmed.
        assert revocations.RevocationStore(_store_path(tmp_path)).load() == RevocationState()
        assert _access(client, ids) == {**_OPEN, "x": 404}
        assert client.post("/v1/policy/reload", headers=_OPS).status_code == 200
        assert _access(client, ids) == {**_OPEN, "x": 404}

        retry = client.post("/v1/policy/unrevoke", headers=_OPS, json={"approval_id": "share-x"})
        assert retry.status_code == 200, retry.text
        assert _access(client, ids) == _OPEN


_CRASH_BEFORE_REPLACE = """
import os, sys
from hotmem import revocations
revocations._replace_file = lambda *_a: os._exit(17)
revocations.RevocationStore(sys.argv[1]).update(
    add=revocations.RevocationState.of(["caller-a"], ["share-y"])
)
"""


def test_crash_before_replace_leaves_old_store_and_ignored_temp(tmp_path: Path):
    with TestClient(_share_app(tmp_path)) as client:
        ids = _seed(client)
        client.post("/v1/policy/revoke", headers=_OPS, json={"approval_id": "share-x"})
    before = _store_path(tmp_path).read_bytes()

    proc = subprocess.run(
        [sys.executable, "-c", _CRASH_BEFORE_REPLACE, str(_store_path(tmp_path))],
        capture_output=True,
        timeout=60,
    )
    assert proc.returncode == 17, proc.stderr
    leftovers = [p for p in tmp_path.iterdir() if p.name.endswith(".tmp")]
    assert len(leftovers) == 1 and "caller-a" in leftovers[0].read_text(encoding="utf-8")
    assert _store_path(tmp_path).read_bytes() == before

    with TestClient(_share_app(tmp_path)) as client:
        assert _access(client, ids) == {**_OPEN, "x": 404}
        res = client.post("/v1/policy/revoke", headers=_OPS, json={"approval_id": "share-y"})
        assert res.status_code == 200, res.text
    assert _stored(tmp_path)["revoked_approval_ids"] == ["share-x", "share-y"]
    assert _stored(tmp_path)["revoked_caller_ids"] == []


def test_v1_store_is_read_and_rewritten_as_v2(tmp_path: Path):
    _store_path(tmp_path).write_text(
        json.dumps({"version": 1, "revoked_caller_ids": ["caller-a"]}), encoding="utf-8"
    )
    with TestClient(_share_app(tmp_path)) as client:
        ids = _seed(client)
        assert _access(client, ids) == {**_OPEN, "a": 403}
        client.post("/v1/policy/revoke", headers=_OPS, json={"approval_id": "share-x"})
    assert _stored(tmp_path) == {
        "version": 2,
        "revoked_caller_ids": ["caller-a"],
        "revoked_approval_ids": ["share-x"],
    }


def _db_app(mount: Path, db_name: str):
    policy_path = mount / "policy.json"
    if not policy_path.exists():
        _write_share_policy(policy_path)
    return create_app(
        db_path=mount / db_name,
        policy=PolicyConfig.load(policy_path),
        policy_path=str(policy_path),
    )


def _search_status(app, headers) -> int:
    with TestClient(app) as client:
        return client.post("/v1/search", headers=headers, json=_SEARCH).status_code


def test_two_databases_in_one_directory_do_not_share_tombstones(tmp_path: Path):
    for name in ("one.sqlite", "two.sqlite"):
        with TestClient(_db_app(tmp_path, name)) as client:
            res = client.post("/v1/policy/revoke", headers=_OPS, json={"caller_id": "caller-a"})
            assert res.status_code == 200, res.text
    # Revoking in one database only: caller-b stays open in the other.
    with TestClient(_db_app(tmp_path, "one.sqlite")) as client:
        client.post("/v1/policy/revoke", headers=_OPS, json={"caller_id": "caller-b"})
    assert _search_status(_db_app(tmp_path, "two.sqlite"), _B) == 200

    with TestClient(_db_app(tmp_path, "one.sqlite")) as client:
        res = client.post("/v1/policy/unrevoke", headers=_OPS, json={"caller_id": "caller-a"})
        assert res.status_code == 200, res.text
        assert res.json()["durable"] is True

    # The unrevoke restores caller-a only in "one", across restarts.
    assert _search_status(_db_app(tmp_path, "one.sqlite"), _A) == 200
    assert _search_status(_db_app(tmp_path, "two.sqlite"), _A) == 403
    assert json.loads(_store_path(tmp_path, "one.sqlite").read_text()) == {
        "version": 2,
        "revoked_caller_ids": ["caller-b"],
        "revoked_approval_ids": [],
    }
    assert json.loads(_store_path(tmp_path, "two.sqlite").read_text()) == {
        "version": 2,
        "revoked_caller_ids": ["caller-a"],
        "revoked_approval_ids": [],
    }


def test_in_memory_database_has_no_cwd_store_and_no_shared_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    cwd = tmp_path / "cwd"
    cwd.mkdir()
    # A directory-wide store in the working directory must not be read.
    (cwd / REVOCATIONS_FILENAME).write_text(
        json.dumps({"version": 1, "revoked_caller_ids": ["caller-a"]}), encoding="utf-8"
    )
    before = {p.name: p.read_bytes() for p in cwd.iterdir()}
    monkeypatch.chdir(cwd)
    policy_path = _write_share_policy(tmp_path / "policy.json")

    def memory_app():
        return create_app(db_path=":memory:", policy=PolicyConfig.load(policy_path))

    assert RevocationStore.for_db(":memory:").durable is False
    with TestClient(memory_app()) as client:
        assert client.post("/v1/search", headers=_A, json=_SEARCH).status_code == 200
        res = client.post("/v1/policy/revoke", headers=_OPS, json={"caller_id": "caller-b"})
        assert res.status_code == 200, res.text
        body = res.json()
        assert body["durable"] is False
        assert body["store_state"] == "in_memory"
        assert "not durable" in body["note"]
        assert client.post("/v1/search", headers=_B, json=_SEARCH).status_code == 403
        res = client.post("/v1/policy/unrevoke", headers=_OPS, json={"caller_id": "caller-b"})
        assert res.json()["durable"] is False
        client.post("/v1/policy/revoke", headers=_OPS, json={"caller_id": "caller-b"})
        # A second in-memory runtime does not see this process's revocation.
        assert _search_status(memory_app(), _B) == 200
    assert {p.name: p.read_bytes() for p in cwd.iterdir()} == before


@pytest.mark.parametrize(
    "legacy",
    [
        {"version": 1, "revoked_caller_ids": ["caller-a"]},
        {"version": 2, "revoked_caller_ids": ["caller-a"], "revoked_approval_ids": ["share-x"]},
    ],
    ids=["v1", "v2"],
)
def test_directory_store_migrates_per_database_and_old_binaries_fail_closed(
    tmp_path: Path, legacy: dict
):
    legacy_path = tmp_path / REVOCATIONS_FILENAME
    legacy_path.write_text(json.dumps(legacy), encoding="utf-8")
    seed = RevocationState.of(legacy["revoked_caller_ids"], legacy.get("revoked_approval_ids", ()))
    one = RevocationStore.for_db(tmp_path / "one.sqlite")
    two = RevocationStore.for_db(tmp_path / "two.sqlite")
    # Every database that shared the directory keeps the old tombstones.
    assert one.load() == seed
    assert two.load() == seed

    one.update(remove=RevocationState.of(["caller-a"]))
    assert one.load() == seed - RevocationState.of(["caller-a"])
    assert two.load() == seed
    assert RevocationStore.for_db(tmp_path / "later.sqlite").load() == seed

    # The directory file keeps its IDs but becomes a version older binaries reject.
    marker = json.loads(legacy_path.read_text(encoding="utf-8"))
    assert marker == {
        "version": 3,
        "revoked_caller_ids": sorted(seed.callers),
        "revoked_approval_ids": sorted(seed.approvals),
        "per_database_stores": True,
    }
    # A pre-migration binary read this file as its only store (v1 or v2).
    with pytest.raises(revocations.RevocationStoreError):
        RevocationStore(legacy_path).load()

    # Further writes leave the marker alone.
    before = legacy_path.read_bytes()
    two.update(add=RevocationState.of(["caller-b"]))
    assert legacy_path.read_bytes() == before
    assert two.load() == seed | RevocationState.of(["caller-b"])


def test_failed_store_write_after_marker_keeps_effective_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    legacy_path = tmp_path / REVOCATIONS_FILENAME
    legacy_path.write_text(json.dumps({"version": 1, "revoked_caller_ids": ["caller-a"]}))
    store = RevocationStore.for_db(tmp_path / "hotmem.sqlite")
    real_write = RevocationStore._write

    def fail_store_write(path, payload):
        if path == store.path:
            raise OSError("injected")
        real_write(path, payload)

    monkeypatch.setattr(RevocationStore, "_write", staticmethod(fail_store_write))
    with pytest.raises(OSError):
        store.update(remove=RevocationState.of(["caller-a"]))
    assert not store.path.exists()
    assert store.load() == RevocationState.of(["caller-a"])


_MALFORMED_V2 = {
    "v2-missing-approvals": {"version": 2, "revoked_caller_ids": []},
    "v2-approvals-not-list": {
        "version": 2,
        "revoked_caller_ids": [],
        "revoked_approval_ids": "share-x",
    },
    "v2-approval-not-string": {
        "version": 2,
        "revoked_caller_ids": [],
        "revoked_approval_ids": [7],
    },
    "v2-approval-empty": {"version": 2, "revoked_caller_ids": [], "revoked_approval_ids": [""]},
    "v1-with-approvals": {"version": 1, "revoked_caller_ids": [], "revoked_approval_ids": []},
    "unknown-version": {"version": 3, "revoked_caller_ids": [], "revoked_approval_ids": []},
}


@pytest.mark.parametrize("case", sorted(_MALFORMED_V2))
def test_malformed_store_fails_startup_and_reload_closed(tmp_path: Path, case: str):
    raw = json.dumps(_MALFORMED_V2[case])
    with pytest.raises(revocations.RevocationStoreError):
        _store_path(tmp_path).write_text(raw, encoding="utf-8")
        RevocationStore(_store_path(tmp_path)).load()

    _write_share_policy(tmp_path / "policy.json")
    result, run = _serve(tmp_path)
    assert result.exit_code != 0
    assert "revocation store" in result.output and "refusing to start" in result.output
    run.assert_not_called()

    _store_path(tmp_path).unlink()
    with TestClient(_share_app(tmp_path)) as client:
        client.post("/v1/policy/revoke", headers=_OPS, json={"approval_id": "share-x"})
        revision = client.app.state.runtime.policy.revision
        _store_path(tmp_path).write_text(raw, encoding="utf-8")
        res = client.post("/v1/policy/reload", headers=_OPS)
        assert res.status_code == 500 and res.json()["error"] == "revocation_store_unreadable"
        assert client.app.state.runtime.policy.revision == revision
        ids = _seed(client)
        assert _access(client, ids) == {**_OPEN, "x": 404}


def test_cli_startup_passes_unmutated_source_policy_to_runtime(tmp_path: Path):
    _write_share_policy(tmp_path / "policy.json")
    RevocationStore.for_db(tmp_path / "hotmem.sqlite").update(
        add=RevocationState.of(["caller-a"], ["share-x"])
    )
    result, run = _serve(tmp_path)
    assert result.exit_code == 0, result.output
    runtime = run.call_args.args[0].state.runtime
    source = runtime._source_policy
    assert not any(c.revoked for c in source.credentials)
    assert not any(s.revoked for c in source.credentials for s in c.share_approvals)
    effective = {c.caller_id: c for c in runtime.policy.credentials}
    assert effective["caller-a"].revoked and not effective["caller-b"].revoked
    assert [s.revoked for s in effective["recipient"].share_approvals] == [True, False]


def test_policy_audit_events_are_allow_listed_and_management_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    from hotmem.events import OBSERVATIONAL_EVENT_TYPES, classify_event

    assert _POLICY_EVENTS <= OBSERVATIONAL_EVENT_TYPES
    assert {classify_event(t) for t in _POLICY_EVENTS} == {"observational"}

    with TestClient(_share_app(tmp_path)) as client:
        ids = _seed(client)
        client.post("/v1/policy/revoke", headers=_OPS, json={"approval_id": "share-x"})
        client.post("/v1/policy/unrevoke", headers=_OPS, json={"approval_id": "share-x"})

        events = _policy_events(client, _OPS)
        assert [e["event_type"] for e in events] == ["policy.revoked", "policy.unrevoked"]
        for event in events:
            assert set(event["payload"]) == {
                "action",
                "actor_caller_id",
                "target_approval_id",
                "result",
                "policy_revision",
            }
            assert event["payload"]["actor_caller_id"] == "ops"
            assert event["payload"]["target_approval_id"] == "share-x"
            assert event["payload"]["result"] == "durable"
        health = client.get("/v1/health", headers=_OPS).json()
        recent = {e["event_type"] for e in health["recent_activity"]["events"]}
        assert {"policy.revoked", "policy.unrevoked"} <= recent

        # Non-management callers, including a wildcard reader, see none.
        for headers in (_READER, _W, _R, _A):
            assert _policy_events(client, headers) == []
            health = client.get("/v1/health", headers=headers).json()
            assert not _POLICY_EVENTS & {
                e["event_type"] for e in health["recent_activity"]["events"]
            }
            assert all(c["caller_id"] != "ops" for c in health["observed_clients"])

        # Audit failure never masks the result: success stays successful...
        from hotmem import runtime as runtime_mod

        def no_audit(*_a, **_k):
            raise RuntimeError(f"audit down {_TOKEN_OPS}")

        with monkeypatch.context() as m:
            m.setattr(runtime_mod, "append_event", no_audit)
            ok = client.post("/v1/policy/revoke", headers=_OPS, json={"caller_id": "caller-a"})
            assert ok.status_code == 200, ok.text
            assert ok.json()["durable"] is True and ok.json()["audit_recorded"] is False
            assert "audit event was not recorded" in ok.json()["warning"]
            # ...and a persistence error is still reported as one.
            _inject(m, "replace")
            failed = client.post("/v1/policy/revoke", headers=_OPS, json={"caller_id": "caller-b"})
            assert failed.status_code == 500
            assert failed.json()["error"] == "revocation_not_durable"
            assert failed.json()["audit_recorded"] is False
        assert "caller-a" in RevocationStore(_store_path(tmp_path)).load().callers
        assert _access(client, ids) == {**_OPEN, "a": 403, "b": 403}
        _assert_no_any_secrets(ok.text + failed.text)
        _assert_no_any_secrets(json.dumps(client.get("/v1/events", headers=_OPS).json()))


def test_unrevoked_approval_blocked_by_caller_tombstone_reports_caller(tmp_path: Path):
    with TestClient(_share_app(tmp_path)) as client:
        ids = _seed(client)
        client.post("/v1/policy/revoke", headers=_OPS, json={"approval_id": "share-x"})
        client.post("/v1/policy/revoke", headers=_OPS, json={"caller_id": "recipient"})
        res = client.post("/v1/policy/unrevoke", headers=_OPS, json={"approval_id": "share-x"})
        assert res.status_code == 200, res.text
        body = res.json()
        assert body["still_revoked"] == {"caller_ids": [], "approval_ids": ["share-x"]}
        assert body["blocked_by_revoked_callers"] == {"share-x": ["recipient"]}
        assert "unrevoke those callers" in body["note"]
        assert "'recipient'" in body["note"]
        assert "policy.json" not in body["note"]

        res = client.post("/v1/policy/unrevoke", headers=_OPS, json={"caller_id": "recipient"})
        assert res.status_code == 200 and "note" not in res.json()
        assert _access(client, ids) == _OPEN


def test_unrevoke_audit_failure_keeps_durable_result_and_warns(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    from hotmem import runtime as runtime_mod

    with TestClient(_app(tmp_path)) as client:
        client.post("/v1/policy/revoke", headers=_OPS, json={"caller_id": "caller-a"})

        def no_audit(*_a, **_k):
            raise RuntimeError("audit down")

        monkeypatch.setattr(runtime_mod, "append_event", no_audit)
        res = client.post("/v1/policy/unrevoke", headers=_OPS, json={"caller_id": "caller-a"})
        assert res.status_code == 200, res.text
        body = res.json()
        assert body["durable"] is True and body["unrevoked"] == 1
        assert body["audit_recorded"] is False
        assert "audit event was not recorded" in body["warning"]
        assert client.post("/v1/search", headers=_A, json=_SEARCH).status_code == 200
    assert RevocationStore.for_db(tmp_path / "hotmem.sqlite").load() == RevocationState()


def test_unrevoke_during_reload_waits_and_is_not_undone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    from hotmem import runtime as runtime_mod

    app = _app(tmp_path)
    store = RevocationStore.for_db(tmp_path / "hotmem.sqlite")
    with TestClient(app) as client:
        client.post("/v1/policy/revoke", headers=_OPS, json={"caller_id": "caller-a"})
        rt = app.state.runtime
        ops = rt.resolve_caller(token=_TOKEN_OPS)
        lock = _TrackingLock(rt._policy_lock, "reload", "unrevoke")
        snapshot_taken = threading.Event()
        release_reload = threading.Event()
        errors: list[BaseException] = []
        real_apply = runtime_mod.apply_persisted_revocations

        def apply_then_pause(*args, **kwargs):
            # Reload has snapshotted caller-a's tombstone; hold it here.
            result = real_apply(*args, **kwargs)
            snapshot_taken.set()
            assert release_reload.wait(timeout=5)
            return result

        def run(fn, *args, **kwargs):
            try:
                fn(*args, **kwargs)
            except BaseException as err:  # surfaced below
                errors.append(err)

        with monkeypatch.context() as m:
            m.setattr(rt, "_policy_lock", lock)
            m.setattr(runtime_mod, "apply_persisted_revocations", apply_then_pause)
            reloader = threading.Thread(target=run, args=(rt.reload_policy, ops), name="reload")
            unrevoker = threading.Thread(
                target=run,
                args=(rt.unrevoke_policy, ops),
                kwargs={"caller_id": "caller-a"},
                name="unrevoke",
            )
            try:
                reloader.start()
                assert snapshot_taken.wait(timeout=5)
                unrevoker.start()
                assert lock.attempted["unrevoke"].wait(timeout=5)
                assert not lock.acquired["unrevoke"].is_set()
                assert "caller-a" in store.load().callers
            finally:
                release_reload.set()
                reloader.join(timeout=5)
                unrevoker.join(timeout=5)
            assert not reloader.is_alive() and not unrevoker.is_alive()
            assert errors == []
            assert lock.order == ["reload", "unrevoke"]

        # The stale reload snapshot did not re-revoke caller-a.
        assert client.post("/v1/search", headers=_A, json=_SEARCH).status_code == 200
        assert client.post("/v1/policy/reload", headers=_OPS).status_code == 200
        assert client.post("/v1/search", headers=_A, json=_SEARCH).status_code == 200
    assert store.load() == RevocationState()


class _AppDaemonClient:
    """Stand-in for the CLI's daemon client, routed through a TestClient."""

    def __init__(self, client: TestClient, token: str) -> None:
        self._client = client
        self._headers = {"Authorization": f"Bearer {token}"}

    def __enter__(self):
        return self

    def __exit__(self, *exc) -> None:
        return None

    def _post(self, path: str, caller_id, approval_id) -> dict:
        body = {k: v for k, v in (("caller_id", caller_id), ("approval_id", approval_id)) if v}
        resp = self._client.post(path, headers=self._headers, json=body)
        # Starlette's TestClient may use httpx2. Match the exception type
        # emitted by HotMemClient's production httpx transport.
        response = httpx.Response(
            resp.status_code,
            content=resp.content,
            request=httpx.Request("POST", str(resp.request.url)),
        )
        response.raise_for_status()
        return response.json()

    def revoke_policy(self, *, caller_id=None, approval_id=None) -> dict:
        return self._post("/v1/policy/revoke", caller_id, approval_id)

    def unrevoke_policy(self, *, caller_id=None, approval_id=None) -> dict:
        return self._post("/v1/policy/unrevoke", caller_id, approval_id)


def _cli(monkeypatch: pytest.MonkeyPatch, client: TestClient, *args: str):
    from hotmem import cli as cli_mod

    monkeypatch.setattr(
        cli_mod, "_make_daemon_client", lambda _url, **kw: _AppDaemonClient(client, kw["token"])
    )
    return CliRunner().invoke(
        main, ["policy", *args, "--url", "http://testserver", "--token", _TOKEN_OPS]
    )


def test_cli_reports_durability_audit_and_notes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from hotmem import runtime as runtime_mod

    with TestClient(_share_app(tmp_path)) as client:
        ok = _cli(monkeypatch, client, "revoke", "--caller", "recipient")
        assert ok.exit_code == 0, ok.output
        assert "durable=true" in ok.output and "audit_recorded=true" in ok.output

        note = _cli(monkeypatch, client, "unrevoke", "--approval", "share-x")
        assert note.exit_code == 0, note.output
        assert "note: approval 'share-x'" in note.stderr
        assert "unrevoke those callers" in note.stderr

        with monkeypatch.context() as m:
            m.setattr(runtime_mod, "append_event", mock.Mock(side_effect=RuntimeError("down")))
            unaudited = _cli(m, client, "unrevoke", "--caller", "recipient")
            assert unaudited.exit_code == 0, unaudited.output
            assert "durable=true" in unaudited.output
            assert "audit_recorded=false" in unaudited.output
            assert "warning: policy change applied, but its audit event" in unaudited.stderr

            _inject(m, "replace")
            failed = _cli(m, client, "revoke", "--caller", "caller-a")
            assert failed.exit_code != 0
            assert "revocation_not_durable" in failed.output
            assert "durable=false, store_state=unchanged, audit_recorded=false" in failed.output


def test_cli_nondurable_in_memory_mutation_exits_nonzero(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    policy_path = _write_share_policy(tmp_path / "policy.json")
    app = create_app(db_path=":memory:", policy=PolicyConfig.load(policy_path))
    with TestClient(app) as client:
        res = _cli(monkeypatch, client, "revoke", "--caller", "caller-a")
        assert res.exit_code != 0
        assert "durable=false" in res.output
        assert "in-memory database" in res.stderr
        assert "not durable (store_state=in_memory)" in res.output
        # The denial itself still applied in this process.
        assert client.post("/v1/search", headers=_A, json=_SEARCH).status_code == 403


def test_async_client_unrevoke_wrapper(tmp_path: Path):
    import asyncio

    from hotmem.client import AsyncHotMemClient

    with TestClient(_share_app(tmp_path)) as client:
        client.post("/v1/policy/revoke", headers=_OPS, json={"approval_id": "share-x"})

        async def call() -> dict:
            daemon = AsyncHotMemClient(token=_TOKEN_OPS)
            await daemon._client.aclose()
            async with httpx.AsyncClient(
                base_url="http://test",
                headers=_OPS,
                transport=httpx.ASGITransport(app=client.app),
            ) as transport:
                daemon._client = transport
                return await daemon.unrevoke_policy(approval_id="share-x")

        out = asyncio.run(call())
    assert out["unrevoked"] == 1 and out["durable"] is True


def test_share_and_caller_revocation_survive_real_restart_and_cli_unrevoke(tmp_path: Path):
    mount = tmp_path / "mount"
    mount.mkdir()
    _write_share_policy(mount / "policy.json")
    original_policy = (mount / "policy.json").read_bytes()
    log = tmp_path / "daemon.log"
    denied = {**_OPEN, "x": 404, "a": 403}

    port = _free_port()
    proc = _start(mount, port, log)
    try:
        with httpx.Client(base_url=f"http://127.0.0.1:{port}") as client:
            ids = _seed(client)
            assert _access(client, ids) == _OPEN
            res = client.post(
                "/v1/policy/revoke",
                headers=_OPS,
                json={"caller_id": "caller-a", "approval_id": "share-x"},
            )
            assert res.status_code == 200, res.text
            assert _access(client, ids) == denied
    finally:
        _stop(proc)

    # Restore the pre-revocation policy file, then restart and reload.
    (mount / "policy.json").write_bytes(original_policy)
    port = _free_port()
    url = f"http://127.0.0.1:{port}"
    proc = _start(mount, port, log)
    try:
        with httpx.Client(base_url=url) as client:
            assert _access(client, ids) == denied
            assert client.post("/v1/policy/reload", headers=_OPS).status_code == 200
            assert _access(client, ids) == denied
            denied_cli = CliRunner().invoke(
                main,
                ["policy", "unrevoke", "--url", url, "--token", _TOKEN_R, "--approval", "share-x"],
            )
            assert denied_cli.exit_code != 0
            assert _access(client, ids) == denied
            cli = CliRunner().invoke(
                main,
                [
                    "policy",
                    "unrevoke",
                    "--url",
                    url,
                    "--token",
                    _TOKEN_OPS,
                    "--caller",
                    "caller-a",
                    "--approval",
                    "share-x",
                ],
            )
            assert cli.exit_code == 0, cli.output
            assert "policy-unrevoke" in cli.output
            _assert_no_any_secrets(cli.output + denied_cli.output)
            assert _access(client, ids) == _OPEN
    finally:
        _stop(proc)

    port = _free_port()
    proc = _start(mount, port, log)
    try:
        with httpx.Client(base_url=f"http://127.0.0.1:{port}") as client:
            assert _access(client, ids) == _OPEN
            assert client.post("/v1/policy/reload", headers=_OPS).status_code == 200
            assert _access(client, ids) == _OPEN
            events = _policy_events(client, _OPS)
            assert [e["event_type"] for e in events] == ["policy.revoked", "policy.unrevoked"]
            assert _policy_events(client, _READER) == []
            _assert_no_any_secrets(json.dumps(events))
    finally:
        _stop(proc)

    assert _stored(mount) == {"version": 2, "revoked_caller_ids": [], "revoked_approval_ids": []}
    _assert_no_any_secrets(log.read_text(errors="replace"))
