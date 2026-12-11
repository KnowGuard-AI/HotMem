"""Re-embed an existing store under a different embedder.

Purpose:
    Rows stored under one embedding descriptor score zero cosine under any
    other (mixed-space safety, issue #78), so switching a store from the hash
    default to a semantic embedder needs its vectors rebuilt. This walks the
    rows that are not yet in the active space, re-embeds their searchable
    text, and updates vector, dimension, and descriptor together.

    The pass is batched (one transaction per batch), resumable (already
    converted rows are skipped, so an interrupted run continues where it
    stopped), and idempotent. Memory text, ids, hashes, provenance, and
    timestamps are never touched; only the derived vector changes.

    Re-embedding is the one explicit conversion path (#158). The implicit
    default embedder never converts, reinterprets, or mixes a store's
    existing vectors: ``check_default_embedding_space`` refuses such a store
    and names the explicit choices instead.

Interface:
    reembed_store(db, embedder, batch_size?, dry_run?, on_progress?) -> ReembedResult
    read_embedding_spaces(db_path) -> {embedding_model: count}, read-only
    foreign_embedding_spaces(counts, active_key) -> spaces other than the active one
    check_default_embedding_space(counts, embedder, store=) - raises
        EmbeddingSpaceMismatchError when the default would mix spaces

Deps: hotmem.db, hotmem.embed, hotmem.events
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from hotmem.db import MemoryDB
from hotmem.embed import EMBEDDING_MODEL, Embedder, pack_embedding
from hotmem.events import EventType, append_event
from hotmem.trace import Timer, get_tracer

_trace = get_tracer("reembed")


class EmbeddingSpaceMismatchError(ValueError):
    """The implicit default embedder would mix a store's existing vector spaces."""


def read_embedding_spaces(db_path: str | Path) -> dict[str, int]:
    """Count a store's vectors by ``embedding_model`` without creating or migrating it.

    A missing file is an empty store. A file SQLite cannot read as a HotMem
    store is reported as empty here; the caller's normal open path produces
    the authoritative error.
    """
    path = Path(db_path).expanduser()
    if not path.is_file():
        return {}
    try:
        db = MemoryDB(path, read_only=True)
    except sqlite3.DatabaseError:
        return {}
    try:
        return db.embedding_model_counts()
    except sqlite3.DatabaseError:
        return {}
    finally:
        db.close()


def foreign_embedding_spaces(counts: Mapping[str, int], active_key: str) -> dict[str, int]:
    """Return the stored vector spaces, with counts, that differ from ``active_key``."""
    return {key: n for key, n in sorted(counts.items()) if n and key != active_key}


def _keep_space_hint(key: str) -> str:
    if key == EMBEDDING_MODEL:
        return "--embedder hash (or HOTMEM_EMBEDDER=hash)"
    if key.startswith("local-m2v/"):
        return "--embedder local-semantic with the matching --embedder-model-path"
    return "the embedder that produced it"


def check_default_embedding_space(
    counts: Mapping[str, int], embedder: Embedder, *, store: str
) -> None:
    """Refuse a store whose vectors lie outside the implicit default's space (#158).

    Vectors from another embedding space score zero cosine, so serving them
    under the default would silently degrade retrieval, and new writes would
    silently mix spaces. Nothing is converted here: the operator chooses
    between the explicit re-embedding path and explicitly keeping the
    store's current space.
    """
    active = embedder.descriptor.key
    foreign = foreign_embedding_spaces(counts, active)
    if not foreign:
        return
    stored = ", ".join(f"{key} ({n})" for key, n in foreign.items())
    keep = "; ".join(f"{_keep_space_hint(key)} for {key}" for key in foreign)
    raise EmbeddingSpaceMismatchError(
        f"store {store} holds vectors outside the default embedder's space {active!r}: "
        f"{stored}. HotMem does not reinterpret or silently mix embedding spaces, so its "
        "records and vectors were left unchanged. Choose explicitly: convert the store "
        f"once with `hotmem reembed --db {store}` (stop any daemon first; --dry-run "
        f"counts the rows), or keep its current space by selecting it: {keep}."
    )


@dataclass
class ReembedResult:
    embedding_model: str
    dry_run: bool
    reembedded: int = 0
    failed: int = 0
    before: dict[str, int] = field(default_factory=dict)
    after: dict[str, int] = field(default_factory=dict)
    ms: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "embedding_model": self.embedding_model,
            "dry_run": self.dry_run,
            "reembedded": self.reembedded,
            "failed": self.failed,
            "before": dict(self.before),
            "after": dict(self.after),
            "ms": round(self.ms, 2),
        }


def reembed_store(
    db: MemoryDB,
    embedder: Embedder,
    *,
    batch_size: int = 500,
    dry_run: bool = False,
    on_progress: Callable[[int], None] | None = None,
) -> ReembedResult:
    """Rebuild stored vectors that are not in ``embedder``'s space.

    ``dry_run`` counts the rows that would change without writing. A row whose
    text fails to embed is left exactly as it was and counted in ``failed``;
    the pass continues, and a later run retries it.
    """
    if batch_size < 1:
        raise ValueError(f"batch_size must be positive (got {batch_size})")
    descriptor = embedder.descriptor
    key = descriptor.key
    result = ReembedResult(embedding_model=key, dry_run=dry_run, before=db.embedding_model_counts())

    with Timer() as timer:
        cursor = 0
        while True:
            rows = db.reembed_candidates(key, after_rowid=cursor, limit=batch_size)
            if not rows:
                break
            cursor = int(rows[-1]["_rowid"])
            if dry_run:
                result.reembedded += len(rows)
            else:
                try:
                    batch_reembedded = 0
                    batch_failed = 0
                    for row in rows:
                        text = row.get("fact_text") or row.get("fact_summary") or ""
                        try:
                            vector = embedder.embed(text)
                            if len(vector) != descriptor.dimension:
                                raise ValueError(
                                    f"embedder returned {len(vector)} dims, "
                                    f"descriptor declares {descriptor.dimension}"
                                )
                        except Exception as err:
                            result.failed += 1
                            batch_failed += 1
                            _trace.warn(
                                "embed",
                                "row left unchanged; embedding failed",
                                detail={"id": row["id"], "error": type(err).__name__},
                            )
                            continue
                        db.update_embedding(
                            str(row["id"]),
                            pack_embedding(vector),
                            embedding_dim=descriptor.dimension,
                            embedding_model=key,
                            _commit=False,
                        )
                        result.reembedded += 1
                        batch_reembedded += 1
                    if batch_reembedded:
                        # The fingerprint change must commit with the vectors:
                        # interruption between batches must invalidate an index.
                        append_event(
                            db,
                            event_type=EventType.EMBEDDING_REBUILT,
                            payload={
                                "embedding_model": key,
                                "embedding_dim": descriptor.dimension,
                                "reembedded": batch_reembedded,
                                "failed": batch_failed,
                            },
                            _commit=False,
                        )
                    db.commit()
                except BaseException:
                    db.rollback()
                    raise
            if on_progress is not None:
                on_progress(len(rows))

    result.after = result.before if dry_run else db.embedding_model_counts()
    result.ms = timer.ms
    _trace.info(
        "reembed", f"re-embedded {result.reembedded} row(s) under {key}", detail=result.to_dict()
    )
    return result
