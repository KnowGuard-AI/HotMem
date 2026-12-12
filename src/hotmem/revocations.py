"""Durable caller and share-approval revocation store (#163).

Purpose:
    Keep revocation tombstones outside the source policy document so neither
    ``/v1/policy/reload``, a daemon restart on the same mount, nor restoring
    an older policy file can silently restore a revoked caller or share
    approval. Each database has its own store beside it
    (``<db file name>.revocations.json``), so two databases in one directory
    never share tombstones. The store records only stable, non-secret caller
    and approval IDs, never token values or digests. Only an explicit
    authorized unrevoke removes a tombstone. An in-memory database
    (``:memory:``) gets a process-local store that never touches the
    filesystem and never reports a change as durable.

Format:
    Per-database store, version 2: ``{"version": 2, "revoked_caller_ids":
    [...], "revoked_approval_ids": [...]}``, both lists required, sorted and
    unique. Version 1 (``revoked_caller_ids`` only) is read as callers plus
    no approvals.

Migration from the directory-wide store:
    Earlier builds kept one ``revocations.json`` (v1 or v2) per directory. It
    is never deleted or narrowed. A database without its own store reads it
    as its starting state, so every database that shared the directory keeps
    the old tombstones (fail closed). The first write for any database first
    rewrites ``revocations.json`` in place as a version 3 marker that keeps
    the same ID lists, then writes the per-database store. Older binaries
    accept only versions 1 (and 2), so they refuse to start against a
    migrated directory instead of ignoring the per-database tombstones. A
    database created later in that directory also starts from the marker's
    lists; clear them per database with unrevoke.

Interface:
    RevocationState — immutable (callers, approvals) pair of ID sets
    RevocationStore.for_db(db_path) — the store for one database
    RevocationStore.durable — False for the process-local ``:memory:`` store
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
    A corrupt or unreadable store (or legacy file) raises
    RevocationStoreError; callers fail startup or reject reload. A failure
    before the replace step raises the original error and leaves the
    previous store intact. A failure after the replace step (directory sync)
    raises RevocationCommitUncertain: the new file is in place and valid,
    but may not survive a crash.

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

# Directory-wide store of earlier builds; after migration a version 3 marker.
REVOCATIONS_FILENAME = "revocations.json"
STORE_SUFFIX = ".revocations.json"
_FORMAT_VERSION = 2
_MARKER_VERSION = 3
_IN_MEMORY_DB_PATHS = ("", ":memory:")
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


def _read_state(path: Path, *, versions: tuple[int, ...]) -> tuple[int, RevocationState] | None:
    """Parse a store file as ``(version, state)``; None if it is missing.

    Raises RevocationStoreError if it is unreadable, corrupt, or of a
    version outside ``versions``.
    """
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except (OSError, UnicodeDecodeError) as err:
        raise RevocationStoreError(
            f"revocation store {path} is unreadable: {type(err).__name__}"
        ) from err
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as err:
        raise RevocationStoreError(f"revocation store {path} is corrupt: invalid JSON") from err
    version = data.get("version") if isinstance(data, dict) else None
    callers = _id_list(data, _CALLERS_KEY) if version in versions else None
    if version == 1 and callers is not None and _APPROVALS_KEY not in data:
        return 1, RevocationState.of(callers)
    approvals = _id_list(data, _APPROVALS_KEY) if version in versions and version != 1 else None
    if callers is None or approvals is None:
        raise RevocationStoreError(f"revocation store {path} is corrupt: unexpected structure")
    return version, RevocationState.of(callers, approvals)


class RevocationStore:
    """Atomic JSON sets of revoked caller and approval IDs for one database."""

    def __init__(self, path: str | Path | None, legacy_path: str | Path | None = None) -> None:
        # ``path`` None is a process-local, non-durable store (``:memory:``).
        self.path = Path(path) if path is not None else None
        self.legacy_path = Path(legacy_path) if legacy_path is not None else None
        self._memory = RevocationState()
        self._lock = threading.Lock()

    @classmethod
    def for_db(cls, db_path: str | Path) -> RevocationStore:
        """Return the store for ``db_path``; ``:memory:`` gets a process-local one."""
        if str(db_path) in _IN_MEMORY_DB_PATHS:
            return cls(None)
        db = Path(db_path).resolve()
        return cls(db.parent / f"{db.name}{STORE_SUFFIX}", db.parent / REVOCATIONS_FILENAME)

    @property
    def durable(self) -> bool:
        """False when changes live only in this process."""
        return self.path is not None

    def load(self) -> RevocationState:
        """Return persisted revocations; a missing store means none.

        A database without its own store starts from the legacy
        directory-wide file (v1, v2, or a v3 migration marker).
        """
        if self.path is None:
            return self._memory
        found = _read_state(self.path, versions=(1, _FORMAT_VERSION))
        if found is None and self.legacy_path is not None:
            found = self._read_legacy()
        return found[1] if found is not None else RevocationState()

    def _read_legacy(self) -> tuple[int, RevocationState] | None:
        assert self.legacy_path is not None
        return _read_state(self.legacy_path, versions=(1, _FORMAT_VERSION, _MARKER_VERSION))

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
            if self.path is None:
                self._memory = target
            elif target != current:
                self._mark_legacy_migrated()
                self._write(self.path, _payload(_FORMAT_VERSION, target))
            elif self.path.exists():
                self._sync_existing(target)
            return target

    def add_caller(self, caller_id: str) -> bool:
        """Durably record ``caller_id``; return False if it was already stored."""
        known = caller_id in self.load().callers
        self.update(add=RevocationState.of([caller_id]))
        return not known

    def _mark_legacy_migrated(self) -> None:
        """Rewrite the directory-wide file as a v3 marker keeping its IDs.

        Runs before the first per-database write, so an older binary refuses
        to start rather than ignore the per-database tombstones.
        """
        if self.legacy_path is None:
            return
        found = self._read_legacy()
        if found is not None and found[0] == _MARKER_VERSION:
            return
        seed = found[1] if found is not None else RevocationState()
        payload = _payload(_MARKER_VERSION, seed)
        payload["per_database_stores"] = True
        # A failed directory sync here is covered by the per-database write,
        # which syncs the same directory before reporting durability.
        with contextlib.suppress(RevocationCommitUncertain):
            self._write(self.legacy_path, payload)

    def _sync_existing(self, state: RevocationState) -> None:
        assert self.path is not None
        if _WINDOWS:
            # No directory fsync on Windows; re-publish via a write-through
            # move request (crash durability not independently verified).
            self._write(self.path, _payload(_FORMAT_VERSION, state))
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

    @staticmethod
    def _write(path: Path, payload: dict) -> None:
        fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(json.dumps(payload, indent=2) + "\n")
                fh.flush()
                os.fsync(fh.fileno())
            _replace_file(tmp, path)
        except BaseException:
            with contextlib.suppress(FileNotFoundError):
                os.unlink(tmp)
            raise
        try:
            fsync_dir(path.parent)  # no-op on Windows; it relies on WRITE_THROUGH
        except OSError as err:
            raise RevocationCommitUncertain(type(err).__name__) from err


def _payload(version: int, state: RevocationState) -> dict:
    return {
        "version": version,
        _CALLERS_KEY: sorted(state.callers),
        _APPROVALS_KEY: sorted(state.approvals),
    }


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
