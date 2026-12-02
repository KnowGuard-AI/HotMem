"""HotMem swap - JSONL hydration and snapshot.

Purpose:
    Load memories from a swap file (JSONL) into the database, and export
    the current database state back to a swap file. Deduplicates on the
    namespace-scoped logical identity ``(namespace, content_hash)`` (#100).

    Hydration runs every record through the shared interchange normalization
    (hotmem.interchange, issue #67): all v2 fields survive the round-trip,
    one embedding-compatibility rule applies, and parsing is bounded-batch
    with database-backed deduplication.

Interface:
    hydrate(db, swap_path) -> HydrateResult
    snapshot(db, swap_path, include_embeddings=True) -> SnapshotResult
    compute_content_hash(identifier, fact_text) -> str   (re-exported)

Deps: hotmem.db, hotmem.embed, hotmem.interchange, hotmem.trace
Extension: add compression, encryption, or remote swap sources here.
"""

from __future__ import annotations

import base64
import gzip
import json
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import TextIO

from hotmem.annotations import (
    AnnotationValidationError,
    DerivationValidationError,
    merge_duplicate_annotations,
)
from hotmem.corrections import collect_correction, validate_restored_corrections
from hotmem.db import MemoryDB, MemoryRecord
from hotmem.derivation import collect_derivation, validate_restored_derivations
from hotmem.embed import DEFAULT_EMBEDDER, Embedder, pack_embedding
from hotmem.interchange.canonical import compute_content_hash
from hotmem.interchange.compat import resolve_embedding
from hotmem.interchange.record import normalize_record, validate_record
from hotmem.temporal import (
    TIME_FIELDS,
    normalize_temporal,
    pack_portable_times,
    require_same_temporal,
    temporal_values,
    unpack_portable_times,
)
from hotmem.trace import Timer, get_tracer

__all__ = [
    "HydrateResult",
    "SnapshotResult",
    "add_memory",
    "compute_content_hash",
    "hydrate",
    "snapshot",
    "write_record",
]

_trace = get_tracer("swap")


@dataclass
class HydrateResult:
    loaded: int
    skipped_dupes: int
    invalid: int = 0
    # Embedding disposition per run (issue #78; additive — defaults 0).
    embedding_reused: int = 0
    embedding_rebuilt: int = 0
    embedding_missing: int = 0
    embedding_failed: int = 0
    # Annotation merge disposition (issue #79; additive — defaults 0).
    annotations_merged: int = 0
    annotation_conflicts: int = 0

    def disposition(self) -> dict[str, int]:
        """The per-run embedding + annotation counters, one definition.

        Every hydrate surface (HTTP, MCP, CLI) reports from this dict so
        the field lists cannot drift apart (#78/#79 review).
        """
        return {
            "embedding_reused": self.embedding_reused,
            "embedding_rebuilt": self.embedding_rebuilt,
            "embedding_missing": self.embedding_missing,
            "embedding_failed": self.embedding_failed,
            "annotations_merged": self.annotations_merged,
            "annotation_conflicts": self.annotation_conflicts,
        }


@dataclass
class SnapshotResult:
    exported: int
    path: str


def _swap_format(path: Path) -> str:
    """Return the supported swap format for path, or raise a clear error."""
    suffixes = [suffix.lower() for suffix in path.suffixes]
    if suffixes[-1:] == [".jsonl"]:
        return "jsonl"
    if suffixes[-2:] == [".jsonl", ".gz"]:
        return "jsonl.gz"

    supported = ".jsonl, .jsonl.gz"
    raise ValueError(f"unsupported swap file extension for {path}; supported: {supported}")


@contextmanager
def _open_swap_read(path: Path) -> Iterator[TextIO]:
    swap_format = _swap_format(path)
    if swap_format == "jsonl.gz":
        with gzip.open(path, "rt", encoding="utf-8") as f:
            yield f
    else:
        with open(path, encoding="utf-8") as f:
            yield f


@contextmanager
def _open_swap_write(path: Path) -> Iterator[TextIO]:
    swap_format = _swap_format(path)
    if swap_format == "jsonl.gz":
        with gzip.open(path, "wt", encoding="utf-8", newline="\n") as f:
            yield f
    else:
        with open(path, "w", encoding="utf-8", newline="\n") as f:
            yield f


# Hydration flushes in bounded batches: bounded memory + batched (database-backed)
# dedup instead of loading the entire destination hash set (interchange #67).
HYDRATE_BATCH = 1000


def record_to_memory_record(
    rec: dict,
    blob: bytes,
    *,
    embedding_model: str | None = None,
    embedding_dim: int | None = None,
) -> MemoryRecord:
    """Build a db-ready MemoryRecord from a normalized interchange record.

    Every canonical field survives: namespace, tier, tags, provenance,
    fact_summary, file-backed references, and lifecycle columns that legacy
    writers emit — previously dropped by this path (#67 field preservation).
    Shared with the Snapshot v2 reader (issue #67) so both build rows
    identically. ``embedding_model``/``embedding_dim`` override the record's
    recorded pair when resolve_embedding decided a re-embed (§5: re-embedded
    rows carry the CURRENT model, never the stale recorded one).
    """
    metadata, times = unpack_portable_times(rec["metadata"])
    return MemoryRecord(
        id=rec["id"],
        identifier=rec["identifier"],
        fact_text=rec["fact_text"],
        embedding=blob,
        embedding_dim=embedding_dim if embedding_dim is not None else rec["embedding_dim"],
        embedding_model=embedding_model if embedding_model is not None else rec["embedding_model"],
        source=rec["source"],
        importance=rec["importance"],
        metadata_json=json.dumps(metadata, sort_keys=True),
        content_hash=rec["content_hash"],
        ttl_seconds=rec["ttl_seconds"],
        created_at=rec["created_at"],
        namespace=rec["namespace"],
        tier=rec["tier"],
        memory_type=rec["memory_type"],
        source_uri=rec["source_uri"],
        source_format=rec["source_format"],
        source_checksum=rec["source_checksum"] or "",
        byte_offset=rec["byte_offset"],
        byte_length=rec["byte_length"],
        updated_at=rec["updated_at"],
        snapshot_id=rec["snapshot_id"],
        promotion_state=rec["promotion_state"] or "HOT",
        promotion_candidate=rec["promotion_candidate"] or 0,
        parent_memory=rec["parent_memory"],
        related_memories=json.dumps(rec["related_memories"]),
        tags=json.dumps(rec["tags"]),
        schema_version=rec.get("record_schema_version") or rec["schema_version"],
        fact_summary=rec["fact_summary"],
        provenance_json=(
            json.dumps(rec["provenance"], sort_keys=True) if rec["provenance"] is not None else None
        ),
        **times,
    )


def _flush_batch(
    db: MemoryDB,
    pending: list[dict],
    *,
    intra_batch_dups: list[dict] | None = None,
    counters: dict,
    embedder: Embedder | None = None,
) -> None:
    """Resolve embeddings and insert one bounded batch; update counters in place.

    Database-backed dedup: one chunked SELECT finds destination duplicates
    before any embedding work, then insert_many_ignore handles residual
    races. loaded/skipped plus the four embedding-status counters
    (reused/rebuilt/missing/failed, issue #78) live in ``counters``.
    ``embedder`` owns rebuilds (``None`` = the call-time hash default).
    Annotation-only changes on content-hash duplicates merge in-batch (#79):
    disjoint items combine, conflicts are retained -- never last-write-wins.
    """
    existing = db.batch_existing_record_identities(pending)
    todo = [r for r in pending if db.record_identity_key(r) not in existing]
    db_dups = [r for r in pending if db.record_identity_key(r) in existing]
    counters["skipped"] += len(pending) - len(todo)

    records: list[MemoryRecord] = []
    for rec in todo:
        blob, model, dim, status = resolve_embedding(rec, embedder=embedder)
        counters[f"embedding_{status}"] += 1
        records.append(record_to_memory_record(rec, blob, embedding_model=model, embedding_dim=dim))

    loaded = db.insert_many_ignore(records, _commit=False)
    counters["loaded"] += loaded
    counters["skipped"] += len(records) - loaded

    merge_duplicate_annotations(
        db,
        db_dups + (intra_batch_dups or []),
        counters,
        commit=False,
    )


def hydrate(
    db: MemoryDB,
    swap_path: str | Path,
    *,
    on_progress: Callable[[int], None] | None = None,
    embedder: Embedder | None = None,
    target_namespace: str | None = None,
) -> HydrateResult:
    """Load memories from a swap file into the database.

    Accepts JSONL, JSONL.GZ, or a HotMem SQLite database (.sqlite/.db).
    Deduplicates by ``(namespace, content_hash)`` - skips rows that already
    exist in the same namespace; identical records in another namespace load.
    For SQLite sources, embeddings are reused as-is (fast-path, no recompute).

    Every record goes through the shared interchange normalization (issue
    #67): all v2 fields (namespace, tier, tags, provenance, fact_summary,
    file references) survive the round-trip, embeddings are reused only when
    compatible (issue #78: ``embedder`` owns rebuilds; ``None`` = the hash
    default), and parsing is bounded-batch with database-backed dedup.

    on_progress, if given, is invoked once per parsed line with the byte
    length of that line — enabling byte-based progress reporting without
    coupling swap.py to any UI library.
    """
    swap_path = Path(swap_path)
    if not swap_path.exists():
        _trace.warn("hydrate", "swap file not found", detail={"path": str(swap_path)})
        return HydrateResult(loaded=0, skipped_dupes=0)

    if swap_path.suffix.lower() in (".sqlite", ".db"):
        loaded, skipped = db.import_sqlite(swap_path, target_namespace=target_namespace)
        return HydrateResult(loaded=loaded, skipped_dupes=skipped)

    with Timer() as t:
        counters = {
            "loaded": 0,
            "skipped": 0,
            "invalid": 0,
            "parsed": 0,
            "bytes_read": 0,
            "embedding_reused": 0,
            "embedding_rebuilt": 0,
            "embedding_missing": 0,
            "embedding_failed": 0,
            "annotations_merged": 0,
            "annotation_conflicts": 0,
        }
        corrections = {}
        derivations = {}
        pending: list[dict] = []
        intra_batch_dups: list[dict] = []
        batch_seen: dict[tuple[str, str], dict[str, str]] = {}

        def flush() -> None:
            if pending or intra_batch_dups:
                _flush_batch(
                    db,
                    pending,
                    intra_batch_dups=intra_batch_dups,
                    counters=counters,
                    embedder=embedder,
                )
                pending.clear()
                intra_batch_dups.clear()
                batch_seen.clear()

        try:
            with _open_swap_read(swap_path) as f:
                for line in f:
                    line_bytes_len = len(line.encode())
                    counters["bytes_read"] += line_bytes_len
                    line = line.strip()
                    if not line:
                        if on_progress is not None:
                            on_progress(line_bytes_len)
                        continue
                    record = json.loads(line)
                    counters["parsed"] += 1
                    if on_progress is not None:
                        on_progress(line_bytes_len)

                    if not isinstance(record, dict):
                        counters["invalid"] += 1
                        continue
                    try:
                        rec = normalize_record(record)
                        if target_namespace is not None and not rec.get("namespace"):
                            rec["namespace"] = target_namespace
                    except DerivationValidationError:
                        raise
                    except AnnotationValidationError as err:
                        counters["invalid"] += 1  # malformed envelope: skip record (#79)
                        _trace.debug(
                            "hydrate",
                            "skipping record with malformed annotations",
                            detail={"error": str(err)},
                        )
                        continue
                    collect_correction(corrections, rec)
                    collect_derivation(derivations, rec)
                    if validate_record(rec):
                        if rec["id"] in derivations:
                            raise ValueError("invalid derived record in artifact")
                        if rec["id"] in corrections:
                            raise ValueError("invalid correction record in artifact")
                        counters["invalid"] += 1
                        continue

                    dedup_key = db.record_identity_key(rec)
                    if dedup_key[1] and dedup_key in batch_seen:
                        _, times = unpack_portable_times(rec["metadata"])
                        require_same_temporal(batch_seen[dedup_key], times)
                        counters["skipped"] += 1
                        if isinstance(rec.get("metadata"), dict) and "annotations" in (
                            rec["metadata"] or {}
                        ):
                            intra_batch_dups.append(rec)
                        continue
                    if dedup_key[1]:
                        batch_seen[dedup_key] = unpack_portable_times(rec["metadata"])[1]
                    pending.append(rec)
                    if len(pending) >= HYDRATE_BATCH:
                        flush()
            flush()
            validate_restored_corrections(db, corrections)
            validate_restored_derivations(db, derivations)
            db.commit()
        except (EOFError, OSError) as err:
            db.rollback()
            if _swap_format(swap_path) == "jsonl.gz":
                raise ValueError(f"malformed compressed swap file: {swap_path}") from err
            raise

        except BaseException:
            db.rollback()
            raise

        loaded = counters["loaded"]
        skipped = counters["skipped"]
        invalid = counters["invalid"]

    _trace.info(
        "hydrate",
        f"hydrated {loaded} memories, skipped {skipped} dupes, {invalid} invalid",
        detail={
            "path": str(swap_path),
            "ms": round(t.ms, 2),
            **{k: counters[k] for k in counters},
        },
    )
    return HydrateResult(
        loaded=loaded,
        skipped_dupes=skipped,
        invalid=invalid,
        embedding_reused=counters["embedding_reused"],
        embedding_rebuilt=counters["embedding_rebuilt"],
        embedding_missing=counters["embedding_missing"],
        embedding_failed=counters["embedding_failed"],
        annotations_merged=counters.get("annotations_merged", 0),
        annotation_conflicts=counters.get("annotation_conflicts", 0),
    )


def write_record(f: TextIO, record: dict) -> None:
    """Serialize one swap record to a JSONL file handle.

    Centralizes the swap-record serialization contract (json + default=str +
    trailing newline) so callers (snapshot, import) cannot drift apart.
    """
    f.write(json.dumps(record, default=str) + "\n")


def add_memory(
    db: MemoryDB,
    identifier: str,
    fact: str,
    *,
    source: str = "",
    importance: float = 0.5,
    metadata: dict | None = None,
    ttl_seconds: int | None = None,
    namespace: str = "",
    embedder: Embedder | None = None,
    valid_from: str | None = None,
    valid_until: str | None = None,
    recorded_at: str | None = None,
) -> tuple[str, str]:
    """Insert one memory into the DB using the canonical add contract.

    Centralizes the uuid -> content_hash -> embed -> pack -> insert sequence
    so callers (server, mcp, playground, examples) cannot drift apart.
    Deduplicates on ``(namespace, content_hash)`` (#100) so a repeated call
    in the same namespace preserves the original row id and attribution
    instead of replacing it via ``INSERT OR REPLACE``. ``embedder`` owns the
    write embedding (issue #78; ``None`` = the hash default). Returns
    (memory_id, content_hash).
    """
    import uuid

    times = normalize_temporal(valid_from, valid_until, recorded_at)
    content_hash = compute_content_hash(identifier, fact)
    existing = db.find_by_namespace_and_hash(namespace, content_hash)
    if existing is not None:
        require_same_temporal(existing, times)
        return str(existing["id"]), str(existing["content_hash"])

    active = embedder if embedder is not None else DEFAULT_EMBEDDER
    memory_id = uuid.uuid4().hex
    vec = active.embed(fact)
    blob = pack_embedding(vec)
    db.insert(
        id=memory_id,
        identifier=identifier,
        fact_text=fact,
        embedding=blob,
        embedding_dim=active.descriptor.dimension,
        embedding_model=active.descriptor.key,
        source=source,
        importance=importance,
        metadata_json=json.dumps(metadata or {}, sort_keys=True),
        content_hash=content_hash,
        **times,
        ttl_seconds=ttl_seconds,
        namespace=namespace,
    )
    return memory_id, content_hash


def snapshot(
    db: MemoryDB,
    swap_path: str | Path,
    *,
    include_embeddings: bool = True,
    on_progress: Callable[[int], None] | None = None,
    row_filter: Callable[[dict], bool] | None = None,
    row_transform: Callable[[dict], dict | None] | None = None,
) -> SnapshotResult:
    """Export memories from the database to a JSONL or JSONL.GZ swap file.

    Streams rows in id order (fetchmany batches) so memory stays O(batch)
    for large stores (interchange #67). on_progress, if given, is invoked
    once per exported row with the count of rows written so far (cumulative).
    """
    swap_path = Path(swap_path)

    with Timer() as t:
        exported = 0
        with _open_swap_write(swap_path) as f:
            for row in db.iter_rows(include_embedding=include_embeddings):
                if row_filter is not None and not row_filter(row):
                    continue
                if row_transform is not None:
                    transformed = row_transform(row)
                    if transformed is None:
                        continue
                    row = transformed
                embedding = row.pop("embedding", None)
                if embedding is not None:
                    row["embedding_b64"] = base64.b64encode(embedding).decode("ascii")
                times = temporal_values(row)
                for name in TIME_FIELDS:
                    row.pop(name, None)
                if times:
                    metadata = json.loads(row.get("metadata_json") or "{}")
                    row["metadata_json"] = json.dumps(
                        pack_portable_times(metadata, times), sort_keys=True
                    )
                write_record(f, row)
                exported += 1
                if on_progress is not None:
                    on_progress(exported)

    _trace.info(
        "snapshot",
        f"exported {exported} memories",
        detail={"path": str(swap_path), "ms": round(t.ms, 2)},
    )
    return SnapshotResult(exported=exported, path=str(swap_path))
