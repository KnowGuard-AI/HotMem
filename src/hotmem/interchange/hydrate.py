"""hotmem-interchange-v1 package verification and transactional restore (#69).

Purpose:
     Stage — verify — commit. Verification completes BEFORE any target write:
     required files, sizes, digests (file AND decompressed), record counts,
     schema compatibility, and manifest path confinement. Compressed payloads
     are streamed to a bounded-memory spool while their decompressed digest is
     checked, so the restore is all-or-nothing with O(batch) memory.

     Any failure — verification error, structural corruption mid-stream —
     rolls back and leaves the target byte-identical (contract §7).

Interface:
      PackageError(reason, file, expected, actual)  — structured diagnostics
      verify_package(pkg_dir) -> VerifiedPackage (manifest + readable stream)
      hydrate_package(db, pkg_dir) -> HydrateResult

Deps: hotmem.db, hotmem.embed, hotmem.interchange, hotmem.swap,
      hotmem.snapshot.reader (confinement helper), hotmem.trace.
Extension: package WRITING lives in interchange.package; dispatch surfaces
      in snapshot/__init__ + CLI/API (C13).
"""

from __future__ import annotations

import contextlib
import gzip
import hashlib
import json
import os
import tempfile
import zlib
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from hotmem.annotations import (
    AnnotationValidationError,
    DerivationValidationError,
    merge_duplicate_annotations,
    validate_metadata,
)
from hotmem.corrections import collect_correction, validate_restored_corrections
from hotmem.derivation import collect_derivation, validate_restored_derivations
from hotmem.embed import Embedder
from hotmem.interchange.compat import resolve_embedding
from hotmem.interchange.package import (
    FORMAT_ID,
    MANIFEST_NAME,
    PAYLOAD_GZ,
    PAYLOAD_NAMES,
)
from hotmem.interchange.paths import confined_relpath
from hotmem.interchange.record import normalize_record, validate_record
from hotmem.swap import HYDRATE_BATCH, HydrateResult, record_to_memory_record
from hotmem.temporal import require_same_temporal, unpack_portable_times
from hotmem.trace import Timer, get_tracer

_trace = get_tracer("interchange.hydrate")

_SUPPORTED_SCHEMA = 1
_SPOOL_CHUNK = 64 * 1024


class PackageError(Exception):
    """Structured package verification failure (maps to HTTP 409 diagnostics)."""

    def __init__(
        self,
        reason: str,
        *,
        file: str | None = None,
        expected: str | None = None,
        actual: str | None = None,
        detail: str | None = None,
    ) -> None:
        self.reason = reason
        self.file = file
        self.expected = expected
        self.actual = actual
        self.detail = detail
        super().__init__(
            f"{reason}: {file or 'package'}"
            + (f" (expected {expected}, got {actual})" if expected else "")
        )


@dataclass
class VerifiedPackage:
    """A verified package with a readable payload stream and cleanup duties."""

    dir: Path
    manifest: dict[str, Any]
    payload_name: str
    record_count: int
    _spool: Path | None = field(default=None, repr=False)

    def stream(self) -> Iterator[str]:
        """Yield payload lines from the (possibly spooled) verified stream."""
        source = self._spool if self._spool is not None else self.dir / self.payload_name
        with open(source, encoding="utf-8") as f:
            yield from f

    def cleanup(self) -> None:
        if self._spool is not None:
            with contextlib.suppress(OSError):
                self._spool.unlink()
            self._spool = None


def _load_manifest(pkg: Path) -> dict[str, Any]:
    manifest_path = pkg / MANIFEST_NAME
    if not manifest_path.is_file():
        raise PackageError("missing_manifest", file=str(manifest_path))
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as err:
        raise PackageError("malformed_manifest", file=MANIFEST_NAME) from err
    if not isinstance(manifest, dict):
        raise PackageError("malformed_manifest", file=MANIFEST_NAME)
    if manifest.get("format") != FORMAT_ID:
        raise PackageError(
            "unsupported_format",
            file=MANIFEST_NAME,
            expected=FORMAT_ID,
            actual=str(manifest.get("format")),
        )
    if int(manifest.get("schema_version") or 0) > _SUPPORTED_SCHEMA:
        raise PackageError(
            "unsupported_schema",
            file=MANIFEST_NAME,
            expected=f"schema_version<={_SUPPORTED_SCHEMA}",
            actual=str(manifest.get("schema_version")),
        )
    for key in ("mount_id", "replica_id", "history_id", "state_fingerprint", "replay_cursor"):
        val = manifest.get(key)
        if val is not None and not isinstance(val, str):
            raise PackageError(
                "malformed_manifest",
                file=MANIFEST_NAME,
                expected=f"{key}: string",
                actual=str(val),
            )
    cursor_str = str(manifest.get("replay_cursor") or "")
    if cursor_str:
        from hotmem.events import ReplayCursorError, decode_cursor

        source_block = manifest.get("source") if isinstance(manifest.get("source"), dict) else {}
        if not (
            (manifest.get("mount_id") or source_block.get("mount_id"))
            and (manifest.get("replica_id") or source_block.get("replica_id"))
            and (manifest.get("history_id") or source_block.get("history_id"))
        ):
            raise PackageError(
                "missing_cursor_identity",
                file=MANIFEST_NAME,
                expected="mount_id, replica_id, and history_id alongside replay_cursor",
                actual="missing identity field(s)",
            )
        try:
            decoded = decode_cursor(cursor_str)
        except ReplayCursorError as err:
            raise PackageError(
                "invalid_cursor",
                file=MANIFEST_NAME,
                expected="valid hmc1 replay_cursor",
                actual=cursor_str,
                detail=str(err),
            ) from err
        source_block = manifest.get("source") if isinstance(manifest.get("source"), dict) else {}
        mount_id_str = str(manifest.get("mount_id") or source_block.get("mount_id") or "")
        replica_id_str = str(manifest.get("replica_id") or source_block.get("replica_id") or "")
        history_id_str = str(manifest.get("history_id") or source_block.get("history_id") or "")
        if (
            (mount_id_str and decoded.mount_id != mount_id_str)
            or (replica_id_str and decoded.replica_id != replica_id_str)
            or (history_id_str and decoded.history_id != history_id_str)
        ):
            raise PackageError(
                "cursor_manifest_mismatch",
                file=MANIFEST_NAME,
                expected=f"mount_id={mount_id_str!r}, replica_id={replica_id_str!r}",
                actual=cursor_str,
            )
    return manifest


def _payload_entry(manifest: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    files = manifest.get("files") or {}
    for name in PAYLOAD_NAMES:
        if name in files:
            return name, files[name]
    raise PackageError("missing_payload", file=MANIFEST_NAME, expected=" or ".join(PAYLOAD_NAMES))


def verify_package(pkg_dir: str | Path) -> VerifiedPackage:
    """Verify a package completely; raise PackageError on any failure.

    GZ payloads are decompressed to a spool file during verification so the
    record count and decompressed digest are checked over the same stream the
    restore will read (bounded memory, single decompression pass).
    """
    pkg = Path(pkg_dir)
    if not pkg.is_dir():
        raise PackageError("missing_manifest", file=str(pkg / MANIFEST_NAME))

    manifest = _load_manifest(pkg)
    # Every manifest-listed path is confinement-checked BEFORE any read
    # (contract §9: no absolute paths, no .. traversal, no symlink escapes).
    for rel in manifest.get("files") or {}:
        if not confined_relpath(pkg, rel):
            raise PackageError("path_escape", file=rel)
    payload_name, entry = _payload_entry(manifest)

    payload_path = pkg / payload_name
    if not payload_path.is_file():
        raise PackageError("missing_file", file=payload_name)

    actual_size = payload_path.stat().st_size
    if actual_size != entry.get("size"):
        raise PackageError(
            "size_mismatch",
            file=payload_name,
            expected=str(entry.get("size")),
            actual=str(actual_size),
        )

    spool: Path | None = None
    record_count = 0
    content_hashes: list[str] = []
    fingerprints: list[str] = []

    def _scan_identity_line(line: bytes) -> None:
        from hotmem.interchange.fingerprint import record_fingerprint

        text = line.strip()
        if not text:
            return
        try:
            record = json.loads(text)
        except json.JSONDecodeError as err:
            raise PackageError("malformed_payload", file=payload_name) from err
        if not isinstance(record, dict):
            raise PackageError("malformed_payload", file=payload_name)
        content_hashes.append(str(record.get("content_hash") or ""))
        try:
            normalized = normalize_record(record, default_source="interchange")
            if validate_record(normalized):
                return
            fingerprints.append(record_fingerprint(normalized))
        except AnnotationValidationError:
            return

    try:
        if payload_name == PAYLOAD_GZ:
            expected_decompressed = entry.get("decompressed_sha256")
            if not expected_decompressed:
                raise PackageError("missing_decompressed_digest", file=payload_name)
            decompressed_sha = hashlib.sha256()
            fd, spool_name = tempfile.mkstemp(prefix="hotmem-pkg-", suffix=".jsonl")
            spool = Path(spool_name)
            try:
                with (
                    os.fdopen(fd, "wb") as out,
                    open(payload_path, "rb") as raw,
                    gzip.GzipFile(fileobj=raw, mode="rb") as gz,
                ):
                    while chunk := gz.read(_SPOOL_CHUNK):
                        decompressed_sha.update(chunk)
                        out.write(chunk)
            except (OSError, EOFError, zlib.error) as err:
                raise PackageError(
                    "corrupt_compression", file=payload_name, actual=str(err)
                ) from err
            with open(spool, "rb") as f:
                for line in f:
                    if line.strip():
                        record_count += 1
            if decompressed_sha.hexdigest() != expected_decompressed:
                raise PackageError(
                    "decompressed_digest_mismatch",
                    file=payload_name,
                    expected=expected_decompressed,
                    actual=decompressed_sha.hexdigest(),
                )
            with open(spool, "rb") as f:
                for line in f:
                    _scan_identity_line(line)
        else:
            payload_sha = hashlib.sha256()
            with open(payload_path, "rb") as f:
                for line in f:
                    payload_sha.update(line)
                    if line.strip():
                        record_count += 1
            if payload_sha.hexdigest() != entry.get("sha256"):
                raise PackageError(
                    "digest_mismatch",
                    file=payload_name,
                    expected=str(entry.get("sha256")),
                    actual=payload_sha.hexdigest(),
                )
            with open(payload_path, "rb") as f:
                for line in f:
                    _scan_identity_line(line)

        expected_count = int(manifest.get("record_count") or 0)
        if record_count != expected_count:
            raise PackageError(
                "record_count_mismatch",
                file=payload_name,
                expected=str(expected_count),
                actual=str(record_count),
            )

        # #94: packages carrying a portable replay cursor must have
        # derivation-consistent identity fields. Legacy packages without a
        # cursor keep byte-only verification.
        if str(manifest.get("replay_cursor") or ""):
            from hotmem.interchange.canonical import logical_id
            from hotmem.interchange.fingerprint import state_fingerprint_from_list

            expected_logical = str(manifest.get("logical_id") or "")
            computed_logical = logical_id(content_hashes)
            if expected_logical and computed_logical != expected_logical:
                raise PackageError(
                    "logical_id_mismatch",
                    file=payload_name,
                    expected=expected_logical,
                    actual=computed_logical,
                )
            expected_fp = str(manifest.get("state_fingerprint") or "")
            if expected_fp:
                computed_fp = state_fingerprint_from_list(fingerprints)
                if computed_fp != expected_fp:
                    raise PackageError(
                        "state_fingerprint_mismatch",
                        file=payload_name,
                        expected=expected_fp,
                        actual=computed_fp,
                    )
    except PackageError:
        if spool is not None:
            spool.unlink(missing_ok=True)
        raise
    except OSError as err:
        if spool is not None:
            spool.unlink(missing_ok=True)
        raise PackageError("io_error", file=payload_name, actual=str(err)) from err

    return VerifiedPackage(
        dir=pkg,
        manifest=manifest,
        payload_name=payload_name,
        record_count=record_count,
        _spool=spool,
    )


def _scan_annotation_context(payload_lines) -> tuple[set[str], set[str], bool]:
    """One bounded-memory pass over a payload (#79): collect the explicit
    record ids, the local evidence memory_ids referenced by annotation
    envelopes, and whether any record carries annotations at all.

    Only ids are retained — never records — so the streaming memory bound
    holds; evidence references resolve against the package id set (forward
    references included) plus the ids the target already stores. Records
    without ids mint their uuid at normalize time and can never be
    referenced, so scanning explicit ids is sound.
    """
    package_ids: set[str] = set()
    referenced_ids: set[str] = set()
    has_annotations = False
    for line in payload_lines:
        line = line.strip()
        if not line:
            continue
        record = json.loads(line)  # structural corruption: hard error
        if not isinstance(record, dict):
            continue
        record_id = record.get("id")
        if isinstance(record_id, str) and record_id:
            package_ids.add(record_id)
        metadata = record.get("metadata", record.get("metadata_json"))
        if isinstance(metadata, str):
            try:
                metadata = json.loads(metadata)
            except json.JSONDecodeError:
                continue
        if not (isinstance(metadata, dict) and "annotations" in metadata):
            continue
        has_annotations = True
        namespaces = (metadata.get("annotations") or {}).get("namespaces") or {}
        if not isinstance(namespaces, dict):
            continue
        for items in namespaces.values():
            if not isinstance(items, list):
                continue
            for item in items:
                if not isinstance(item, dict):
                    continue
                evidence = item.get("evidence")
                if not isinstance(evidence, list):
                    continue
                for entry in evidence:
                    if isinstance(entry, dict):
                        memory_id = entry.get("memory_id")
                        if isinstance(memory_id, str) and memory_id:
                            referenced_ids.add(memory_id)
    return package_ids, referenced_ids, has_annotations


def hydrate_package(
    db,
    pkg_dir: str | Path,
    *,
    embedder: Embedder | None = None,
    target_namespace: str | None = None,
) -> HydrateResult:
    """Verify, then restore a package in one transaction (#69).

    All-or-nothing: verification finishes before any write, inserts run in
    bounded batches inside a single transaction, and any error rolls back —
    the target remains byte-identical. Peak memory stays O(batch): records
    stream line by line; the only whole-payload state is the annotation
    context (ids and evidence references), collected in a first pass so
    local evidence resolves against the full package — forward references
    included — plus the ids the target already stores (#79).
    Annotation-less packages validate structurally inline and pay only the
    id-scan pass.

    Compatible stored embeddings are reused; incompatible ones are
    re-embedded under ``embedder`` (issue #78; ``None`` = the hash
    default) from text; records without usable text count invalid
    (contract §5/§7) and are never stored.
    Idempotent: a repeated restore loads zero records.
    """
    pkg_dir = Path(pkg_dir)
    with Timer() as t:
        verified = verify_package(pkg_dir)
        pkg_source = (
            verified.manifest.get("source")
            if isinstance(verified.manifest.get("source"), dict)
            else {}
        )
        pkg_mount_id = str(verified.manifest.get("mount_id") or pkg_source.get("mount_id") or "")
        tgt_ident = db.mount_identity()
        is_empty_store = db.count() == 0 and db.event_log_bounds()["head_seq"] == 0
        # A clean store may receive clone lineage even when it is already bound
        # to the same logical mount (the supported bootstrap-then-hydrate clone
        # workflow). A store bound to a different mount keeps its own identity.
        record_clone = bool(
            is_empty_store
            and pkg_mount_id
            and (not tgt_ident.mount_bound or tgt_ident.mount_id == pkg_mount_id)
        )

        counters = {
            "loaded": 0,
            "skipped": 0,
            "invalid": 0,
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

        package_ids, referenced_ids, has_annotations = _scan_annotation_context(verified.stream())
        known_ids: set[str] | None = None
        if has_annotations:
            # A reference resolves against the package ids or the ids the
            # target already stores -- one chunked existence query for the
            # referenced subset, never a full-store scan.
            known_ids = package_ids | db.fetch_existing_ids(referenced_ids)

        def flush() -> None:
            if not pending and not intra_batch_dups:
                return
            existing = db.batch_existing_record_identities(pending)
            todo = [r for r in pending if db.record_identity_key(r) not in existing]
            db_dups = [r for r in pending if db.record_identity_key(r) in existing]
            counters["skipped"] += len(pending) - len(todo)

            records = []
            for rec in todo:
                blob, model, dim, status = resolve_embedding(rec, embedder=embedder)
                counters[f"embedding_{status}"] += 1
                records.append(
                    record_to_memory_record(rec, blob, embedding_model=model, embedding_dim=dim)
                )
            inserted = db.insert_many_ignore(records, _commit=False)
            counters["loaded"] += inserted
            counters["skipped"] += len(records) - inserted  # residual OR IGNOREs

            merge_duplicate_annotations(
                db,
                db_dups + intra_batch_dups,
                counters,
            )
            pending.clear()
            intra_batch_dups.clear()
            batch_seen.clear()

        try:
            for line in verified.stream():
                line = line.strip()
                if not line:
                    continue
                record = json.loads(line)  # structural corruption: hard error
                if not isinstance(record, dict):
                    counters["invalid"] += 1
                    continue
                try:
                    rec = normalize_record(record, default_source="interchange")
                    if target_namespace is not None and not rec.get("namespace"):
                        rec["namespace"] = target_namespace
                except DerivationValidationError:
                    raise
                except AnnotationValidationError as err:
                    # Malformed known envelope structure: the RECORD is
                    # invalid (#79) — counted and skipped, never a
                    # whole-restore failure.
                    counters["invalid"] += 1
                    _trace.debug(
                        "hydrate_pkg",
                        "skipping record with malformed annotations",
                        detail={"error": str(err)},
                    )
                    continue
                if has_annotations:
                    metadata = rec.get("metadata") or {}
                    if isinstance(metadata, dict) and "annotations" in metadata:
                        try:
                            validate_metadata(metadata, known_ids=known_ids)
                        except AnnotationValidationError as err:
                            counters["invalid"] += 1
                            _trace.debug(
                                "hydrate_pkg",
                                "skipping record with invalid annotations",
                                detail={"id": rec["id"], "error": str(err)},
                            )
                            continue
                collect_correction(corrections, rec)
                collect_derivation(derivations, rec)
                issues = validate_record(rec)
                if issues:
                    if rec["id"] in derivations:
                        raise ValueError("invalid derived record in artifact")
                    if rec["id"] in corrections:
                        raise ValueError("invalid correction record in artifact")
                    counters["invalid"] += 1
                    _trace.debug(
                        "hydrate_pkg",
                        "skipping invalid record",
                        detail={"id": rec["id"], "issues": issues},
                    )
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
            # Authoritative hydration owns the restored ids: stale
            # tombstones/watermarks/checkpoints from an earlier state must
            # not block compaction or replay of the restored base (#98).
            restored_ids = sorted(package_ids)
            db.delete_tombstones(restored_ids, _commit=False)
            db.delete_replay_watermarks(restored_ids, _commit=False)
            db.delete_meta("last_replay_cursor", _commit=False)
            db.set_meta("history_epoch_start_seq", "0", _commit=False)
            if record_clone:
                from hotmem.interchange.fingerprint import state_fingerprint

                # Lineage must describe the state actually loaded (skipped
                # duplicates/invalid records make the manifest fingerprint an
                # unreliable base anchor).
                db.record_clone_lineage(
                    source_mount_id=pkg_mount_id,
                    source_replica_id=str(
                        verified.manifest.get("replica_id") or pkg_source.get("replica_id") or ""
                    ),
                    source_history_id=str(
                        verified.manifest.get("history_id") or pkg_source.get("history_id") or ""
                    ),
                    base_snapshot_id=str(verified.manifest.get("logical_id") or ""),
                    base_state_fingerprint=state_fingerprint(db.all_rows()),
                    base_cursor=str(verified.manifest.get("replay_cursor") or ""),
                    adopt_mount_id=(target_namespace is None),
                    _commit=False,
                )
            db.commit()
        except Exception:
            db.rollback()
            raise
        finally:
            verified.cleanup()

    loaded = counters["loaded"]
    skipped = counters["skipped"]
    invalid = counters["invalid"]
    _trace.info(
        "hydrate_pkg",
        f"restored {loaded} records, skipped {skipped} dupes, {invalid} invalid",
        detail={
            "path": str(pkg_dir),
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
        annotations_merged=counters["annotations_merged"],
        annotation_conflicts=counters["annotation_conflicts"],
    )
