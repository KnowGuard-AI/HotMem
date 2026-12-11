"""Durable caller revocation store (#163).

Purpose:
    Keep caller revocations outside the source policy document so neither
    ``/v1/policy/reload`` nor a daemon restart on the same mount can silently
    restore a revoked caller. The store lives next to the database
    (``revocations.json`` in the mount/database directory) and records only
    stable, non-secret caller IDs, never token values or digests.

Interface:
    RevocationStore.for_db(db_path) — store beside a database file
    RevocationStore.load() — persisted caller IDs; missing file = none
    RevocationStore.add_caller(caller_id) — durable, atomic, idempotent add;
        an already-stored ID is re-synced so a retry confirms durability
    apply_persisted_revocations(policy, store, extra) — the one seam both
        startup and reload use before remote-auth validation/assignment

Failure semantics:
    A corrupt or unreadable store raises RevocationStoreError; callers fail
    startup or reject reload. A failed write raises, so callers never report
    durable success for it.

Platform durability:
    POSIX: fsync the temp file, os.replace it over the store, then fsync the
    directory. Windows: fsync the temp file, then request
    MoveFileExW(REPLACE_EXISTING | WRITE_THROUGH); a failure raises the Win32
    error and there is no fallback to os.replace. Same-volume rename crash
    durability of the Windows path has not been independently tested and is
    not claimed equivalent to POSIX.

Deps: stdlib, hotmem.fsutil.
"""

from __future__ import annotations

import contextlib
import ctypes
import json
import os
import tempfile
import threading
from collections.abc import Iterable
from pathlib import Path
from typing import TYPE_CHECKING

from hotmem.fsutil import fsync_dir

if TYPE_CHECKING:
    from hotmem.policy import PolicyConfig

REVOCATIONS_FILENAME = "revocations.json"
_FORMAT_VERSION = 1

_WINDOWS = os.name == "nt"
_MOVEFILE_REPLACE_EXISTING = 0x1
_MOVEFILE_WRITE_THROUGH = 0x8


def _move_file_write_through(src: str, dst: Path) -> None:
    """Replace ``dst`` with ``src`` via MoveFileExW write-through; raise on failure."""
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    move_file_ex = kernel32.MoveFileExW
    move_file_ex.argtypes = (wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD)
    move_file_ex.restype = wintypes.BOOL
    flags = _MOVEFILE_REPLACE_EXISTING | _MOVEFILE_WRITE_THROUGH
    if not move_file_ex(src, str(dst), flags):
        raise ctypes.WinError(ctypes.get_last_error())


def _replace_file(src: str, dst: Path) -> None:
    """Replace ``dst`` with ``src`` (os.replace; MoveFileExW write-through on Windows)."""
    if _WINDOWS:
        _move_file_write_through(src, dst)
    else:
        os.replace(src, dst)


class RevocationStoreError(Exception):
    """The persisted revocation store is unreadable or corrupt."""


class RevocationStore:
    """Atomic JSON set of revoked caller IDs on the data mount."""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self._lock = threading.Lock()

    @classmethod
    def for_db(cls, db_path: str | Path) -> RevocationStore:
        """Return the store in the directory that holds ``db_path``."""
        return cls(Path(db_path).resolve().parent / REVOCATIONS_FILENAME)

    def load(self) -> frozenset[str]:
        """Return persisted revoked caller IDs; a missing store means none."""
        try:
            raw = self.path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return frozenset()
        except (OSError, UnicodeDecodeError) as err:
            raise RevocationStoreError(
                f"revocation store {self.path} is unreadable: {type(err).__name__}"
            ) from err
        try:
            data = json.loads(raw)
        except json.JSONDecodeError as err:
            raise RevocationStoreError(
                f"revocation store {self.path} is corrupt: invalid JSON"
            ) from err
        ids = data.get("revoked_caller_ids") if isinstance(data, dict) else None
        if (
            not isinstance(data, dict)
            or data.get("version") != _FORMAT_VERSION
            or not isinstance(ids, list)
            or not all(isinstance(i, str) and i for i in ids)
        ):
            raise RevocationStoreError(
                f"revocation store {self.path} is corrupt: unexpected structure"
            )
        return frozenset(ids)

    def add_caller(self, caller_id: str) -> bool:
        """Durably record ``caller_id``; return False if it was already stored.

        An already-stored ID is re-synced before returning (POSIX: file and
        directory fsync; Windows: a fresh fsync + write-through move request,
        see module docstring for its untested crash durability), so a retry
        after a failed earlier publish re-establishes durability instead of
        trusting that attempt.
        Raises RevocationStoreError or OSError when durability is not
        established; the previous store file is left intact.
        """
        with self._lock:
            current = self.load()
            if caller_id in current:
                self._sync_existing(current)
                return False
            self._write(current | {caller_id})
            return True

    def _sync_existing(self, caller_ids: Iterable[str]) -> None:
        if _WINDOWS:
            # No directory fsync on Windows; re-publish via a write-through
            # move request (crash durability not independently verified).
            self._write(caller_ids)
            return
        # O_RDWR is a portability choice: fsync on a read-only descriptor is
        # not guaranteed to be accepted everywhere.
        fd = os.open(self.path, os.O_RDWR)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
        fsync_dir(self.path.parent)

    def _write(self, caller_ids: Iterable[str]) -> None:
        payload = json.dumps(
            {"version": _FORMAT_VERSION, "revoked_caller_ids": sorted(caller_ids)},
            indent=2,
        )
        fd, tmp = tempfile.mkstemp(
            prefix=f".{REVOCATIONS_FILENAME}.", suffix=".tmp", dir=self.path.parent
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(payload + "\n")
                fh.flush()
                os.fsync(fh.fileno())
            _replace_file(tmp, self.path)
        except BaseException:
            with contextlib.suppress(FileNotFoundError):
                os.unlink(tmp)
            raise
        fsync_dir(self.path.parent)  # no-op on Windows; it relies on WRITE_THROUGH


def apply_persisted_revocations(
    policy: PolicyConfig | None,
    store: RevocationStore,
    extra_caller_ids: Iterable[str] = (),
) -> frozenset[str]:
    """Load ``store`` and revoke its callers (plus ``extra_caller_ids``) in ``policy``.

    Does not bump the policy revision. Raises RevocationStoreError before
    touching ``policy`` if the store is unreadable or corrupt. Returns the
    full set of caller IDs applied.
    """
    caller_ids = store.load() | frozenset(extra_caller_ids)
    if policy is not None:
        revision = policy.revision
        for caller_id in sorted(caller_ids):
            policy.revoke_caller(caller_id)
        policy.revision = revision
    return caller_ids
