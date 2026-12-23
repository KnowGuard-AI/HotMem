"""Deterministic, ephemeral breadth-first views of explicit relationships."""

import hashlib
import json
import time
from collections import OrderedDict
from copy import deepcopy
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

from pydantic import Field

from hotmem.annotations import validate_annotations
from hotmem.db import MemoryDB
from hotmem.events import update_memory_record
from hotmem.interchange.fingerprint import lineage_record_fingerprint
from hotmem.memory import checked_memory_id
from hotmem.policy import CallerContext, PolicyError
from hotmem.provenance import ProvenanceError, verify_bytes
from hotmem.search import search_memories
from hotmem.storage.local import LocalFilesystemAdapter, _to_path
from hotmem.walk import RELATIONS, SeedRequest, _encoded, _references


class MapRequest(SeedRequest):
    mode: Literal["deep"] = "deep"
    max_seeds: int = Field(3, ge=1, le=8)
    max_depth: int = Field(4, ge=0, le=16)
    max_nodes: int = Field(250, ge=1, le=500)
    max_edges: int = Field(500, ge=1, le=1000)
    max_bytes: int = Field(524288, ge=1024, le=2097152)
    max_ms: int = Field(1000, ge=1, le=5000)
    max_hydrate_bytes: int = Field(65536, ge=0, le=1048576)
    include_incoming: Literal[False] = False
    verify_provenance: bool = False
    hydrate_content: bool = False
    relation_types: list[Literal["parent", "related", "explicit_annotation", "source_link"]] = (
        Field(default_factory=lambda: [*RELATIONS, "source_link"], min_length=1, max_length=4)
    )


def retain_map_reference(
    db: MemoryDB,
    memory_id: str,
    *,
    expected: str,
    producer: str,
    confidence: float,
    state_fingerprint: str,
):
    """Trusted local opt-in: retain attribution, never the discovered graph."""
    checked_memory_id(memory_id)
    if (
        not producer.strip()
        or isinstance(confidence, bool)
        or not 0 <= confidence <= 1
        or len(state_fingerprint) != 64
        or any(c not in "0123456789abcdef" for c in state_fingerprint)
    ):
        raise ValueError("invalid map attribution")
    db._conn.execute("BEGIN IMMEDIATE")
    try:
        row = db.get_memory(memory_id)
        if not row or lineage_record_fingerprint(row) != expected:
            raise ValueError("stale map retention precondition")
        metadata = json.loads(row["metadata_json"] or "{}")
        envelope = metadata.setdefault("annotations", {"schema_version": 1})
        items = envelope.setdefault("namespaces", {}).setdefault("org.hotmem.map-references", [])
        items.append(
            dict(
                id=state_fingerprint,
                source_state_fingerprint=state_fingerprint,
                producer=producer,
                confidence=confidence,
                recorded_at=datetime.now(UTC).isoformat(),
            )
        )
        validate_annotations(envelope)
        update_memory_record(
            db, memory_id, metadata=metadata, reason="retain_map_reference", _commit=False
        )
        db.commit()
    except BaseException:
        db.rollback()
        raise


def _materialize(row, request, used, ctx, base):
    """One confined range, never a remote adapter or an implicit whole-file read."""
    is_file = row["memory_type"] == "file"
    if not is_file and not request.hydrate_content:
        return {"verification": "inline"}, None
    left = request.max_hydrate_bytes - used["hydrate_bytes"]
    try:
        if is_file:
            length = row["byte_length"]
            uri = row["source_uri"] or ""
            if not uri or not isinstance(length, int) or length <= 0:
                return {}, "invalid_range"
            if length > left:
                return {}, "max_hydrate_bytes"
            if "://" in uri and not uri.startswith("file://") or uri.startswith(("//", "\\\\")):
                return {}, "nonlocal_source"
            root = Path(base).resolve()
            local = _to_path(uri)
            if str(local).startswith(("//", "\\\\")):
                return {}, "nonlocal_source"
            path = (root / local).resolve()
            if not path.is_relative_to(root):
                return {}, "outside_mount"
            if not path.is_file():
                return {}, "missing_file"
            data = LocalFilesystemAdapter().read_range(str(path), row["byte_offset"] or 0, length)
            used["hydrate_bytes"] += len(data)
            if len(data) != length:
                return {}, "truncated"
            if not row["source_checksum"]:
                return {}, "missing_checksum"
            verify_bytes(row["id"], data, row["source_checksum"])
        else:
            data = (row["fact_text"] or "").encode()
            if len(data) > left:
                return {}, "max_hydrate_bytes"
            used["hydrate_bytes"] += len(data)
        out = {"verification": "verified" if is_file else "inline"}
        if request.hydrate_content:
            content = data.decode("utf-8")
            if ctx and is_file:
                disclosed = ctx.apply_disclosure_to_row({**row, "fact_text": content})
                if not disclosed:
                    return out, "content_withheld"
                content = disclosed["fact_text"]
            out["content"] = content
        return out, None
    except ProvenanceError as exc:
        return {}, exc.reason
    except UnicodeDecodeError:
        return {"verification": "verified"}, "non_text_content"
    except (PolicyError, OSError, ValueError, OverflowError, RuntimeError):
        return {}, "content_unavailable"


def _adjacency(db, row, meta, used):
    # Never reuse authorization or files. Key only the already-disclosed projection;
    # hydrate/delta/replace all invalidate a changed ID on its next read.
    material = _encoded([row["parent_memory"], row["related_memories"], meta.get("annotations")])
    key = hashlib.sha256(material).digest()
    cache = getattr(db, "_map_cache", None)
    if cache is None:
        db._map_cache = cache = OrderedDict()
    mid = row["id"]
    old = cache.pop(mid, None)
    if old and old[0] == key:
        used["cache_hits"] += 1
        cache[mid] = old
        return deepcopy(old[1]) if old[2] else old[1]
    used["cache_misses"] += 1
    refs = []
    error = None
    try:
        for ref in _references(row, meta, RELATIONS):
            refs.append(ref)
            if len(refs) > 1000:
                error = "oversized_adjacency"
                break
    except (ValueError, RecursionError) as exc:
        error = "conflict" if "duplicate" in str(exc) else "malformed_relationships"
    if len(material) <= 16384:
        # Mutable producer data returned to embedded callers must not alias the cache.
        annotated = "annotations" in meta
        cache[mid] = (key, (deepcopy(refs) if annotated else refs, error), annotated)
        if len(cache) > 128:
            cache.popitem(last=False)
    return refs, error


def memory_map(
    db: MemoryDB,
    request: MapRequest,
    *,
    ctx: CallerContext | None = None,
    search=None,
    embedder=None,
    reranker=None,
    base_dir=None,
) -> dict:
    start = time.monotonic()
    scope = request.namespace
    if ctx:
        ctx.require_operation("read")
        if ctx.namespace is not None:
            if scope not in (None, ctx.namespace):
                raise PolicyError(403, "namespace_denied", "namespace outside caller scope")
            scope = ctx.namespace
    restricted = bool(ctx and ctx.policy_enforced)
    seeds, nodes, edges, unresolved, omitted = [], [], [], [], []
    used = dict(
        depth=0, nodes=0, edges=0, bytes=0, ms=0, hydrate_bytes=0, cache_hits=0, cache_misses=0
    )
    result = dict(
        version=1,
        trust="untrusted",
        seed_ids=seeds,
        nodes=nodes,
        edges=edges,
        unresolved=unresolved,
        omitted=omitted,
        used=used,
    )
    paths = {}
    extras = []
    reason = "exhausted"
    remaining = request.max_bytes - 512

    def expired():
        return time.monotonic() - start >= request.max_ms / 1000

    def append(items, value):
        nonlocal remaining, reason
        remaining -= len(_encoded(value)) + 1
        if remaining < 0:
            reason = "max_bytes"
            return False
        items.append(value)
        return True

    def fetch(ids):
        rows = {}
        for row in db.walk_rows(ids, include_archived=request.include_archived):
            if expired():
                break
            if scope is not None and row["namespace"] != scope:
                continue
            if ctx:
                if not ctx.can_access_row(row):
                    continue
                try:
                    row = ctx.apply_disclosure_to_row(row)
                except PolicyError:
                    continue
            if row:
                rows[row["id"]] = row
        return rows

    with db.read_snapshot():
        roots = [request.seed_id]
        if request.query:
            options = dict(
                query=request.query,
                namespace=scope,
                top_k=request.max_seeds,
                result_format="preview",
            )
            try:
                hits = (
                    search(ctx, **options)["memories"]
                    if ctx
                    else search_memories(db, embedder=embedder, reranker=reranker, **options)
                )
            except PolicyError:
                raise PolicyError(403, "map_denied", "search disclosure blocked") from None
            roots = list(dict.fromkeys(h["memory_id"] for h in hits))
        # Each pending entry carries its own edge, even for an already seen ID.
        pending = [(None, mid, None) for mid in roots]
        while pending and reason == "exhausted":
            following = []
            seen_edges = set()
            # Bound the transient row batch independently of the output budget.
            for offset in range(0, len(pending), 64):
                batch = pending[offset : offset + 64]
                rows = fetch(list(dict.fromkeys(mid for _, mid, _ in batch if mid not in paths)))
                for source, mid, edge in batch:
                    if expired():
                        reason = "max_ms"
                    if reason != "exhausted":
                        break
                    if mid in paths:
                        edge["visit"] = "cycle" if mid in paths[source] else "repeat"
                        append(edges, edge)
                        continue
                    row = rows.get(mid)
                    if not row or (scope is not None and row["namespace"] != scope):
                        append(omitted, {"from": source, "reason": "unavailable"})
                        continue
                    if len(nodes) >= request.max_nodes:
                        reason = "max_nodes"
                        break
                    try:
                        meta = json.loads(row["metadata_json"] or "{}")
                        if not isinstance(meta, dict):
                            raise ValueError
                        provenance = json.loads(row["provenance_json"] or "null")
                        refs, error = _adjacency(db, row, meta, used)
                        _encoded(provenance)
                    except (ValueError, RecursionError):
                        append(unresolved, {"from": source, "reason": "malformed_record"})
                        continue
                    scope = row["namespace"]
                    path = [*paths.get(source, []), mid]
                    node = {
                        k: row[k]
                        for k in (
                            "id",
                            "identifier",
                            "namespace",
                            "created_at",
                            "valid_from",
                            "valid_until",
                            "recorded_at",
                            "memory_type",
                            "source",
                            "source_checksum",
                        )
                    }
                    node.update(
                        path=path,
                        trust="untrusted",
                        summary=(row["fact_summary"] or row["fact_text"] or "")[:256],
                        availability="external" if row["memory_type"] == "file" else "inline",
                        classification=meta.get("classification"),
                        authority=meta.get("authority"),
                        provenance=provenance,
                    )
                    if error:
                        append(unresolved, {"from": mid, "reason": error})
                    elif "annotations" in meta:
                        if restricted:
                            append(omitted, {"from": mid, "reason": "opaque_annotations_withheld"})
                        else:
                            node["annotations"] = meta["annotations"]
                    if edge:
                        edge["visit"] = "first"
                    cost = len(_encoded(edge if edge else mid)) + 1
                    remaining -= cost
                    if not append(nodes, node):
                        break
                    paths[mid] = path
                    if edge:
                        edges.append(edge)
                    else:
                        seeds.append(mid)
                    used["depth"] = len(path) - 1
                    if request.verify_provenance or request.hydrate_content:
                        extra, problem = _materialize(
                            row, request, used, ctx, base_dir or Path(db.db_path).parent
                        )
                        extras.append((node, extra))
                        if problem:
                            append(omitted, {"from": mid, "reason": problem})
                    for kind, field, target, item in refs:
                        if field == "okf":
                            kind = "source_link"
                        if kind not in request.relation_types:
                            continue
                        if len(path) > request.max_depth:
                            append(omitted, {"from": mid, "reason": "max_depth"})
                            break
                        if used["edges"] >= request.max_edges:
                            append(omitted, {"from": mid, "reason": "max_edges"})
                            break
                        used["edges"] += 1
                        try:
                            checked_memory_id(target)
                        except ValueError:
                            append(
                                unresolved,
                                {
                                    "from": mid,
                                    "reason": "unresolved_source"
                                    if field == "okf"
                                    else "malformed_target",
                                },
                            )
                            continue
                        identity = (mid, target, field, item.get("id"))
                        if identity in seen_edges:
                            append(unresolved, {"from": mid, "reason": "duplicate"})
                            continue
                        seen_edges.add(identity)
                        ref = {
                            "from": mid,
                            "to": target,
                            "relation_type": kind,
                            "source": field,
                            "confidence": item.get("confidence"),
                            "evidence": [],
                        }
                        if item:
                            ref["annotation_namespace"] = "org.hotmem.relationships"
                            for key in (
                                "id",
                                "producer",
                                "producer_version",
                                "relation_type",
                                "valid_from",
                                "valid_until",
                                "recorded_at",
                            ):
                                if key in item and (not restricted or key != "id"):
                                    ref["external_type" if key == "relation_type" else key] = item[
                                        key
                                    ]
                            ref["evidence"] = item.get("evidence") or []
                        following.append((mid, target, ref))
                if reason != "exhausted":
                    break
            pending = following
        evidence_ids = list(
            dict.fromkeys(
                e["memory_id"]
                for edge in edges
                for e in edge["evidence"]
                if isinstance(e, dict)
                and isinstance(e.get("memory_id"), str)
                and e["memory_id"] not in paths
            )
        )
        available = set(paths)
        if not expired():
            for i in range(0, min(len(evidence_ids), request.max_edges), 64):
                available.update(fetch(evidence_ids[i : i + 64]))
        for edge in edges:
            keep = []
            for e in edge["evidence"]:
                local = e.get("memory_id") if isinstance(e, dict) else None
                if local is not None and (not isinstance(local, str) or local not in available):
                    append(unresolved, {"from": edge["from"], "reason": "dangling_evidence"})
                elif not restricted:
                    keep.append(e)
                elif local:
                    keep.append({"memory_id": local})
                else:
                    append(omitted, {"from": edge["from"], "reason": "external_evidence_withheld"})
            edge["evidence"] = keep
    # Prefer the graph to optional content. Preserve diagnostics on a tight response.
    for node, extra in extras:
        cost = len(_encoded(extra))
        if cost > remaining:
            append(omitted, {"from": node["id"], "reason": "max_bytes"})
            break
        remaining -= cost
        node.update(extra)
    if expired() and reason == "exhausted":
        reason = "max_ms"
    if reason == "exhausted":
        reason = next((d["reason"] for d in omitted if d["reason"].startswith("max_")), reason)
    if not seeds and reason == "exhausted":
        reason = "no_results" if not roots else "seed_unavailable"
    used.update(nodes=len(nodes), ms=round(1000 * (time.monotonic() - start), 3))
    result.update(
        termination=reason,
        truncated=reason.startswith("max_"),
        complete=reason == "exhausted" and not omitted and not unresolved,
        state_fingerprint=hashlib.sha256(
            _encoded(
                [
                    seeds,
                    [
                        {k: v for k, v in n.items() if k not in ("content", "verification")}
                        for n in nodes
                    ],
                    edges,
                ]
            )
        ).hexdigest()
        if seeds
        else None,
    )
    while used["bytes"] != (size := len(_encoded(result))):
        used["bytes"] = size
    return result
