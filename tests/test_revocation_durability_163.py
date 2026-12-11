"""Durable caller revocation across reload and restart (#163, MVT-32)."""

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
from hotmem.policy import CallerCredential, PolicyConfig, hash_token
from hotmem.revocations import REVOCATIONS_FILENAME, RevocationStore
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


def _store_path(mount: Path) -> Path:
    return mount / REVOCATIONS_FILENAME


def _assert_no_secrets(text: str) -> None:
    for secret in _SECRETS:
        assert secret not in text


def test_store_missing_means_no_revocations_and_creates_nothing(tmp_path: Path):
    store = RevocationStore.for_db(tmp_path / "hotmem.sqlite")
    assert store.load() == frozenset()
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
    assert json.loads(raw) == {"version": 1, "revoked_caller_ids": ["caller-a"]}
    _assert_no_secrets(raw)
    assert not [p for p in tmp_path.iterdir() if p.name.endswith(".tmp")]


def test_new_runtime_on_same_mount_applies_store(tmp_path: Path):
    with TestClient(_app(tmp_path)) as client:
        client.post("/v1/policy/revoke", headers=_OPS, json={"caller_id": "caller-a"})
    with TestClient(_app(tmp_path)) as client:
        assert client.post("/v1/search", headers=_A, json=_SEARCH).status_code == 403
        assert client.post("/v1/search", headers=_B, json=_SEARCH).status_code == 200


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
        assert "caller-a" in RevocationStore.for_db(tmp_path / "hotmem.sqlite").load()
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
        "version": 1,
        "revoked_caller_ids": ["caller-a"],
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

    assert loads == [("kernel32", {"use_last_error": True})] * 2
    assert move_file.argtypes == (wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD)
    assert move_file.restype is wintypes.BOOL
    assert len(move_file.calls) == 2
    for src, dst, flags in move_file.calls:
        assert flags == 0x1 | 0x8  # MOVEFILE_REPLACE_EXISTING | MOVEFILE_WRITE_THROUGH
        assert dst == str(store.path)
        assert Path(src).parent == store.path.parent
        assert Path(src).name.startswith(f".{REVOCATIONS_FILENAME}.")
    assert store.load() == {"caller-a"}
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
                assert "caller-a" not in store.load()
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

    assert "caller-a" in store.load()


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
