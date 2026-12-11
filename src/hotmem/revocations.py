"""Durable caller and share-approval revocation store (#163).

Purpose:
    Keep revocation tombstones outside the source policy document so neither
    ``/v1/policy/reload``, a daemon restart on the same mount, nor restoring
    an older policy file can silently restore a revoked caller or share
    approval. The store lives next to the database (``revocations.json`` in
    the mount/database directory) and records only stable, non-secret caller
    and approval IDs, never token values or digests. Only an explicit
    authorized unrevoke removes a tombstone.

Format:
    Version 2: ``{"version": 2, "revoked_caller_ids": [...],
    "revoked_approval_ids": [...]}``, both lists required, sorted and unique.
    Version 1 (``revoked_caller_ids`` only) is read as callers plus no
    approvals. Writes always produce version 2, so an older binary that only
    understands version 1 refuses to start instead of dropping approvals.

Interface:
    RevocationState — immutable (callers, approvals) pair of ID sets
    RevocationStore.for_db(db_path) — store beside a database file
    RevocationStore.load() — persisted RevocationState; missing file = empty
    RevocationStore.update(add=..., remove=..., pinned=...) — one atomic
        replacement of (persisted | pinned | add) - remove; an unchanged
        result is re-synced so a retry confirms durability (an absent store
        with an empty result needs no write)
    RevocationStore.add_caller(caller_id) — convenience single-caller add
    apply_revocations(policy, state) — revoke ``state`` in ``policy`` in place
    apply_persisted_revocations(policy, store, pinned) — the one seam both
        startup and reload use before remote-auth validation/assignment

Failure semantics:
    A corrupt or unreadable store raises RevocationStoreError; callers fail
    startup or reject reload. A failure before the replace step raises the
    original error and leaves the previous store intact. A failure after the
    replace step (directory sync) raises RevocationCommitUncertain: the new
    file is in place and valid, but may not survive a crash.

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
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from hotmem.fsutil import fsync_dir

if TYPE_CHECKING:
    from hotmem.policy import PolicyConfig

REVOCATIONS_FILENAME = "revocations.json"
_FORMAT_VERSION = 2
_CALLERS_KEY = "revoked_caller_ids"
_APPROVALS_KEY = "revoked_approval_ids"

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


class RevocationCommitUncertain(Exception):
    """The store was replaced, but syncing it to stable storage failed.

    The on-disk file is valid and holds the new state, but it may not survive
    a crash. Callers must not report the change as durable.
    """


@dataclass(frozen=True)
class RevocationState:
    """Revoked caller IDs and share approval IDs."""

    callers: frozenset[str] = frozenset()
    approvals: frozenset[str] = frozenset()

    def __or__(self, other: RevocationState) -> RevocationState:
        return RevocationState(self.callers | other.callers, self.approvals | other.approvals)

    def __sub__(self, other: RevocationState) -> RevocationState:
        return RevocationState(self.callers - other.callers, self.approvals - other.approvals)

    @classmethod
    def of(cls, callers: Iterable[str] = (), approvals: Iterable[str] = ()) -> RevocationState:
        return cls(frozenset(i for i in callers if i), frozenset(i for i in approvals if i))


EMPTY = RevocationState()


def _id_list(data: dict, key: str) -> list[str] | None:
    ids = data.get(key)
    if not isinstance(ids, list) or not all(isinstance(i, str) and i for i in ids):
        return None
    return ids


class RevocationStore:
    """Atomic JSON sets of revoked caller and approval IDs on the data mount."""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self._lock = threading.Lock()

    @classmethod
    def for_db(cls, db_path: str | Path) -> RevocationStore:
        """Return the store in the directory that holds ``db_path``."""
        return cls(Path(db_path).resolve().parent / REVOCATIONS_FILENAME)

    def load(self) -> RevocationState:
        """Return persisted revocations; a missing store means none."""
        try:
            raw = self.path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return RevocationState()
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
        version = data.get("version") if isinstance(data, dict) else None
        callers = _id_list(data, _CALLERS_KEY) if isinstance(data, dict) else None
        if version == 1 and callers is not None and _APPROVALS_KEY not in data:
            return RevocationState.of(callers)
        approvals = _id_list(data, _APPROVALS_KEY) if version == 2 else None
        if callers is None or approvals is None:
            raise RevocationStoreError(
                f"revocation store {self.path} is corrupt: unexpected structure"
            )
        return RevocationState.of(callers, approvals)

    def update(
        self,
        *,
        add: RevocationState = EMPTY,
        remove: RevocationState = EMPTY,
        pinned: RevocationState = EMPTY,
    ) -> RevocationState:
        """Durably store ``(persisted | pinned | add) - remove`` in one replacement.

        ``pinned`` carries in-memory denials (for example an earlier revoke
        whose write failed) so an unrelated later write cannot erase them.
        An unchanged result is re-synced before returning (POSIX: file and
        directory fsync; Windows: a fresh fsync + write-through move request,
        see module docstring), so a retry after a failed earlier publish
        re-establishes durability instead of trusting that attempt.

        Raises RevocationStoreError, or OSError before the replace step (the
        previous store file is left intact), or RevocationCommitUncertain
        after it. Returns the stored state.
        """
        with self._lock:
            current = self.load()
            target = (current | pinned | add) - remove
            if target != current:
                self._write(target)
            elif self.path.exists():
                self._sync_existing(target)
            return target

    def add_caller(self, caller_id: str) -> bool:
        """Durably record ``caller_id``; return False if it was already stored."""
        known = caller_id in self.load().callers
        self.update(add=RevocationState.of([caller_id]))
        return not known

    def _sync_existing(self, state: RevocationState) -> None:
        if _WINDOWS:
            # No directory fsync on Windows; re-publish via a write-through
            # move request (crash durability not independently verified).
            self._write(state)
            return
        try:
            # O_RDWR is a portability choice: fsync on a read-only descriptor
            # is not guaranteed to be accepted everywhere.
            fd = os.open(self.path, os.O_RDWR)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
            fsync_dir(self.path.parent)
        except OSError as err:
            # The file already holds ``state``; only its durability is unknown.
            raise RevocationCommitUncertain(type(err).__name__) from err

    def _write(self, state: RevocationState) -> None:
        payload = json.dumps(
            {
                "version": _FORMAT_VERSION,
                _CALLERS_KEY: sorted(state.callers),
                _APPROVALS_KEY: sorted(state.approvals),
            },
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
        try:
            fsync_dir(self.path.parent)  # no-op on Windows; it relies on WRITE_THROUGH
        except OSError as err:
            raise RevocationCommitUncertain(type(err).__name__) from err


def apply_revocations(policy: PolicyConfig | None, state: RevocationState) -> None:
    """Revoke ``state``'s callers and approvals in ``policy`` in place.

    Does not bump the policy revision.
    """
    if policy is None:
        return
    revision = policy.revision
    for caller_id in sorted(state.callers):
        policy.revoke_caller(caller_id)
    for approval_id in sorted(state.approvals):
        policy.revoke_share_approval(approval_id)
    policy.revision = revision


def apply_persisted_revocations(
    policy: PolicyConfig | None,
    store: RevocationStore,
    pinned: RevocationState = EMPTY,
) -> RevocationState:
    """Load ``store`` and revoke its entries (plus ``pinned``) in ``policy``.

    Raises RevocationStoreError before touching ``policy`` if the store is
    unreadable or corrupt. Returns the full state applied.
    """
    state = store.load() | pinned
    apply_revocations(policy, state)
    return state
