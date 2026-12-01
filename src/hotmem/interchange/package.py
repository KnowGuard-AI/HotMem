"""hotmem-interchange-v1 package writer — manifest, canonical payload, atomic publish.

Purpose:
     The company-brain clone package (#69, contract §6): a directory holding
     a versioned manifest plus a deterministic JSONL (or JSONL.GZ) payload
     with the full canonical record set. Publishes atomically — readers never
     observe a half-written package.

     Logical identity is content-derived: logical_id is the SHA-256 over the
     sorted content_hash list (interchange §3) — equal for equivalent DBs
     regardless of compression, record order, or export time. Gzip bytes are
     transport: written with mtime=0 and verified via the decompressed
     digest (interchange §4).

Interface:
      row_to_record(row) -> dict        (DB row → canonical interchange record)
      write_package(db, out_dir, gz=False) -> PackageResult
      FORMAT_ID / MANIFEST_NAME / PAYLOAD_NAMES

Deps: hotmem.db, hotmem.embed, hotmem.interchange.canonical.
Extension: hydrate/verify live in interchange.hydrate; dispatch surfaces in
      snapshot/__init__ and the CLI/API (C13).
"""

from __future__ import annotations

import base64
import contextlib
import gzip
import hashlib
import json
import os
import shutil
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from hotmem.db import MemoryDB
from hotmem.embed import EMBEDDING_DIM, EMBEDDING_MODEL
from hotmem.fsutil import atomic_publish, fsync_dir
from hotmem.interchange.canonical import canonical_line, logical_id, sha256_file
from hotmem.temporal import pack_portable_times, temporal_values
from hotmem.trace import get_tracer

_trace = get_tracer("interchange.package")

FORMAT_ID = "hotmem-interchange-v1"
MANIFEST_NAME = "manifest.json"
PAYLOAD_PLAIN = "memories.jsonl"
PAYLOAD_GZ = "memories.jsonl.gz"
PAYLOAD_NAMES = (PAYLOAD_PLAIN, PAYLOAD_GZ)


@dataclass
class PackageResult:
    exported: int
    path: str
    logical_id: str


def row_to_record(row: dict[str, Any]) -> dict[str, Any]:
    """Convert a DB row (all_rows/iter_rows) to a canonical interchange record.

    The full field set round-trips: ttl, namespace, tier, tags, provenance,
    file-backed references, plus the stored embedding (reused on hydration
    only when compatible — §5). Serialization is canonical at write time.
    """
    embedding_blob = row.get("embedding")
    embedding_b64 = base64.b64encode(embedding_blob).decode() if embedding_blob else None
    record: dict[str, Any] = {
        "schema_version": 1,
        "id": row["id"],
        "identifier": row["identifier"],
        "memory_type": row["memory_type"],
        "fact_text": row["fact_text"],
        "fact_summary": row["fact_summary"],
        "embedding": embedding_b64,
        "embedding_dim": row["embedding_dim"],
        "embedding_model": row["embedding_model"],
        "source": row["source"],
        "importance": row["importance"],
        "metadata": _parse_json(row.get("metadata_json")),
        "content_hash": row["content_hash"],
        "ttl_seconds": row["ttl_seconds"],
        "namespace": row["namespace"],
        "tier": row["tier"],
        "tags": _parse_json(row.get("tags")) or [],
        "source_uri": row["source_uri"],
        "byte_offset": row["byte_offset"],
        "byte_length": row["byte_length"],
        "source_checksum": row["source_checksum"],
        "source_format": row["source_format"],
        "provenance": _parse_json(row.get("provenance_json")),
        "created_at": row["created_at"],
        "updated_at": row.get("updated_at"),
        "snapshot_id": row.get("snapshot_id"),
        "parent_memory": row.get("parent_memory") or None,
        "related_memories": _parse_json(row.get("related_memories")) or [],
        # Promotion state is canonical access state (it changes retrieval
        # behavior — archived memories are excluded by default) and must
        # round-trip through clones and deltas (#73 amendment to §1.2).
        "promotion_state": row["promotion_state"],
        "promotion_candidate": row["promotion_candidate"],
    }
    # The interchange record/format version stays 1 (§1); the row's own
    # schema version round-trips in a separate field so #99 fidelity does not
    # leak into the interchange manifest's schema_version.
    times = temporal_values(row)
    if times:
        record["metadata"] = pack_portable_times(record["metadata"] or {}, times)
    if row.get("schema_version") and int(row["schema_version"]) != 1:
        record["record_schema_version"] = int(row["schema_version"])
    return {k: v for k, v in record.items() if v is not None}


def _parse_json(value: str | None) -> Any:
    if not value:
        return None
    try:
        return json.loads(value)
    except (json.JSONDecodeError, TypeError):
        return None


def _write_payload(
    db: MemoryDB,
    sink,
    hasher,
    *,
    row_filter: Any | None = None,
    row_transform: Any | None = None,
) -> tuple[int, list[str], set[tuple[str, int]], list[str]]:
    """Stream canonical records to ``sink``, hashing payload bytes.

    Returns (record_count, content_hashes, embedding_spaces, record_fingerprints)
    where ``embedding_spaces`` is the set of distinct (model, dim) pairs carried
    by rows that actually hold an embedding -- the manifest's honest
    description of which space the payload's vectors belong to (#78;
    previously the block claimed the hash default even for semantic
    stores). Memory stays O(row) -- rows are fetched in id order with
    fetchmany batches and written one line at a time (interchange
    #67/#69 streaming requirement).
    """
    from hotmem.annotations import AnnotationValidationError
    from hotmem.interchange.fingerprint import record_fingerprint

    content_hashes: list[str] = []
    record_fingerprints: list[str] = []
    embedding_spaces: set[tuple[str, int]] = set()
    count = 0
    for row in db.iter_rows():
        if row_filter is not None and not row_filter(row):
            continue
        if row_transform is not None:
            transformed = row_transform(row)
            if transformed is None:
                continue
            row = transformed
        rec = row_to_record(row)
        data = canonical_line(rec).encode()
        hasher.update(data)
        sink.write(data)
        content_hashes.append(row["content_hash"] or "")
        # Only annotation-invalid rows are excluded from the state fingerprint
        # (they are still exported and counted). Unexpected failures surface.
        with contextlib.suppress(AnnotationValidationError):
            record_fingerprints.append(record_fingerprint(rec))
        if row.get("embedding"):
            # Legacy rows may carry a blob with an empty model string -- the
            # documented convention maps that to the hash default (compat.py
            # section 5.1), so the manifest applies the same mapping.
            model = str(row.get("embedding_model") or "") or EMBEDDING_MODEL
            embedding_spaces.add((model, int(row.get("embedding_dim") or EMBEDDING_DIM)))
        count += 1
    return count, content_hashes, embedding_spaces, record_fingerprints


def _embedding_manifest_block(spaces: set[tuple[str, int]]) -> dict[str, Any]:
    """Describe the payload's embedding space in the manifest (informational).

    Uniform stores record their descriptor key + dimension; a mixed-space
    store records ``"mixed"``/0 because no single key can describe it (the
    per-record ``embedding_model``/``embedding_dim`` fields stay
    authoritative); a store with no embedded rows keeps the hash default.
    Hash-only packages produce byte-identical manifests to previous
    versions.
    """
    if len(spaces) == 1:
        model, dim = next(iter(spaces))
        return {"model": model, "dim": dim}
    if not spaces:
        return {"model": EMBEDDING_MODEL, "dim": EMBEDDING_DIM}
    return {"model": "mixed", "dim": 0}


def write_package(
    db: MemoryDB,
    out_dir: str | Path,
    *,
    gz: bool = False,
    row_filter: Any | None = None,
    row_transform: Any | None = None,
    export_scope: dict[str, Any] | None = None,
) -> PackageResult:
    """Write a hotmem-interchange-v1 package atomically (#69).

    Streams rows (ORDER BY id, fetchmany batches), serializes canonically,
    hashes while writing, and publishes via staging-dir + atomic rename.
    With ``gz=True`` the payload is gzip-compressed (mtime=0, level 9) and
    the manifest records the decompressed digest — verification never
    depends on zlib byte stability (contract §4).
    """
    final = Path(out_dir).resolve()
    final.parent.mkdir(parents=True, exist_ok=True)
    staging = final.with_name(f".{final.name}.tmp-{os.getpid()}-{uuid.uuid4().hex[:8]}")
    if staging.exists():
        shutil.rmtree(staging)
    staging.mkdir(parents=True)

    payload_name = PAYLOAD_GZ if gz else PAYLOAD_PLAIN
    hasher = hashlib.sha256()

    try:
        from hotmem.events import ReplayCursorError, issue_replay_cursor
        from hotmem.interchange.fingerprint import state_fingerprint_from_list

        payload_path = staging / payload_name
        with open(payload_path, "wb") as raw_file:
            if gz:
                # filename="" (no embedded name), mtime=0 -> byte-stable transport.
                with gzip.GzipFile(
                    filename="", mode="wb", compresslevel=9, fileobj=raw_file, mtime=0
                ) as gz_file:
                    record_count, content_hashes, spaces, record_fps = _write_payload(
                        db, gz_file, hasher, row_filter=row_filter, row_transform=row_transform
                    )
            else:
                record_count, content_hashes, spaces, record_fps = _write_payload(
                    db, raw_file, hasher, row_filter=row_filter, row_transform=row_transform
                )
            raw_file.flush()
            os.fsync(raw_file.fileno())

        payload_entry: dict[str, Any] = {
            "size": payload_path.stat().st_size,
            "sha256": sha256_file(payload_path),
        }
        if gz:
            payload_entry["decompressed_sha256"] = hasher.hexdigest()

        lid = logical_id(content_hashes)
        ident = db.mount_identity()
        state_fp = state_fingerprint_from_list(record_fps)
        scope_candidate = export_scope.get("namespace") if isinstance(export_scope, dict) else None
        scope_ns = (
            scope_candidate.strip()
            if isinstance(scope_candidate, str) and scope_candidate.strip()
            else None
        )
        try:
            cursor_token = issue_replay_cursor(
                db,
                position="head",
                namespace=scope_ns,
            ).encode()
        except ReplayCursorError:
            # Fully trimmed history has no replayable anchor (#94).
            cursor_token = ""

        manifest = {
            "format": FORMAT_ID,
            "schema_version": 1,
            "record_count": record_count,
            "logical_id": lid,
            "files": {payload_name: payload_entry},
            "source": {
                "kind": "hotmem-dump",
                "mount_id": ident.mount_id,
                "replica_id": ident.replica_id,
                "history_id": ident.history_id,
            },
            "mount_id": ident.mount_id,
            "replica_id": ident.replica_id,
            "history_id": ident.history_id,
            "state_fingerprint": state_fp,
            "replay_cursor": cursor_token,
            "embedding": _embedding_manifest_block(spaces),
            "created_at": datetime.now(UTC).isoformat(),
            "hotmem_version": _hotmem_version(),
        }
        if export_scope is not None:
            manifest["scope"] = export_scope
        manifest_path = staging / MANIFEST_NAME
        with open(manifest_path, "w", encoding="utf-8", newline="\n") as f:
            f.write(json.dumps(manifest, sort_keys=True, indent=2) + "\n")
            f.flush()
            os.fsync(f.fileno())

        fsync_dir(staging)
        atomic_publish(staging, final)
    except Exception:
        shutil.rmtree(staging, ignore_errors=True)
        raise

    _trace.info(
        "package",
        f"published {record_count} records to {final}",
        detail={"path": str(final), "gz": gz, "logical_id": manifest["logical_id"][:12]},
    )
    return PackageResult(exported=record_count, path=str(final), logical_id=manifest["logical_id"])


def _hotmem_version() -> str:
    from importlib.metadata import PackageNotFoundError, version

    try:
        return version("hotmem")
    except PackageNotFoundError:  # pragma: no cover - dev environments
        return "0.0.0.dev0"
