"""HotMem embedding — the portable protocol, the semantic default, and legacy hash.

Purpose:
    Convert text into a fixed-dimension float vector. Since v0.2.8 (#158)
    runtimes default to ``local-semantic``: the pinned ``potion-base-8M``
    static model through model2vec, loaded only from the artifact that
    ``hotmem model fetch`` provisioned and verified. A missing artifact fails
    with an actionable message - never an implicit download and never a
    silent fallback. ``hotmem-hash-v1`` (deterministic character-trigram
    hashing) remains an explicit legacy/diagnostic choice. Issue #78 supplies
    the portable boundary: an immutable `EmbeddingDescriptor` identifying an
    embedding space and a minimal `Embedder` protocol, so stored vectors are
    reused only within one space.

Interface:
    EmbeddingDescriptor - frozen identity of an embedding space; `key` is the
        canonical fingerprint stored in the `embedding_model` record field
    Embedder (Protocol) - `descriptor` + `embed(text) -> list[float]`
    DEFAULT_EMBEDDER_SPEC / resolve_embedder_from_config - the runtime default
        and its one configuration path (flag > HOTMEM_EMBEDDER > default)
    is_default_embedder_selection - whether the default was chosen implicitly
        (no embedder or model-path override)
    HashEmbedder / LEGACY_HASH_EMBEDDER - the exact `hotmem-hash-v1`
        implementation; DEFAULT_EMBEDDER is its compatibility alias for
        low-level primitives called without an embedder (runtimes never use it)
    embed_text / pack_embedding / unpack_embedding - unchanged compatibility
        wrappers (existing importers keep working without edits)
    EMBEDDING_DIM / EMBEDDING_MODEL - constants for the hash space

Deps: none (stdlib only); the semantic adapter is imported only when selected
Extension: the local semantic adapter (`hotmem.semantic`, model2vec - a
    standard requirement since #158) must load an explicitly provisioned local
    artifact and implement this protocol. Hosted adapters follow the same seam.
"""

from __future__ import annotations

import hashlib
import math
import os
import struct
from dataclasses import dataclass
from functools import lru_cache
from typing import Protocol

from hotmem.trace import Timer, get_tracer

_trace = get_tracer("embed")

EMBEDDING_DIM = 64
EMBEDDING_MODEL = "hotmem-hash-v1"


# ── portable embedding boundary (issue #78) ─────────────────────────────────

_DESCRIPTOR_SEPARATORS = ("/", "@")
_NORMALIZATIONS = ("none", "l2")


@dataclass(frozen=True)
class EmbeddingDescriptor:
    """Immutable identity of an embedding space (issue #78).

    Stored vectors are reusable only between equal descriptors - equal
    dimension alone never establishes compatibility. ``key`` is the
    canonical fingerprint persisted as the record ``embedding_model`` value;
    the hash default's key is exactly ``hotmem-hash-v1``, so existing
    records, packages, and index markers stay valid and unchanged.

    Fields:
        implementation - provider/implementation identifier
        model - model identifier
        dimension - vector dimension
        revision - model revision, when known
        normalization - "none" or "l2" (initially)
        metric - "cosine" (initially)
        preprocessing - preprocessing/version identifier
    """

    implementation: str
    model: str
    dimension: int
    revision: str = ""
    normalization: str = "l2"
    metric: str = "cosine"
    preprocessing: str = ""

    def __post_init__(self) -> None:
        for name in ("implementation", "model"):
            value = getattr(self, name)
            if not value or any(sep in value for sep in _DESCRIPTOR_SEPARATORS):
                raise ValueError(
                    f"EmbeddingDescriptor.{name} must be a non-empty string without "
                    f"'/' or '@' separators (got {value!r})"
                )
        if self.revision and any(sep in self.revision for sep in _DESCRIPTOR_SEPARATORS):
            raise ValueError(
                f"EmbeddingDescriptor.revision must not contain '/' or '@' (got {self.revision!r})"
            )
        if self.preprocessing and any(sep in self.preprocessing for sep in _DESCRIPTOR_SEPARATORS):
            raise ValueError(
                f"EmbeddingDescriptor.preprocessing must not contain '/' or '@' "
                f"(got {self.preprocessing!r})"
            )
        if self.dimension <= 0:
            raise ValueError(
                f"EmbeddingDescriptor.dimension must be positive (got {self.dimension})"
            )
        if self.normalization not in _NORMALIZATIONS:
            raise ValueError(
                f"EmbeddingDescriptor.normalization must be one of "
                f"{_NORMALIZATIONS} (got {self.normalization!r})"
            )
        if self.metric != "cosine":
            raise ValueError(f"EmbeddingDescriptor.metric must be 'cosine' (got {self.metric!r})")

    @property
    def key(self) -> str:
        """Canonical fingerprint string persisted as ``embedding_model``."""
        if self == HASH_DESCRIPTOR:
            return EMBEDDING_MODEL
        parts = [self.implementation, self.model]
        if self.revision:
            parts.append(f"rev:{self.revision}")
        parts.append(f"norm:{self.normalization}")
        if self.preprocessing:
            parts.append(f"pp:{self.preprocessing}")
        return "/".join(parts)


HASH_DESCRIPTOR = EmbeddingDescriptor(
    implementation="hotmem",
    model="hash-v1",
    dimension=EMBEDDING_DIM,
    normalization="l2",
    metric="cosine",
    preprocessing="trigram-hash-v1",
)


class Embedder(Protocol):
    """Minimal embedder boundary (issue #78).

    Runtimes own their instance and pass it explicitly - no global mutable
    singleton, no network at import/startup/hydration time. Two runtimes in
    one process may use different embedders safely.
    """

    @property
    def descriptor(self) -> EmbeddingDescriptor: ...

    def embed(self, text: str) -> list[float]: ...


@dataclass(frozen=True)
class HashEmbedder:
    """The exact ``hotmem-hash-v1`` implementation - an explicit legacy choice.

    Selected with ``--embedder hash`` / ``HOTMEM_EMBEDDER=hash`` (#158).
    Delegates to ``embed_text`` so the vector output stays bit-identical by
    construction; the #90 golden-vector oracle keeps proving it.
    """

    @property
    def descriptor(self) -> EmbeddingDescriptor:
        return HASH_DESCRIPTOR

    def embed(self, text: str) -> list[float]:
        return embed_text(text)


LEGACY_HASH_EMBEDDER: Embedder = HashEmbedder()
# Compatibility alias for low-level record/package/search primitives called
# without an embedder: they keep exact `hotmem-hash-v1` semantics. Runtimes
# (CLI, HotMemRuntime, the HTTP app, MCP) never use it; they resolve
# DEFAULT_EMBEDDER_SPEC through resolve_embedder_from_config (#158).
DEFAULT_EMBEDDER: Embedder = LEGACY_HASH_EMBEDDER


_EMBEDDER_CHOICES = ("hash", "local-semantic")
DEFAULT_EMBEDDER_SPEC = "local-semantic"
EMBEDDER_ENV = "HOTMEM_EMBEDDER"
MODEL_PATH_ENV = "HOTMEM_EMBEDDER_MODEL_PATH"

MISSING_MODEL2VEC_HINT = (
    "the local-semantic embedder requires model2vec==0.10.0, a standard HotMem "
    "requirement that is missing from this environment; reinstall HotMem "
    "(for example: uv pip install --reinstall hotmem), or select the legacy "
    "embedder explicitly with --embedder hash"
)


def is_default_embedder_selection(
    spec: str | None = None, *, model_path: str | None = None
) -> bool:
    """True when no embedder or model-path override was explicitly selected.

    Only the implicit default is guarded against existing vectors in another
    embedding space (#158). Supplying a custom artifact path is an explicit
    selection too: callers may proceed with a visible mixed-space warning.
    """
    selected_model_path = (model_path or "").strip() or os.environ.get(MODEL_PATH_ENV, "").strip()
    return (
        not (spec or "").strip()
        and not os.environ.get(EMBEDDER_ENV, "").strip()
        and not selected_model_path
    )


def _missing_model_message() -> str:
    from hotmem.models import DEFAULT_MODEL, default_model_path

    return (
        f"embedder 'local-semantic' (the default: {DEFAULT_MODEL} via model2vec) needs "
        f"its pinned local model, which is not provisioned at {default_model_path()}. "
        "Run `hotmem model fetch` once (the only command that downloads it, with pinned "
        f"checksums), or pass --embedder-model-path (or {MODEL_PATH_ENV}) for an "
        "explicitly provisioned artifact. To use the legacy hash embedder instead, select "
        f"it explicitly with --embedder hash (or {EMBEDDER_ENV}=hash). HotMem never "
        "downloads models implicitly and never falls back to hash."
    )


def resolve_embedder_from_config(
    spec: str | None = None,
    *,
    model_path: str | None = None,
) -> Embedder:
    """Resolve the runtime embedder from one explicit configuration path.

    ``spec`` selects the embedder: "local-semantic" (the default since #158:
    the pinned potion-base-8M model through model2vec) or "hash" (the explicit
    legacy ``hotmem-hash-v1``). The flag wins over ``HOTMEM_EMBEDDER``; with
    neither, the default applies. ``local-semantic`` loads ``model_path``,
    the ``HOTMEM_EMBEDDER_MODEL_PATH`` fallback, or the checksum-verified
    artifact that ``hotmem model fetch`` installed in the default location.

    A missing or unverified model raises ``ValueError`` with the fix. There is
    no download and no fallback to hash: switching embedding spaces is always
    an explicit operator choice.

    Resolution is meant to run BEFORE serving so an invalid selection fails
    fast with an actionable message — never at import, hydration, or test
    time. The semantic adapter loads only when selected and never at module
    import.
    """
    name = (
        (spec or "").strip() or os.environ.get(EMBEDDER_ENV, "").strip() or DEFAULT_EMBEDDER_SPEC
    ).lower()
    resolved_path = model_path or os.environ.get(MODEL_PATH_ENV)
    if name == "hash":
        return HashEmbedder()
    if name == "local-semantic":
        try:
            from hotmem.semantic import LocalSemanticEmbedder
        except ImportError as err:
            raise ValueError(MISSING_MODEL2VEC_HINT) from err
        if not resolved_path:
            # Only the verified artifact from `hotmem model fetch` qualifies;
            # an unverified one raises ModelError (a ValueError) with the fix.
            # Resolution only ever reads local disk.
            from hotmem.models import resolve_provisioned_model_path

            provisioned = resolve_provisioned_model_path()
            if provisioned is not None:
                resolved_path = str(provisioned)
        if not resolved_path:
            raise ValueError(_missing_model_message())
        return LocalSemanticEmbedder(resolved_path)
    raise ValueError(f"unknown embedder {name!r}; expected one of: {', '.join(_EMBEDDER_CHOICES)}")


# ── hash implementation (unchanged; the compatibility contract) ─────────────


# Bounded cache of trigram -> (bucket, sign). Text reuses a small vocabulary
# of character trigrams heavily (bundle corpora share word pools), so the
# cache removes nearly all md5 calls while keeping vectors bit-identical:
# same gram bytes -> same digest -> same bucket/sign (#90).
@lru_cache(maxsize=65536)
def _gram_bucket_sign(gram: str) -> tuple[int, float]:
    h = int.from_bytes(hashlib.md5(gram.encode(), usedforsecurity=False).digest(), "big")
    bucket = h % EMBEDDING_DIM
    sign = 1.0 if (h >> 64) % 2 == 0 else -1.0
    return bucket, sign


def embed_text(text: str) -> list[float]:
    """Produce a deterministic embedding vector from text.

    Uses overlapping character trigrams hashed into buckets, then L2-normalized.
    Semantically similar strings share trigrams and thus produce closer vectors.
    """
    with Timer() as t:
        vec = [0.0] * EMBEDDING_DIM
        text_lower = text.lower()

        # Hash overlapping trigrams into embedding buckets
        for i in range(max(1, len(text_lower) - 2)):
            bucket, sign = _gram_bucket_sign(text_lower[i : i + 3])
            vec[bucket] += sign

        # L2 normalize
        norm = math.sqrt(sum(x * x for x in vec))
        if norm > 0:
            vec = [x / norm for x in vec]

    _trace.debug("compute", "embedded text", detail={"chars": len(text), "ms": round(t.ms, 2)})
    return vec


def pack_embedding(vec: list[float]) -> bytes:
    """Pack float vector into a compact binary blob (float32 array)."""
    return struct.pack(f"{len(vec)}f", *vec)


def unpack_embedding(blob: bytes) -> list[float]:
    """Unpack binary blob back into float vector."""
    count = len(blob) // 4
    return list(struct.unpack(f"{count}f", blob))


def cosine(a: list[float], b: list[float]) -> float:
    """Cosine similarity of two vectors — the one canonical definition.

    Shared by the SQLite scoring UDF and the second-stage reranker (#80
    review: ranking stages must not drift). Missing/degenerate inputs score
    exactly 0.0: empty vectors, length mismatch, and zero norms.
    """
    if not a or not b or len(a) != len(b):
        return 0.0
    dot = sum(x * y for x, y in zip(a, b, strict=True))
    norm_a = math.sqrt(sum(x * x for x in a))
    norm_b = math.sqrt(sum(x * x for x in b))
    if norm_a == 0.0 or norm_b == 0.0:
        return 0.0
    return dot / (norm_a * norm_b)
