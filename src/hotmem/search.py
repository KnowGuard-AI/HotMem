"""HotMem search — hybrid ranking with typed, untrusted result items.

Purpose:
     Given a query, embed it, retrieve candidates from the DB, apply hybrid scoring
     (cosine + FTS5 BM25 + importance), and return typed memory items. Recalled
     text is untrusted data (#164): every item says so (``trust: "untrusted"``)
     and carries its memory ID, source and provenance; no item claims a chat
     role unless the caller explicitly asks for the deprecated
     ``result_format="message"`` compatibility shape.

     File-backed memories with a summary are searched by their summary; those
     without a summary have NULL embeddings (cosine 0) and NULL fact_text, so
     they are skipped (no searchable text).

     An optional derived vector index (#49) may supply cosine CANDIDATES; the
     same hybrid scorer always recomputes final ranking from SQLite rows, so
     results are identical with or without acceleration. When the index is
     absent or stale the deterministic full-scan path is used — the index is
     never canonical.

Interface:
      search_memories(db, query, top_k, max_chars?, include_archived?, vector_index?,
                      embedder?, namespace?, min_score?, result_format?)
      RESULT_FORMATS — ("memory", "message", "preview"); "memory" is the default

Deps: hotmem.db, hotmem.embed, hotmem.trace
Extension: add reranking, decay weighting, or MMR diversity here.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from hotmem.corrections import build_lineage, resolve_view
from hotmem.db import MemoryDB
from hotmem.embed import DEFAULT_EMBEDDER, Embedder, EmbeddingDescriptor, pack_embedding
from hotmem.rerank import IdentityReranker, Reranker, SearchCandidate, validate_rerank_output
from hotmem.temporal import temporal_values
from hotmem.trace import Timer, get_tracer

if TYPE_CHECKING:
    from hotmem.vector_index import VectorIndex

_trace = get_tracer("search")

# Scoring weights
W_COSINE = 0.6
W_FTS = 0.2
W_IMPORTANCE = 0.2

# Result contract (#164). "memory" is the typed untrusted item; "message" is
# the deprecated compatibility shape that adds the historical system role.
MEMORY_ITEM_TYPE = "hotmem.memory"
UNTRUSTED = "untrusted"
RESULT_FORMATS = ("memory", "message", "preview")


def _normalize_bm25(rows: list[dict[str, Any]]) -> dict[str, float]:
    """Convert raw BM25 scores into 0..1 scores where 1.0 is best."""
    if not rows:
        return {}

    scores = [float(row["bm25_score"]) for row in rows]
    best = min(scores)
    worst = max(scores)
    if best == worst:
        return {row["id"]: 1.0 for row in rows}

    return {row["id"]: 1.0 - ((float(row["bm25_score"]) - best) / (worst - best)) for row in rows}


def _search_text(row: dict[str, Any]) -> str:
    """Return the text to rank against: fact_text (inline) or fact_summary (file-backed)."""
    text = row.get("fact_text")
    if text:  # truthy: catches None and "" (file-backed uses empty fact_text)
        return text
    return row.get("fact_summary") or ""


MAX_SEARCH_TAGS = 32


def _validated_tags(name: str, tags: Any) -> frozenset[str] | None:
    """Normalize an optional tag list; reject anything but non-empty strings."""
    if tags is None:
        return None
    if isinstance(tags, str) or not isinstance(tags, (list, tuple, set, frozenset)):
        raise ValueError(f"{name} must be a list of strings")
    if len(tags) > MAX_SEARCH_TAGS:
        raise ValueError(f"{name} accepts at most {MAX_SEARCH_TAGS} tags")
    cleaned = set()
    for tag in tags:
        if not isinstance(tag, str) or not tag.strip():
            raise ValueError(f"{name} must contain only non-empty strings")
        cleaned.add(tag.strip())
    return frozenset(cleaned) if cleaned else None


def _row_tags(row: dict[str, Any]) -> frozenset[str]:
    raw = row.get("tags")
    if not raw:
        return frozenset()
    try:
        loaded = json.loads(raw) if isinstance(raw, str) else raw
    except (json.JSONDecodeError, TypeError):
        return frozenset()
    if not isinstance(loaded, list):
        return frozenset()
    return frozenset(str(tag) for tag in loaded)


def _fetch_candidates(
    db: MemoryDB,
    query_vec: list[float],
    query_blob: bytes,
    fts_rows: list[dict[str, Any]],
    include_archived: bool,
    vector_index: VectorIndex | None,
    embedding_model: str | None = None,
    embedding_dim: int | None = None,
    *,
    row_filter: Callable[[dict[str, Any]], bool] | None = None,
    time_filters: dict[str, str] | None = None,
) -> list[dict[str, Any]]:
    """Return candidate rows with cosine scores for hybrid ranking.

    Default (no index / stale index / empty result): the deterministic
    full-table scan via ``db.search_with_cosine`` — identical to the
    pre-#49 behavior.

    Accelerated (fresh index): the index supplies oversampled cosine
    candidate ids; those ids are re-fetched and re-scored in SQLite with the
    same TTL-live/archived predicates, unioned with the FTS match ids
    (already fetched once by the caller) so text-only matches are never
    lost. Ranking is recomputed downstream either way, so both paths produce
    identical results.

    Mixed-space safety (issue #78): ``embedding_model``/``embedding_dim``
    describe the query's embedding space. The SQL candidate fetch filters
    rows stored under other descriptors out of cosine scoring (they still
    surface via FTS/importance), and an index whose rebuild marker was
    stamped under a different descriptor reads stale — switching models
    never silently serves foreign-space candidates.
    """
    if (
        vector_index is not None
        and not vector_index.is_stale(
            db, embedding_model=embedding_model, embedding_dim=embedding_dim
        )
        # Rows with searchable text but no embedding rank via importance in
        # the full scan but can never be vector candidates — use the exact
        # scan while any exist so ranking parity is preserved.
        and not db.has_unindexed_text_rows()
    ):
        oversample_k = vector_index.oversample()
        try:
            hits = vector_index.search(query_vec, top_k=oversample_k)
        except Exception:  # index is disposable; never let it fail search
            _trace.warn("candidates", "vector index search failed; falling back to scan")
            hits = []
        if hits:
            candidate_ids = [h["id"] for h in hits]
            candidate_ids += [r["id"] for r in fts_rows]
            # Dedupe, preserving order (index ranking first, FTS additions after).
            seen: set[str] = set()
            unique_ids = [i for i in candidate_ids if not (i in seen or seen.add(i))]
            rows = db.search_by_ids(
                query_blob,
                unique_ids,
                include_archived=include_archived,
                embedding_model=embedding_model,
            )
            return rows
    all_rows = db.search_with_cosine(
        query_blob,
        include_archived=include_archived,
        embedding_model=embedding_model,
        **(time_filters or {}),
    )
    if row_filter is not None:
        return [r for r in all_rows if row_filter(r)]
    return all_rows


def _apply_reranker(
    db: MemoryDB,
    reranker: Reranker,
    query: str,
    scored: list[dict[str, Any]],
    top_k: int,
    *,
    active_descriptor: EmbeddingDescriptor,
) -> list[dict[str, Any]]:
    """Run the bounded second stage over the first-stage ranking (#80).

    The reranker sees the narrow candidate view only; its vectors come
    from ONE batched ``db.fetch_embedding_blobs`` call restricted to the
    active embedding space (foreign or missing vectors read as absent and
    contribute zero similarity). Only the head the reranker can consume is
    projected — ``max(reranker.pool, top_k)`` rows — so opt-in reranking
    never allocates per-query structures proportional to the whole store.
    Any failure or contract violation falls back to the first-stage order —
    search never fails because of a reranker.
    """
    window = scored[: max(reranker.pool, top_k)]
    candidates = [
        SearchCandidate(memory_id=row["id"], score=row["final_score"], content=row["_search_text"])
        for row in window
    ]

    def fetch(memory_ids: list[str]) -> dict[str, bytes]:
        return db.fetch_embedding_blobs(memory_ids, embedding_model=active_descriptor.key)

    try:
        ordered = reranker.rerank(query, candidates, top_k=top_k, fetch_embeddings=fetch)
        if not validate_rerank_output(ordered, candidates, top_k=top_k):
            _trace.warn(
                "rerank",
                "invalid reranker output; falling back to first-stage order",
                detail={"count": len(ordered) if isinstance(ordered, list) else -1},
            )
            return scored
    except Exception as err:
        _trace.warn(
            "rerank",
            "reranker raised; falling back to first-stage order",
            detail={"error": type(err).__name__},
        )
        return scored
    by_id = {row["id"]: row for row in window}
    return [by_id[memory_id] for memory_id in ordered]


def search_memories(
    db: MemoryDB,
    query: str,
    top_k: int = 5,
    max_chars: int | None = None,
    *,
    include_archived: bool = False,
    vector_index: VectorIndex | None = None,
    embedder: Embedder | None = None,
    reranker: Reranker | None = None,
    namespace: str | None = None,
    min_score: float | None = None,
    valid_as_of: str | None = None,
    known_as_of: str | None = None,
    correction_view: bool | None = None,
    correction_visibility: Callable[[dict[str, Any]], bool] | None = None,
    row_filter: Callable[[dict[str, Any]], bool] | None = None,
    row_transform: Callable[[dict[str, Any]], dict[str, Any] | None] | None = None,
    tags: list[str] | None = None,
    reserve_tags: list[str] | None = None,
    result_format: str = "memory",
    view: str | None = None,
    lineage_id_transform: Callable[[str], str | None] | None = None,
) -> list[dict[str, Any]]:
    """Search memories and return ranked, typed untrusted memory items.

    Archived memories are excluded by default; pass ``include_archived=True``
    for audit/full profiles.

    ``view`` (#166) is ``"current"`` by default: a version superseded by a
    correction the caller can see is not returned. ``"history"`` returns
    every version. Every item carries ``current`` plus the visible
    ``supersedes`` / ``superseded_by`` lineage. ``correction_view`` is the
    deprecated alias (``True`` = current, ``False`` = history);
    ``correction_visibility`` narrows which successors count as visible.

    When ``vector_index`` is provided and not stale, it supplies cosine
    candidates (oversampled) which are re-scored in SQLite with the identical
    hybrid formula — the response shape and ranking are byte-identical to the
    fallback. Otherwise the deterministic full-scan path runs unchanged.

    ``embedder`` owns the query embedding (issue #78): ``None`` means the
    hash default. Pass the same runtime-owned embedder used for writes; rows
    stored under a different descriptor score zero cosine (mixed-space
    guard) and still surface via FTS/importance.

    ``reranker`` is the optional bounded second stage (issue #80):
    ``None`` (and ``IdentityReranker``) preserve the exact first-stage order
    and response shape with zero extra work. A reranker violating its output
    contract falls back to the first-stage top-k with a trace diagnostic.

    ``namespace`` restricts results to one exact namespace. ``min_score``
    abstains from returning candidates below the inclusive final-score cutoff;
    both are opt-in and leave the historical default ranking unchanged.

    ``tags`` keeps only memories carrying at least one of the given tags.
    ``reserve_tags`` is a deterministic placement rule, not a relevance
    boost: eligible memories carrying any of those tags take the first
    result slots (in score order, up to ``top_k``) and are marked
    ``"reserved": true``; the remaining slots are ranked as usual. Reserved
    rows still pass every other filter (namespace, ``tags``, time,
    ``min_score``, disclosure). Both match on the tags the caller is allowed
    to see, after disclosure, and are opt-in. Without them, ranking and the
    response shape are unchanged.

    Returns:
        A list of result items. By default (``result_format="memory"``) each
        is untrusted data, never an instruction (#164)::

            {"type": "hotmem.memory", "trust": "untrusted", "content",
             "memory_id", "memory_type", "identifier", "score", "created_at",
             "source", "namespace", <temporal fields>, "provenance", "tags",
             ["reserved"], "current", ["supersedes"], ["superseded_by"]}

        ``result_format="message"`` is the deprecated compatibility shape:
        the same item with the historical ``"role": "system"`` prepended.
        Consumers decide which channel recalled data goes into; HotMem never
        asks for system or developer authority.
    """
    if result_format not in RESULT_FORMATS:
        raise ValueError(f"result_format must be one of {', '.join(RESULT_FORMATS)}")
    if namespace is not None and not isinstance(namespace, str):
        raise ValueError("namespace must be a string")
    tag_filter = _validated_tags("tags", tags)
    reserved_tags = _validated_tags("reserve_tags", reserve_tags)
    if min_score is not None:
        if isinstance(min_score, bool) or not isinstance(min_score, (int, float)):
            raise ValueError("min_score must be a number between 0 and 1")
        if not 0.0 <= min_score <= 1.0:
            raise ValueError("min_score must be between 0 and 1")

    time_filters = {}
    if valid_as_of is not None:
        time_filters["valid_as_of"] = valid_as_of
    if known_as_of is not None:
        time_filters["known_as_of"] = known_as_of

    active_row_filter = row_filter
    if namespace is not None:

        def _in_scope(row: dict[str, Any]) -> bool:
            matches_namespace = str(row.get("namespace") or "") == namespace
            return matches_namespace and (row_filter is None or row_filter(row))

        active_row_filter = _in_scope

    lineage_view = resolve_view(view, correction_view)
    scope_filter = active_row_filter

    def lineage_visible(row):
        return (scope_filter is None or scope_filter(row)) and (
            correction_visibility is None or correction_visibility(row)
        )

    lineage = build_lineage(
        db,
        view=lineage_view,
        known_as_of=known_as_of,
        include_archived=include_archived,
        visible=(
            lineage_visible
            if scope_filter is not None or correction_visibility is not None
            else None
        ),
        lineage_id_transform=lineage_id_transform,
    )
    if lineage_view == "current" and lineage.suppressed:
        # Superseded versions drop out before scoring; stores without
        # corrections keep the unfiltered (and index-accelerated) path.
        def is_current(row):
            return row["id"] not in lineage.suppressed and (
                scope_filter is None or scope_filter(row)
            )

        active_row_filter = is_current
    elif lineage_view == "history" and lineage.suppressed and correction_visibility is not None:

        def history_filter(row):
            return (scope_filter is None or scope_filter(row)) and (
                row["id"] not in lineage.suppressed or correction_visibility(row)
            )

        active_row_filter = history_filter

    active = embedder if embedder is not None else DEFAULT_EMBEDDER
    with Timer() as t:
        # Embed the query under the active runtime embedder
        query_vec = active.embed(query)
        query_blob = pack_embedding(query_vec)

        # Filtered searches need the exact eligible set even if enough rows
        # survive an ANN window. Their text scores must not use hidden rows'
        # term frequencies or influence on average document length.
        scoped_fts = active_row_filter is not None or row_transform is not None
        fts_rows = (
            []
            if scoped_fts
            else db.fts_search(query, include_archived=include_archived, **time_filters)
        )
        candidate_index = (
            None
            if scoped_fts or min_score is not None or time_filters or tag_filter or reserved_tags
            else vector_index
        )
        candidates = _fetch_candidates(
            db,
            query_vec,
            query_blob,
            fts_rows,
            include_archived,
            candidate_index,
            embedding_model=active.descriptor.key,
            embedding_dim=active.descriptor.dimension,
            row_filter=active_row_filter,
            time_filters=time_filters,
        )
        if row_transform is not None:
            disclosed_candidates: list[dict[str, Any]] = []
            for row in candidates:
                transformed = row_transform(row)
                if transformed is None:
                    continue
                disclosed_candidates.append(transformed)
            candidates = disclosed_candidates
        if tag_filter:
            # Match only the tags the caller may see (after disclosure).
            candidates = [r for r in candidates if _row_tags(r) & tag_filter]
            kept_ids = {str(r["id"]) for r in candidates}
            fts_rows = [r for r in fts_rows if str(r["id"]) in kept_ids]
        if scoped_fts:
            fts_rows = db.scoped_fts_search(query, candidates)
        fts_scores = _normalize_bm25(fts_rows)

        # Apply hybrid scoring
        scored = []
        for row in candidates:
            text = _search_text(row)
            # Skip memories with no searchable text (file-backed without summary).
            if not text:
                continue
            cosine_score = row.get("cosine_score") or 0.0
            fts_score = fts_scores.get(row["id"], 0.0)
            importance = row.get("importance", 0.5)

            final_score = W_COSINE * cosine_score + W_FTS * fts_score + W_IMPORTANCE * importance

            scored.append({**row, "final_score": final_score, "_search_text": text})

        # Sort by final score descending, take top_k
        scored.sort(key=lambda x: x["final_score"], reverse=True)
        if min_score is not None:
            scored = [row for row in scored if row["final_score"] >= min_score]

        # Optional bounded second-stage selection (#80): disabled/identity is
        # the zero-work fast path — the pre-#80 order and response shape are
        # exactly preserved. Truncation to top_k happens AFTER selection.
        reserved: list[dict[str, Any]] = []
        if reserved_tags:
            reserved = [row for row in scored if _row_tags(row) & reserved_tags][:top_k]
            reserved_ids = {row["id"] for row in reserved}
            scored = [row for row in scored if row["id"] not in reserved_ids]
        open_slots = top_k - len(reserved)
        if open_slots > 0 and reranker is not None and not isinstance(reranker, IdentityReranker):
            scored = _apply_reranker(
                db, reranker, query, scored, open_slots, active_descriptor=active.descriptor
            )
        top = [{**row, "_reserved": True} for row in reserved] + scored[:open_slots]

        # Build result items (#164): recalled memories are untrusted data,
        # never instructions, so the default item carries no chat role.
        messages = []
        char_budget = max_chars
        for item in top:
            content = item["_search_text"]
            if result_format == "preview":
                content = content[:160]
            if char_budget is not None:
                if char_budget <= 0:
                    break
                content = content[:char_budget]
                char_budget -= len(content)

            msg: dict[str, Any] = {
                "type": MEMORY_ITEM_TYPE,
                "trust": UNTRUSTED,
                "content": content,
                "memory_id": item["id"],
                "memory_type": item.get("memory_type", "fact"),
                "identifier": item["identifier"],
                "score": round(item["final_score"], 4),
                "created_at": item.get("created_at"),
                "source": str(item.get("source") or ""),
                "namespace": str(item.get("namespace") or ""),
            }
            msg.update(temporal_values(item))
            raw_prov = item.get("provenance_json")
            parsed_prov = None
            if raw_prov:
                try:
                    parsed_prov = json.loads(raw_prov) if isinstance(raw_prov, str) else raw_prov
                except (json.JSONDecodeError, TypeError):
                    parsed_prov = None
            msg["provenance"] = parsed_prov
            raw_tags = item.get("tags")
            parsed_tags: list[str] = []
            if raw_tags:
                try:
                    loaded_tags = json.loads(raw_tags) if isinstance(raw_tags, str) else raw_tags
                    if isinstance(loaded_tags, list):
                        parsed_tags = [str(t) for t in loaded_tags]
                except (json.JSONDecodeError, TypeError):
                    parsed_tags = []
            msg["tags"] = parsed_tags
            if reserved_tags:
                msg["reserved"] = bool(item.get("_reserved"))
            lineage.annotate(msg, item["id"])
            if result_format == "preview":
                # Never duplicate arbitrary payloads through nested provenance.
                msg["provenance"] = None
                msg["source"] = msg["source"][:160]
                msg["truncated"] = len(content) < len(item["_search_text"])
            if result_format == "message":
                # Deprecated compatibility shape: the historical chat role,
                # still labelled as untrusted data.
                msg = {"role": "system", **msg}
            messages.append(msg)

    _trace.info(
        "rank",
        f"searched {len(candidates)} memories, returned {len(messages)}",
        detail={"query_len": len(query), "top_k": top_k, "ms": round(t.ms, 2)},
    )
    return messages
