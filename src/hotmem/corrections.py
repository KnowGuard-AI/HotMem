"""Portable supersession edges for immutable claim versions."""

from __future__ import annotations

import hashlib
import json
from typing import Any

from hotmem.temporal import normalize_temporal, temporal_values

CORRECTION_KEY = "hotmem.correction.v1"


class CorrectionConflictError(ValueError):
    """The supplied version ID is already bound to another write."""


def assert_correction_metadata_is_managed(metadata: dict[str, Any]) -> None:
    if CORRECTION_KEY in metadata:
        raise ValueError("use the correction operation to write supersession relationships")


def predecessor(metadata: dict[str, Any]) -> str | None:
    if CORRECTION_KEY not in metadata:
        return None
    edge = metadata[CORRECTION_KEY]
    if (
        not isinstance(edge, dict)
        or set(edge) != {"supersedes"}
        or not isinstance(edge["supersedes"], str)
        or not edge["supersedes"].strip()
    ):
        raise ValueError("invalid correction link")
    return edge["supersedes"]


def validate_edge(prior: dict | None, version: dict) -> None:
    if prior is None or prior["id"] == version["id"]:
        raise ValueError("correction requires an existing predecessor")
    if (prior["namespace"], prior["identifier"]) != (version["namespace"], version["identifier"]):
        raise ValueError("correction predecessor must match namespace and identifier")
    recorded = version.get("recorded_at")
    prior_recorded = prior.get("recorded_at")
    if not recorded or (prior_recorded and recorded <= prior_recorded):
        raise ValueError("correction recorded_at must follow its predecessor")


def correction_content_hash(
    version_id: str, supersedes: str, identifier: str, fact: str, times: dict[str, str]
) -> str:
    identity = [version_id, supersedes, identifier, fact, times]
    return hashlib.sha256(
        ("hotmem-correction-v1:" + json.dumps(identity, sort_keys=True)).encode()
    ).hexdigest()


def write_correction(
    db,
    *,
    version_id: str,
    supersedes: str,
    namespace: str,
    identifier: str,
    fact: str,
    recorded_at: str,
    valid_from: str | None = None,
    valid_until: str | None = None,
    source: str = "",
    provenance_json: str | None = None,
    embedding: bytes = b"",
    embedding_dim: int | None = None,
    embedding_model: str = "",
) -> dict:
    """Write within the caller's transaction, using the supplied version ID for retries."""
    if not version_id.strip() or not fact.strip():
        raise ValueError("correction requires a version ID and fact")
    prior = db.get_memory(supersedes)
    times = normalize_temporal(valid_from, valid_until, recorded_at)
    if prior and valid_from is None and valid_until is None:
        times.update({k: v for k, v in temporal_values(prior).items() if k != "recorded_at"})
    version = {"id": version_id, "identifier": identifier, "namespace": namespace, **times}
    validate_edge(prior, version)
    metadata = {CORRECTION_KEY: {"supersedes": supersedes}}
    digest = correction_content_hash(version_id, supersedes, identifier, fact, times)
    existing = db.get_memory(version_id)
    if existing is not None:
        if existing["namespace"] != namespace or existing["content_hash"] != digest:
            raise CorrectionConflictError(
                "correction version ID already exists with different content"
            )
        return existing
    db.insert(
        **version,
        fact_text=fact,
        source=source,
        provenance_json=provenance_json,
        embedding=embedding,
        embedding_dim=embedding_dim,
        embedding_model=embedding_model,
        metadata_json=json.dumps(metadata),
        content_hash=digest,
        _commit=False,
    )
    return db.get_memory(version_id)


def collect_correction(records: dict, record: dict) -> None:
    """Track only correction identities while streaming a portable artifact."""
    prior = predecessor(record["metadata"])
    if prior is None:
        return
    version_id = record["id"]
    details = (prior, record["content_hash"], record["namespace"])
    if records.setdefault(version_id, details) != details:
        raise ValueError("conflicting correction versions in artifact")


def validate_restored_corrections(db, records: dict) -> None:
    """Check links once the entire artifact is staged, before committing it."""
    for version_id, (prior_id, digest, namespace) in records.items():
        version = db.get_memory(version_id)
        if (
            version is None
            or version["content_hash"] != digest
            or version["namespace"] != namespace
            or predecessor(json.loads(version["metadata_json"])) != prior_id
        ):
            raise ValueError("restored correction identity does not match artifact")
        validate_edge(db.get_memory(prior_id), version)
