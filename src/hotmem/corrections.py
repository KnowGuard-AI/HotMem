"""Portable supersession edges for immutable claim versions (#143) and views (#166).

A correction writes a new claim version whose metadata names the version it
supersedes. Retrieval has two explicit views:

- ``current`` (default): a version is current unless a successor the caller
  can see supersedes it. Superseded claims are not presented as current.
- ``history``: every version, each annotated with ``current`` and the
  visible ``supersedes`` / ``superseded_by`` lineage.

Visibility is the only input to lineage: a successor the caller cannot see
never suppresses its predecessor, and a link to a version the caller cannot
see is never shown, so results and diagnostics do not reveal hidden rows.
Correction is distinct from deletion: deleting a successor makes its
predecessor current again.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from hotmem.temporal import normalize_temporal, normalize_timestamp, temporal_values

CORRECTION_KEY = "hotmem.correction.v1"
VIEWS = ("current", "history")


class CorrectionConflictError(ValueError):
    """The supplied version ID is already bound to another write."""


def resolve_view(view: str | None = None, correction_view: bool | None = None) -> str:
    """Return the effective view; ``correction_view`` is the deprecated alias."""
    if view is not None and view not in VIEWS:
        raise ValueError(f"view must be one of {', '.join(VIEWS)}")
    if correction_view is not None:
        implied = "current" if correction_view else "history"
        if view is not None and view != implied:
            raise ValueError("view conflicts with correction_view")
        return implied
    return view or "current"


@dataclass(frozen=True)
class Lineage:
    """Visible correction lineage for one read (built by :func:`build_lineage`)."""

    view: str
    suppressed: frozenset[str] = frozenset()
    supersedes: dict[str, str] = field(default_factory=dict)
    superseded_by: dict[str, list[str]] = field(default_factory=dict)
    lineage_id_transform: Callable[[str], str | None] | None = None

    def admits(self, row_id: str) -> bool:
        return self.view == "history" or row_id not in self.suppressed

    def annotate(self, item: dict[str, Any], row_id: str) -> dict[str, Any]:
        item["current"] = row_id not in self.suppressed
        prior = self._disclosed_id(self.supersedes.get(row_id))
        if prior is not None:
            item["supersedes"] = prior
        successors = {
            disclosed
            for successor in self.superseded_by.get(row_id, ())
            if (disclosed := self._disclosed_id(successor)) is not None
        }
        if successors:
            item["superseded_by"] = sorted(successors)
        return item

    def _disclosed_id(self, row_id: str | None) -> str | None:
        if row_id is not None and self.lineage_id_transform is not None:
            return self.lineage_id_transform(row_id)
        return row_id

    def disclosed_metadata(self, row_id: str, metadata: dict[str, Any]) -> dict[str, Any]:
        """Expose the metadata edge only when its predecessor ID is disclosable."""
        if CORRECTION_KEY not in metadata:
            return metadata
        prior = self.supersedes.get(row_id)
        disclosed = self._disclosed_id(prior)
        if disclosed is None:
            return {k: v for k, v in metadata.items() if k != CORRECTION_KEY}
        if disclosed != prior:
            return {**metadata, CORRECTION_KEY: {"supersedes": disclosed}}
        return metadata  # Keep any redaction already applied to the metadata.

    def disclosed_metadata_json(self, row_id: str, raw: Any) -> Any:
        if not isinstance(raw, str):
            return raw
        try:
            metadata = json.loads(raw)
        except ValueError:
            return raw
        if not isinstance(metadata, dict):
            return raw
        stripped = self.disclosed_metadata(row_id, metadata)
        return raw if stripped is metadata else json.dumps(stripped)


def build_lineage(
    db,
    *,
    view: str = "current",
    known_as_of: str | None = None,
    identifier: str | None = None,
    include_archived: bool = True,
    visible: Callable[[dict[str, Any]], bool] | None = None,
    lineage_id_transform: Callable[[str], str | None] | None = None,
) -> Lineage:
    """Resolve visible supersession edges before business validity applies.

    Only correction-bearing rows are read, so a store without corrections
    pays for one metadata scan inside SQLite and nothing else. A successor
    edge counts only when both endpoints are live, inside ``known_as_of``,
    and match the archived policy of the read. The successor must pass
    ``visible`` to suppress the predecessor; both must pass to show the link.
    """
    suppressed: set[str] = set()
    edges: list[tuple[dict[str, Any], str]] = []
    for row in db.correction_successors(
        known_as_of=known_as_of, identifier=identifier, include_archived=include_archived
    ):
        if visible is not None and not visible(row):
            continue
        try:
            prior = stored_predecessor(row)
        except ValueError:
            continue
        if prior is None:
            continue
        edges.append((row, prior))
    supersedes: dict[str, str] = {}
    superseded_by: dict[str, list[str]] = {}
    if edges:
        cutoff = normalize_timestamp(known_as_of, "known_as_of")
        priors = db.get_memories([prior for _, prior in edges], include_liveness=True)
        for row, prior in edges:
            prior_row = priors.get(prior)
            prior_recorded = prior_row.get("recorded_at") if prior_row else None
            if (
                prior_row is None
                or not prior_row["ttl_live"]
                or (not include_archived and prior_row["promotion_state"] == "ARCHIVED")
                or (cutoff is not None and (prior_recorded is None or prior_recorded > cutoff))
            ):
                continue
            try:
                validate_edge(prior_row, row)
            except ValueError:
                continue
            suppressed.add(prior)
            if visible is not None and not visible(prior_row):
                continue
            supersedes[row["id"]] = prior
            superseded_by.setdefault(prior, []).append(row["id"])
    return Lineage(
        view=view,
        suppressed=frozenset(suppressed),
        supersedes=supersedes,
        superseded_by=superseded_by,
        lineage_id_transform=lineage_id_transform,
    )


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


def stored_predecessor(record: dict[str, Any]) -> str | None:
    metadata = json.loads(record["metadata_json"] or "{}")
    return predecessor(metadata) if isinstance(metadata, dict) else None


def validate_edge(prior: dict | None, version: dict) -> None:
    if prior is None or prior["id"] == version["id"]:
        raise ValueError("correction requires an existing predecessor")
    if (prior["namespace"], prior["identifier"]) != (version["namespace"], version["identifier"]):
        raise ValueError("correction predecessor must match namespace and identifier")
    recorded = version.get("recorded_at")
    prior_recorded = prior.get("recorded_at")
    if not recorded or (prior_recorded and recorded <= prior_recorded):
        raise ValueError("correction recorded_at must follow its predecessor")


def scoped_correction_version_id(version_id: str, namespace: str, caller_id: str) -> str:
    """Derive a stable storage ID from a scoped caller idempotency key.

    Memory IDs are globally unique, so storing an untrusted caller's proposed
    correction ID directly lets the caller test for IDs in other scopes. The
    derived ID keeps retries stable while separating callers and namespaces.
    """
    identity = json.dumps(
        [namespace, caller_id, version_id], ensure_ascii=False, separators=(",", ":")
    )
    digest = hashlib.sha256(("hotmem-scoped-correction-v1:" + identity).encode("utf-8"))
    return "hmcv1_" + digest.hexdigest()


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
            or stored_predecessor(version) != prior_id
        ):
            raise ValueError("restored correction identity does not match artifact")
        prior = db.get_memory(prior_id)
        if prior is None and (tombstone := db.get_tombstone(prior_id)) is not None:
            # Tombstones retain identity, not the predecessor's recorded clock.
            prior = {**tombstone, "id": prior_id}
        validate_edge(prior, version)
