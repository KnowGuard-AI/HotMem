"""Portable, producer-supplied references for derived memories."""

from __future__ import annotations

import json
import re
from typing import Any

from hotmem.temporal import normalize_timestamp

DERIVATION_KEY = "hotmem.derivation.v1"
MAX_SOURCES = 64
_MAX_TEXT_LENGTH = 1024
_SHA256 = re.compile(r"[0-9a-f]{64}")


def _text_fields(value: Any, required: set[str], optional: set[str], path: str) -> None:
    if (
        not isinstance(value, dict)
        or not required <= value.keys()
        or value.keys() - (required | optional)
    ):
        raise ValueError(f"{path} has missing or unknown fields")
    for field, text in value.items():
        if not isinstance(text, str) or not text.strip() or len(text) > _MAX_TEXT_LENGTH:
            raise ValueError(f"{path}.{field} must be a non-empty bounded string")


def validate_derivation(metadata: dict[str, Any]) -> None:
    if DERIVATION_KEY not in metadata:
        return
    value = metadata[DERIVATION_KEY]
    if not isinstance(value, dict):
        raise ValueError("derivation must be an object")
    required = {"sources", "operation", "recorded_at"}
    optional = {"operation_version", "model_id", "review"}
    if not required <= value.keys() or value.keys() - (required | optional):
        raise ValueError("derivation has missing or unknown fields")
    _text_fields(
        {k: v for k, v in value.items() if k not in {"sources", "review"}},
        {"operation", "recorded_at"},
        {"operation_version", "model_id"},
        "derivation",
    )
    normalize_timestamp(value["recorded_at"], "derivation.recorded_at")
    sources = value["sources"]
    if not isinstance(sources, list) or not 1 <= len(sources) <= MAX_SOURCES:
        raise ValueError(f"derivation.sources must contain 1 to {MAX_SOURCES} references")
    for source in sources:
        _text_fields(source, {"memory_id"}, {"revision", "content_hash"}, "derivation.sources")
        if "content_hash" in source and not _SHA256.fullmatch(source["content_hash"]):
            raise ValueError("derivation.sources.content_hash must be a lowercase SHA-256 digest")
    if "review" in value:
        _text_fields(value["review"], {"reference"}, {"status"}, "derivation.review")


def matches_derivation(stored: dict, incoming: dict) -> bool:
    """An omitted envelope leaves existing provenance unchanged."""
    if DERIVATION_KEY not in incoming:
        return True
    metadata = json.loads(stored["metadata_json"] or "{}")
    return isinstance(metadata, dict) and metadata.get(DERIVATION_KEY) == incoming[DERIVATION_KEY]


def collect_derivation(records: dict, record: dict) -> None:
    """Track asserted lineage through hydration, including deduplicated rows."""
    metadata = record["metadata"]
    if DERIVATION_KEY not in metadata:
        return
    identity = (record["namespace"], record["content_hash"], metadata[DERIVATION_KEY])
    if records.setdefault(record["id"], identity) != identity:
        raise ValueError("conflicting derivation for the same record in artifact")


def validate_restored_derivations(db, records: dict) -> None:
    """A successful restore must retain every supplied derivation envelope."""
    for memory_id, (namespace, content_hash, envelope) in records.items():
        row = db.get_memory(memory_id)
        if (
            row is None
            or row["namespace"] != namespace
            or row["content_hash"] != content_hash
            or not matches_derivation(row, {DERIVATION_KEY: envelope})
        ):
            raise ValueError("restored memory has different derivation identity or metadata")
