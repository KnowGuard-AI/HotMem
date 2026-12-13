"""Shared fixtures for HotMem tests."""

from __future__ import annotations

import logging
from pathlib import Path

import pytest

from hotmem.db import MemoryDB
from hotmem.storage import LocalFilesystemAdapter


@pytest.fixture(autouse=True)
def _explicit_hash_embedder(monkeypatch: pytest.MonkeyPatch):
    """Pin the suite to the explicit legacy ``hash`` embedder (#158).

    The default is potion-base-8M, which needs a model fetched by
    `hotmem model fetch`; the suite never downloads models, and its golden
    fixtures were recorded under ``hotmem-hash-v1``. This is the documented
    explicit selection (HOTMEM_EMBEDDER=hash), inherited by CLI subprocesses.
    Tests of the default itself clear it (see tests/test_semantic_default.py).
    """
    monkeypatch.setenv("HOTMEM_EMBEDDER", "hash")


@pytest.fixture
def tmp_db(tmp_path: Path) -> MemoryDB:
    """Provide a fresh SQLite DB for each test."""
    db_path = tmp_path / "test.sqlite"
    db = MemoryDB(db_path)
    yield db
    db.close()


@pytest.fixture
def tmp_mount(tmp_path: Path) -> Path:
    """Provide a temporary mount directory."""
    mount = tmp_path / "mount"
    mount.mkdir()
    return mount


@pytest.fixture
def fixture_file(tmp_path: Path) -> Path:
    """A deterministic binary fixture file (1024 bytes) for range reads."""
    p = tmp_path / "data.bin"
    p.write_bytes(bytes(range(256)) * 4)
    return p


@pytest.fixture
def spy_adapter(fixture_file: Path):
    """A SpyAdapter wrapping main's LocalFilesystemAdapter, rooted at the fixture dir."""
    from spy import SpyAdapter

    # Main's LocalFilesystemAdapter resolves bare paths against CWD, so we
    # give it absolute paths via the fixture's parent as base_dir in tests.
    return SpyAdapter(LocalFilesystemAdapter())


@pytest.fixture
def app_client(tmp_path: Path, fixture_file: Path):
    """A FastAPI TestClient with storage rooted at the fixture file's dir."""
    from fastapi.testclient import TestClient

    from hotmem.server import create_app

    # Copy the fixture into the mount dir so relative URIs resolve there.
    mount = tmp_path / "mount"
    mount.mkdir()
    target = mount / fixture_file.name
    target.write_bytes(fixture_file.read_bytes())

    db_path = mount / "hotmem.sqlite"
    app = create_app(db_path=db_path, base_dir=mount)
    with TestClient(app) as c:
        c.mount_dir = mount  # type: ignore[attr-defined]
        c.fixture_path = target  # type: ignore[attr-defined]
        yield c


class _LogCapture(logging.Handler):
    def __init__(self) -> None:
        super().__init__(level=logging.DEBUG)
        self.lines: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.lines.append(self.format(record))

    @property
    def text(self) -> str:
        return "\n".join(self.lines)


@pytest.fixture
def hotmem_logs():
    """Capture every HotMem trace line, including its JSON detail payload.

    Used to prove sensitive values (credentials, #165; private-session query
    text, #160) never reach logs.
    """
    from hotmem.trace import _JsonFormatter

    handler = _LogCapture()
    handler.setFormatter(_JsonFormatter())
    loggers = [
        logging.getLogger(name)
        for name in list(logging.Logger.manager.loggerDict)
        if name.startswith("hotmem.")
    ]
    for logger in loggers:
        logger.addHandler(handler)
    yield handler
    for logger in loggers:
        logger.removeHandler(handler)


DURABLE_TABLES = (
    "memories",
    "events",
    "store_meta",
    "operation_ledger",
    "memory_tombstones",
    "memory_replay_watermarks",
    "bundle_index",
    "handoff_ledger",
    "sync_checkpoints",
)


def _capture_durable_state(db_path: Path) -> dict[str, list[tuple]]:
    import sqlite3

    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        present = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        return {
            table: sorted(conn.execute(f"SELECT * FROM {table}").fetchall(), key=repr)
            for table in DURABLE_TABLES
            if table in present
        }
    finally:
        conn.close()


@pytest.fixture
def durable_state():
    """Return a function capturing every row of every durable table (#160, #168).

    Reads through an independent read-only connection, so the capture itself
    cannot change the store.
    """
    return _capture_durable_state
