"""Explicit forward relationships. No inference, reverse index or persistent cache."""

import hashlib
import json
import random
import secrets
import time
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from hotmem.annotations import validate_annotations
from hotmem.db import MemoryDB
from hotmem.events import update_memory_record
from hotmem.interchange.fingerprint import lineage_record_fingerprint
from hotmem.memory import checked_memory_id
from hotmem.policy import CallerContext, PolicyError
from hotmem.search import search_memories

RELATIONS = ("parent", "related", "explicit_annotation")


class SeedRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    version: Literal[1] = 1
    seed_id: str | None = Field(None, max_length=256)
    query: str | None = Field(None, max_length=4096)
    namespace: str | None = Field(None, max_length=256)
    include_archived: bool = False

    @model_validator(mode="after")
    def check_seed(self):
        if (self.seed_id is None) == (self.query is None) or (
            self.query is not None and not self.query.strip()
        ):
            raise ValueError("provide exactly one seed_id or nonblank query")
        if self.seed_id is not None:
            checked_memory_id(self.seed_id)
        return self


class WalkRequest(SeedRequest):
    mode: Literal["random"] = "random"
    random_seed: int | None = Field(None, ge=-(2**63), lt=2**63)
    max_steps: int = Field(12, ge=0, le=64)
    max_nodes: int = Field(16, ge=1, le=65)
    max_edges: int = Field(32, ge=1, le=256)
    max_bytes: int = Field(65536, ge=1024, le=262144)
    max_ms: int = Field(250, ge=1, le=2000)
    include_summaries: bool = True
    relation_types: list[Literal["parent", "related", "explicit_annotation"]] = Field(
        default_factory=lambda: list(RELATIONS), min_length=1, max_length=3
    )


def set_links(
    db: MemoryDB,
    memory_id: str,
    *,
    expected: str,
    parent_memory: str = "",
    related_memories: list[str] | None = None,
) -> str:
    """Replace links on a trusted embedded connection; return the new CAS token."""
    related = [] if related_memories is None else related_memories
    if not isinstance(related, list) or len(related) > 64 or not isinstance(parent_memory, str):
        raise ValueError("expected one parent and up to 64 related IDs")
    ids = [memory_id, *([parent_memory] if parent_memory else []), *related]
    for value in ids:
        checked_memory_id(value)
    if len(set(ids)) != len(ids):
        raise ValueError("self or duplicate relationship")
    # Lock before checking both the source pre-image and target scope.
    db._conn.execute("BEGIN IMMEDIATE")
    try:
        rows = list(db.walk_rows(ids))
        if len(rows) != len(ids) or len({r["namespace"] for r in rows}) != 1:
            raise ValueError("relationship endpoint unavailable in namespace")
        if lineage_record_fingerprint(db.get_memory(memory_id)) != expected:
            raise ValueError("stale relationship precondition")
        update_memory_record(
            db,
            memory_id,
            parent_memory=parent_memory,
            related_memories=related,
            reason="set_links",
            _commit=False,
        )
        token = lineage_record_fingerprint(db.get_memory(memory_id))
        db.commit()
        return token
    except BaseException:
        db.rollback()
        raise


def _references(row, metadata, types):
    if "parent" in types and row.get("parent_memory"):
        yield "parent", "parent_memory", row["parent_memory"], {}
    if "related" in types:
        related = json.loads(row.get("related_memories") or "[]")
        if not isinstance(related, list):
            raise ValueError("malformed related list")
        for target in related:
            yield "related", "related_memories", target, {}
    if "explicit_annotation" in types and "annotations" in metadata:
        envelope = metadata["annotations"]
        validate_annotations(envelope)
        for item in (envelope.get("namespaces") or {}).get("org.hotmem.relationships", []):
            source = "okf" if item.get("producer") == "okf" else "metadata.annotations"
            yield "explicit_annotation", source, item.get("target_memory_id"), item


def _encoded(value):
    return json.dumps(
        value, ensure_ascii=False, separators=(",", ":"), allow_nan=False, sort_keys=True
    ).encode()


def memory_walk(
    db: MemoryDB,
    request: WalkRequest,
    *,
    ctx: CallerContext | None = None,
    search=None,
    embedder=None,
    reranker=None,
) -> dict:
    """Run on a single read snapshot. Only direct embedded callers omit context."""
    start = time.monotonic()
    seed = request.random_seed if request.random_seed is not None else secrets.randbits(53)
    rng = random.Random(seed)
    scope = request.namespace
    if ctx:
        ctx.require_operation("read")
        if ctx.namespace is not None:
            if scope not in (None, ctx.namespace):
                raise PolicyError(403, "namespace_denied", "namespace outside caller scope")
            scope = ctx.namespace
    path, edges, unresolved = [], [], []
    visited = set()
    used = {"steps": 0, "nodes": 0, "edges": 0, "bytes": 0, "ms": 0}
    result = {
        "version": 1,
        "random_seed": seed,
        "seed_id": None,
        "seed_ids": [],
        "path": path,
        "edges": edges,
        "unresolved": unresolved,
        "used": used,
        "trust": "untrusted",
    }

    def finish(reason):
        result.update(termination=reason, truncated=reason.startswith("max_"))
        used.update(
            nodes=len(path), steps=len(edges), ms=round((time.monotonic() - start) * 1000, 3)
        )
        result["state_fingerprint"] = (
            hashlib.sha256(_encoded([path, edges])).hexdigest() if path else None
        )
        # Include the length field itself; only its decimal width can change.
        while used["bytes"] != (size := len(_encoded(result))):
            used["bytes"] = size
        if size > request.max_bytes:
            if unresolved:
                unresolved.clear()
            elif edges:
                path.pop()
                edges.pop()
            else:
                path.clear()
                result.update(seed_id=None, seed_ids=[])
            return finish("max_bytes")
        return result

    def expired():
        return time.monotonic() - start >= request.max_ms / 1000

    def visible(ids):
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
                    continue  # never expose the ID in a policy error
            if row:
                yield row

    with db.read_snapshot():
        root = request.seed_id
        if request.query:
            options = dict(query=request.query, namespace=scope, top_k=1, result_format="preview")
            if ctx:
                try:
                    hits = search(ctx, **options)["memories"]
                except PolicyError:
                    raise PolicyError(403, "walk_denied", "search disclosure blocked") from None
            else:
                hits = search_memories(db, embedder=embedder, reranker=reranker, **options)
            if not hits:
                return finish("max_ms" if expired() else "no_results")
            root = hits[0]["memory_id"]
        row = next(visible([root]), None)
        if not row:
            return finish("max_ms" if expired() else "seed_unavailable")
        scope = row["namespace"]
        result.update(seed_id=root, seed_ids=[root])
        payload_bytes = 0
        incoming = None
        while True:
            if expired():
                return finish("max_ms")
            mid = row["id"]
            try:
                meta = json.loads(row["metadata_json"] or "{}")
                if not isinstance(meta, dict):
                    raise ValueError
                node = {
                    "id": mid,
                    "namespace": scope,
                    "trust": "untrusted",
                    "source": row["source"],
                    "classification": meta.get("classification"),
                    "provenance": json.loads(row["provenance_json"] or "null"),
                }
                if request.include_summaries:
                    node["summary"] = (row["fact_summary"] or row["fact_text"] or "")[:256]
                payload_bytes += len(_encoded([node, incoming]))
            except (ValueError, RecursionError):
                unresolved.append({"reason": "malformed_record"})
                return finish("dead_end")
            if payload_bytes > request.max_bytes:
                return finish("max_bytes")
            if incoming:
                edges.append(incoming)
            path.append(node)
            visited.add(mid)
            if len(edges) >= request.max_steps:
                return finish("max_steps")
            if len(path) >= request.max_nodes:
                return finish("max_nodes")
            candidates = {}
            cycle = False

            def diagnose(reason, source_id=mid):
                unresolved.append({"from": source_id, "reason": reason})

            try:
                for kind, source, target, item in _references(row, meta, request.relation_types):
                    if used["edges"] >= request.max_edges:
                        return finish("max_edges")
                    used["edges"] += 1
                    if source == "okf" and target is None:
                        diagnose("unresolved_okf")
                        continue
                    try:
                        checked_memory_id(target)
                    except ValueError:
                        diagnose("malformed_target")
                        continue
                    if target in visited:
                        cycle = True
                        diagnose("self_link" if target == mid else "cycle")
                    elif target in candidates:
                        diagnose(
                            "duplicate"
                            if candidates[target] == (kind, source, item)
                            else "conflict"
                        )
                    else:
                        candidates[target] = (kind, source, item)
            except (ValueError, RecursionError) as exc:
                diagnose("conflict" if "duplicate" in str(exc) else "malformed_relationships")
            if expired():
                return finish("max_ms")
            # Keep one neighbour, independent of SQLite's row order.
            order = list(candidates)
            rng.shuffle(order)
            ranks = {key: i for i, key in enumerate(order)}
            chosen = None
            seen = set()
            for neighbour in visible(order):
                key = neighbour["id"]
                seen.add(key)
                if chosen is None or ranks[key] < ranks[chosen["id"]]:
                    chosen = neighbour
            if expired():
                return finish("max_ms")
            for _ in candidates.keys() - seen:
                diagnose("unavailable")
            if not chosen:
                return finish("cycle" if cycle else "dead_end")
            row = chosen
            kind, source, item = candidates[row["id"]]
            evidence = item.get("evidence") or []
            if ctx and ctx.policy_enforced:
                evidence = [
                    {"memory_id": e["memory_id"]}
                    for e in evidence
                    if isinstance(e, dict) and e.get("memory_id") in (mid, row["id"])
                ]
                if evidence != (item.get("evidence") or []):
                    diagnose("evidence_omitted")
            incoming = {
                "from": mid,
                "to": row["id"],
                "source": source,
                "relation_type": kind,
                "confidence": item.get("confidence"),
                "evidence": evidence,
            }
