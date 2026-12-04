"""HotMem snapshot v2 writer — directory layout with manifest + jsonl + attachments.

Purpose:
     Export a MemoryDB to a portable, replayable directory: manifest.json
     (authoritative, checksummed), memories.jsonl (sorted, base64 embeddings),
     metadata.json (informational), and an opt-in attachments/ dir that copies
     small file-backed byte ranges (large data stays referenced, not copied).

     Deterministic for identical input: memories sorted by id, manifest written
     with sort_keys=True, snapshot_id derived from sorted content_hashes, and
     metadata.json excluded from the overall checksum.

Interface:
     write_snapshot_v2(db, out_dir, *, copy_attachments=False, base_dir=None,
                       attach_threshold=ATTACH_THRESHOLD) -> SnapshotResult

Deps: hotmem.db, hotmem.snapshot.format, hotmem.storage.local, hotmem.trace
Extension: add encryption, remote sync, or attachment policies here.
"""

from __future__ import annotations

import base64
import contextlib
import hashlib
import json
import os
import socket
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from hotmem import __version__
from hotmem.db import MemoryDB
from hotmem.snapshot.format import (
    ATTACH_THRESHOLD,
    SNAPSHOT_ID_ALGORITHM,
    SNAPSHOT_ID_VERSION,
    AttachmentEntry,
    FileEntry,
    FileReference,
    Manifest,
    MetadataInfo,
    compute_overall,
    compute_semantic_snapshot_id_from_digests,
    semantic_record_digest,
    sha256_bytes,
    sha256_file,
)
from hotmem.storage.local import LocalFilesystemAdapter
from hotmem.temporal import pack_portable_times, temporal_values
from hotmem.trace import Timer, get_tracer

_trace = get_tracer("snapshot.writer")

MANIFEST_NAME = "manifest.json"
MEMORIES_NAME = "memories.jsonl"
METADATA_NAME = "metadata.json"
ATTACHMENTS_DIR = "attachments"


@dataclass
class SnapshotResult:
    exported: int
    path: str


def _parse_json_field(value: str | None) -> Any:
    """Decode a JSON column defensively; return None on failure/None."""
    if value is None:
        return None
    try:
        return json.loads(value)
    except (json.JSONDecodeError, TypeError):
        return None


def _row_to_record(row: dict[str, Any]) -> dict[str, Any]:
    """Convert a DB row (all_rows) to a v2 memories.jsonl record.

    Embeddings are base64-encoded so the jsonl is text-portable and can be
    rehydrated without re-embedding (stored-embedding variant, #25).

    The full canonical field set is emitted (issues #67, #99): ttl_seconds,
    namespace, tier, tags, updated_at, snapshot_id, parent_memory, and
    related_memories round-trip intact.
    """
    embedding_blob: bytes | None = row.get("embedding")
    embedding_b64 = base64.b64encode(embedding_blob).decode() if embedding_blob else None
    record: dict[str, Any] = {
        "schema_version": 2,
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
        "metadata": _parse_json_field(row["metadata_json"]),
        "content_hash": row["content_hash"],
        "ttl_seconds": row["ttl_seconds"],
        "namespace": row["namespace"],
        "tier": row["tier"],
        "tags": _parse_json_field(row["tags"]) or [],
        "related_memories": _parse_json_field(row.get("related_memories")) or [],
        "parent_memory": row.get("parent_memory"),
        "source_uri": row["source_uri"],
        "byte_offset": row["byte_offset"],
        "byte_length": row["byte_length"],
        "source_checksum": row["source_checksum"],
        "source_format": row["source_format"],
        "provenance": _parse_json_field(row["provenance_json"]),
        "created_at": row["created_at"],
        "updated_at": row.get("updated_at"),
        "snapshot_id": row.get("snapshot_id"),
        "promotion_state": row["promotion_state"],
        "promotion_candidate": row["promotion_candidate"],
    }
    times = temporal_values(row)
    if times:
        record["metadata"] = pack_portable_times(record["metadata"] or {}, times)
    if row.get("schema_version") is not None and int(row["schema_version"]) != 2:
        record["record_schema_version"] = int(row["schema_version"])
    return record


def write_snapshot_v2(
    db: MemoryDB,
    out_dir: str | Path,
    *,
    copy_attachments: bool = False,
    base_dir: str | Path | None = None,
    attach_threshold: int = ATTACH_THRESHOLD,
    row_filter: Any | None = None,
    row_transform: Any | None = None,
    redact_host_paths: bool = False,
    export_scope: dict[str, Any] | None = None,
    tombstones: list[dict[str, Any]] | None = None,
) -> SnapshotResult:
    """Write the full v2 snapshot directory.

    Args:
        db: source MemoryDB.
        out_dir: destination directory (created if absent; overwritten if present).
        copy_attachments: when True, copy small file-backed byte ranges into
            ``attachments/`` and rewrite their references with ``attachment://``.
            Large ranges (>= ``attach_threshold`` bytes) stay referenced. On any
            read error the original URI is kept (the snapshot never fails over a copy).
        base_dir: base directory for resolving relative source URIs when copying
            attachments. Defaults to the parent of the DB path.
        attach_threshold: max byte length to copy as an attachment.

    Returns:
        SnapshotResult with the exported count and directory path.
    """
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    attachments_dir = out_dir / ATTACHMENTS_DIR
    if copy_attachments:
        attachments_dir.mkdir(parents=True, exist_ok=True)

    adapter = LocalFilesystemAdapter() if copy_attachments else None

    with Timer() as t:
        # Streaming export (interchange #67): rows stream in id order
        # (fetchmany batches) and the payload digest is computed while
        # writing — one pass, O(batch) memory.
        from hotmem.annotations import AnnotationValidationError
        from hotmem.events import ReplayCursorError, issue_replay_cursor
        from hotmem.interchange.fingerprint import (
            record_fingerprint,
            state_fingerprint_from_list,
        )

        record_semantic_digests: list[str] = []
        record_fingerprints: list[str] = []
        file_references: list[FileReference] = []
        copied: dict[str, str] = {}  # attachment filename -> memory_id (for trace)
        inline_count = 0
        file_backed_count = 0
        memory_count = 0
        payload_bytes = 0
        payload_hasher = hashlib.sha256()

        memories_path = out_dir / MEMORIES_NAME
        with open(memories_path, "wb") as f:
            for row in db.iter_rows(include_embedding=True):
                if row_filter is not None and not row_filter(row):
                    continue
                orig_source_uri = str(row.get("source_uri") or "")
                if row_transform is not None:
                    transformed = row_transform(row)
                    if transformed is None:
                        continue
                    row = transformed
                rec = _row_to_record(row)
                memory_count += 1
                # Only annotation-invalid rows are excluded from the state
                # fingerprint (they are still exported and counted); other
                # failures must surface instead of silently weakening identity.
                with contextlib.suppress(AnnotationValidationError):
                    record_fingerprints.append(record_fingerprint(rec))

                if rec["memory_type"] == "file":
                    file_backed_count += 1
                    if rec["source_uri"] or orig_source_uri:
                        ref = FileReference(
                            memory_id=rec["id"],
                            source_uri=rec["source_uri"] or "",
                            byte_offset=rec["byte_offset"] or 0,
                            byte_length=rec["byte_length"] or 0,
                            source_format=rec["source_format"],
                            source_checksum=rec["source_checksum"],
                            attachment=None,
                        )
                        if (
                            copy_attachments
                            and adapter is not None
                            and 0 < ref.byte_length < attach_threshold
                        ):
                            att_name = _copy_attachment(
                                adapter,
                                ref,
                                attachments_dir,
                                base_dir,
                                source_uri_override=orig_source_uri or None,
                            )
                            if att_name is not None:
                                ref.attachment = att_name
                                copied[att_name] = ref.memory_id
                        if ref.source_uri or ref.attachment:
                            file_references.append(ref)
                else:
                    inline_count += 1

                record_semantic_digests.append(
                    semantic_record_digest(rec, default_source="snapshot")
                )

                line = json.dumps(rec, sort_keys=True, default=str) + "\n"
                encoded = line.encode("utf-8")
                payload_hasher.update(encoded)
                payload_bytes += len(encoded)
                f.write(encoded)

        # Write metadata.json (informational only — NOT included in checksums
        # so wall-clock timestamps/host don't break manifest determinism).
        meta = MetadataInfo(
            hotmem_version=__version__,
            created_at=_utc_now_iso(),
            host="" if redact_host_paths else socket.gethostname(),
            db_path="" if redact_host_paths else str(db.db_path),
            counts={"inline": inline_count, "file": file_backed_count, "total": memory_count},
        )
        metadata_path = out_dir / METADATA_NAME
        meta_dict = meta.to_dict()
        if export_scope is not None:
            meta_dict["scope"] = export_scope
        metadata_path.write_text(
            json.dumps(meta_dict, sort_keys=True, indent=2) + "\n",
            encoding="utf-8",
            newline="\n",
        )

        # Per-file checksums for manifest (metadata.json excluded for
        # determinism — it carries created_at/host which vary per run).
        per_file: dict[str, FileEntry] = {
            MEMORIES_NAME: FileEntry(size=payload_bytes, sha256=payload_hasher.hexdigest()),
        }
        tombstone_path = out_dir / "tombstones.jsonl"
        if tombstones:
            payload = "".join(json.dumps(row, sort_keys=True) + "\n" for row in tombstones)
            tombstone_path.write_bytes(payload.encode("utf-8"))
            per_file[tombstone_path.name] = FileEntry(
                size=tombstone_path.stat().st_size, sha256=sha256_file(tombstone_path)
            )
        else:
            tombstone_path.unlink(missing_ok=True)
        # List attachment files in deterministic (sorted) order.
        attachment_entries: list[AttachmentEntry] = []
        if attachments_dir.exists():
            for att in sorted(attachments_dir.iterdir()):
                if att.is_file():
                    rel = f"{ATTACHMENTS_DIR}/{att.name}"
                    att_sha = sha256_file(att)
                    att_size = os.path.getsize(att)
                    per_file[rel] = FileEntry(size=att_size, sha256=att_sha)
                    # Find the source_uri for this attachment from file_references.
                    att_ref = next((r for r in file_references if r.attachment == att.name), None)
                    attachment_entries.append(
                        AttachmentEntry(
                            name=att.name,
                            source_uri=att_ref.source_uri if att_ref else "",
                            size=att_size,
                            sha256=att_sha,
                        )
                    )

        overall = compute_overall({name: e.sha256 for name, e in per_file.items()})
        snapshot_id = compute_semantic_snapshot_id_from_digests(
            record_semantic_digests,
            file_backed_references=file_references,
            scope=export_scope,
        )
        ident = db.mount_identity()
        state_fp = state_fingerprint_from_list(record_fingerprints)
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
            # Fully trimmed history has no replayable anchor; export records
            # without a cursor rather than an unusable one (#94).
            cursor_token = ""

        manifest = Manifest(
            snapshot_id=snapshot_id,
            snapshot_id_version=SNAPSHOT_ID_VERSION,
            snapshot_id_algorithm=SNAPSHOT_ID_ALGORITHM,
            created_at=_utc_now_iso(),
            hotmem_version=__version__,
            memory_count=memory_count,
            file_backed_count=file_backed_count,
            inline_count=inline_count,
            files=per_file,
            overall_sha256=overall,
            file_backed_references=file_references,
            attachments=attachment_entries,
            scope=export_scope,
            mount_id=ident.mount_id,
            replica_id=ident.replica_id,
            history_id=ident.history_id,
            state_fingerprint=state_fp,
            replay_cursor=cursor_token,
        )

        # Write manifest.json with stable key ordering.
        manifest_path = out_dir / MANIFEST_NAME
        manifest_path.write_text(
            json.dumps(manifest.to_dict(), sort_keys=True, indent=2) + "\n",
            encoding="utf-8",
            newline="\n",
        )

    _trace.info(
        "snapshot_v2",
        f"exported {memory_count} memories to {out_dir}",
        detail={
            "path": str(out_dir),
            "manifest": str(manifest_path),
            "inline": inline_count,
            "file_backed": file_backed_count,
            "attachments_copied": len(copied),
            "snapshot_id": snapshot_id[:12],
            "ms": round(t.ms, 2),
        },
    )
    return SnapshotResult(exported=memory_count, path=str(out_dir))


def _copy_attachment(
    adapter: LocalFilesystemAdapter,
    ref: FileReference,
    attachments_dir: Path,
    base_dir: str | Path | None = None,
    *,
    source_uri_override: str | None = None,
) -> str | None:
    """Copy a small byte range into attachments/; return the filename or None on error.

    The attachment filename is the SHA-256 of the byte range (content-addressed,
    stable across runs). On any read/IO error, truncation, or checksum mismatch,
    the original URI is kept and the snapshot continues (references, not
    duplicates -- never write a truncated or checksum-mismatched attachment).
    """
    # Resolve relative URIs against base_dir before passing to the adapter.
    uri = source_uri_override or ref.source_uri
    if base_dir is not None and "://" not in uri and not Path(uri).is_absolute():
        uri = str(Path(base_dir) / uri)
    data: bytes | None = None
    try:
        data = adapter.read_range(uri, ref.byte_offset, ref.byte_length)
    except (FileNotFoundError, OSError, ValueError) as err:
        if base_dir is not None and ref.source_checksum:
            candidate = Path(base_dir) / "attachments" / str(ref.source_checksum)
            if candidate.is_file():
                try:
                    data = candidate.read_bytes()
                except OSError:
                    data = None
        if data is None:
            _trace.warn(
                "attachment",
                "skipped attachment copy; keeping original URI",
                detail={
                    "source_uri": ref.source_uri,
                    "memory_id": ref.memory_id,
                    "err": str(err),
                },
            )
            return None
    if len(data) != ref.byte_length:
        _trace.warn(
            "attachment",
            "skipped truncated attachment copy; keeping original URI",
            detail={
                "source_uri": ref.source_uri,
                "memory_id": ref.memory_id,
                "expected": ref.byte_length,
                "actual": len(data),
            },
        )
        return None
    name = sha256_bytes(data)
    if ref.source_checksum and name != ref.source_checksum:
        _trace.warn(
            "attachment",
            "skipped checksum-mismatched attachment copy; keeping original URI",
            detail={
                "source_uri": ref.source_uri,
                "memory_id": ref.memory_id,
                "expected": ref.source_checksum,
                "actual": name,
            },
        )
        return None
    (attachments_dir / name).write_bytes(data)
    return name


def _utc_now_iso() -> str:
    """Current UTC time as an ISO-8601 string (stdlib only, avoids datetime import churn)."""
    import datetime as _dt

    return _dt.datetime.now(_dt.UTC).isoformat()
