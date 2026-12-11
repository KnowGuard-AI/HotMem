# Retrieval Quality

How HotMem measures retrieval quality, what the current stack is, and what
the evidence says today (#77, #78, #80, #158).

## What HotMem currently uses

Ranking combines three signals with fixed weights:

```text
cosine(active embedding) * 0.6  +  normalized FTS5 BM25 * 0.2  +  importance * 0.2
```

- The default embedding (since v0.2.8, #158) is the local `potion-base-8M`
  static model through `model2vec` (`local-semantic`, 256 dimensions,
  descriptor `local-m2v/potion-base-8M/rev:v1/norm:l2/pp:m2v-static-v1`).
  `model2vec==0.10.0` is a standard install requirement. The model artifact
  is pinned by Hub revision and file checksums and is provisioned only by
  `hotmem model fetch`; HotMem never downloads models at import, startup,
  hydration, or test time.
- `hotmem-hash-v1` remains available as an explicit legacy/diagnostic choice
  (`--embedder hash` or `HOTMEM_EMBEDDER=hash`): a deterministic
  64-dimensional character-trigram hash (see `src/hotmem/embed.py`). It needs
  no model, but it is **not** a learned semantic embedding. It matches surface
  character patterns, so paraphrases ("building cards stop working" vs
  "badges deactivate") can rank far below exact term matches.
- Rows stored under a different descriptor score zero cosine (mixed-space
  safety) and still surface via FTS/importance. The implicit default never
  creates that situation silently; see
  [existing hash-backed stores](#existing-hash-backed-stores-and-re-embedding).
- SQLite FTS5 BM25 is lexical full-text matching.
- Importance is a static per-memory weight (0.5 by default).

## Default embedder for long-horizon retrieval (v0.2.8)

Implemented by #158 under the v0.2.8 release epic #131; #113 is the related
platform roadmap and its platform qualification scope is unchanged. For
long-horizon tasks that rely on semantic understanding, new HotMem runtime use
(the CLI, `HotMemRuntime`, the HTTP app, the MCP server and the playground)
embeds with the pinned `potion-base-8M` model by default. This is the same
pinned model that the external benchmark profile uses.

Selection follows one path: `--embedder` wins over `HOTMEM_EMBEDDER`, and with
neither the default applies. The default loads only the artifact that
`hotmem model fetch` installed and verified in `~/.hotmem/models/potion-base-8M/`
(or `$HOTMEM_MODELS_DIR`). A missing, tampered or hand-provisioned artifact at
that location stops startup before any store is opened. The error names
`hotmem model fetch` and the explicit `--embedder hash` alternative. There is
no implicit download and no fallback to hash. A hand-provisioned artifact
remains usable when passed explicitly with `--embedder-model-path` (or
`HOTMEM_EMBEDDER_MODEL_PATH`).

Low-level library primitives that take an optional `embedder` argument (for
example `search_memories` or snapshot `hydrate`) keep `hotmem-hash-v1`
semantics when called without one. Runtimes always pass their resolved
embedder explicitly.

## Existing hash-backed stores and re-embedding

Stores, snapshots, interchange packages and swap files written before v0.2.8
carry `hotmem-hash-v1` vectors and that descriptor. v0.2.8 preserves them:

- **No reinterpretation or silent mixing.** When the embedder is chosen
  implicitly, HotMem reads the store's vector spaces before opening it. If any
  vector lies outside the default's space, it refuses the store, leaves it
  unchanged, and names both explicit choices. An explicit `--embedder` or
  `HOTMEM_EMBEDDER` proceeds, but a warning names the rows that stay
  lexical-only until they are re-embedded.
- **Keep the legacy space:** serve the store with `--embedder hash` (or
  `HOTMEM_EMBEDDER=hash`). Its stored vectors are used unchanged.
- **Convert explicitly:** stop the daemon, then run
  `hotmem reembed --db PATH --dry-run` to count candidates and
  `hotmem reembed --db PATH` to convert to the default embedder. Only the
  derived vector, dimension and descriptor change; memory text, IDs, content
  hashes, provenance and timestamps do not. The pass is batched, resumable and
  idempotent, and `hotmem model status --db PATH` shows vector counts by
  space. `hotmem reembed --db PATH --embedder hash` converts back, because hash
  vectors are deterministic.
- **Snapshots keep their descriptor.** Restoring a hash snapshot under the
  default rebuilds each vector from text under `potion-base-8M` and reports
  `embedding_rebuilt`. Hash vectors are never relabeled. Restoring it with
  `--embedder hash` reuses the stored vectors byte for byte
  (`embedding_reused`). Restoring never modifies the snapshot.
- **Derived vector indexes** are stamped with the active descriptor. After a
  conversion, rebuild them deliberately (see the operational examples below).

Weighted score fusion is a **single-stage ranker**. An **opt-in bounded
second stage** (#80) exists since the gate was met: deterministic MMR
re-ranking over a capped candidate pool, disabled by default (the default
path is byte-identical to the single-stage ranker). There is no entity
extraction anywhere in the pipeline — annotations (#79) are preserved and
never used to rank.

## Running the benchmark

One command, fully offline:

```bash
uv run python scripts/retrieval_eval.py \
  --output bench/retrieval/latest.json \
  --report bench/retrieval/latest.md
```

Fixtures live in `bench/retrieval/` (1,000 memories, 368 graded queries with
at least 40 per required category — see that directory's README). The harness
ingests through the production database path and runs every query through
`search_memories()`; the ranking formula is never copied into the evaluator.

It also verifies the clone path end to end: the ingested instance is
exported as a verified package and hydrated into a clean database, and every
query must return identical ordered ids and scores afterwards — under the
hash embedder and under the semantic runtime.

The evaluator's own `--embedder` option still defaults to `hash`, so the
committed hash reports stay comparable run to run; that is the harness's
labeled baseline, not the product runtime default. The semantic run
(`--embedder local-semantic --embedder-model-path ...`) and the reranking run
(`--reranker mmr`) write **separate** committed reports; `baseline.json` is
the historical hash-stack evidence and is never overwritten. The README in
`bench/retrieval/` documents artifact provisioning.

## Historical baseline (60 memories / 48 queries)

Committed as `bench/retrieval/baseline.json` and guarded against the frozen
`baseline-corpus.jsonl` / `baseline-queries.jsonl` inputs. It preserves the
pre-expansion hash-stack comparison (the default at the time); unacknowledged
ranking changes fail CI. Highlights:

| Metric | Value |
|---|---|
| Recall@1 / Recall@5 | 0.310 / 0.690 |
| MRR@5 / nDCG@5 | 0.537 / 0.586 |
| Exact-lexical Recall@5 | 1.000 |
| Semantic-paraphrase Recall@5 | 0.333 |
| Duplicate-slot rate (all 48 queries) | 0.075 |
| Duplicate-slot rate (near-duplicate diversity category) | 0.300 |
| Clone equivalence | 1.000 (zero drift) |

**Deterministic recommendation:** semantic Recall@5 trails exact-lexical
by 66.7 percentage points (threshold 15pp) — the evidence pointed at #78
(portable embedding boundary and, at the time, opt-in semantic embedder). #78 shipped;
the post-#78 evidence follows.

## Post-#78 evidence: the semantic runtime

Committed as `bench/retrieval/semantic-local-m2v.json` (potion-base-8M,
256-dim, provisioned locally per the runbook):

| Metric | hash (then default) | semantic (#78) |
|---|---|---|
| Semantic-paraphrase Recall@5 | 0.333 | **1.000** |
| Exact-lexical Recall@5 | 1.000 | 1.000 (parity held; 0.0pp cost) |
| Overall Recall@5 | 0.690 | **1.000** |
| MRR@5 / nDCG@5 | 0.537 / 0.586 | **0.882 / 0.925** |
| Near-duplicate diversity duplicate-slot rate | 0.300 | 0.400 |
| Clone equivalence | 1.000 | 1.000 (same-descriptor restore reuses vectors) |

The #77 gap closed at zero lexical cost. Better similarity also groups
near-duplicates tighter — the diversity problem became MORE acute, which is
what opened the #80 gate (see `bench/retrieval/post-p2-gate-80.md`).

## Post-#80 evidence: the opt-in MMR reranker

Committed as `bench/retrieval/rerank-mmr.json` (semantic runtime, MMR
lambda 0.5, pool 50):

| Metric | semantic only | semantic + MMR |
|---|---|---|
| Near-duplicate diversity duplicate-slot rate | 0.400 | **0.167** (below the 20% gate) |
| Overall duplicate-slot rate | 0.104 | 0.021 |
| Overall Recall@5 | 1.000 | 0.885 (the documented allowance) |
| Exact-lexical Recall@5 | 1.000 | 1.000 |
| Clone equivalence | 1.000 | 1.000 (deterministic under the reranker) |
| Search latency p50 | ~2.0 ms | ~4.5 ms (bounded, one batched fetch) |

The recall allowance is real and structural: the fixtures grade
near-duplicate cluster members and revision pairs as relevant while sharing
the duplicate clusters' similarity range (relevant pairs 0.81..0.92 vs
duplicate clusters 0.83..0.99), so no similarity-based rule can suppress
duplicates without that cost; metadata-driven demotion is out of scope by
canon (annotations never rank). The lambda default (0.5) is evidence-driven
— relevance-dominant settings leave the clusters in place. Reranking stays
opt-in (`--reranker mmr`, default `none`).

## Operational examples

**Run the sidecar on the default embedder** (`hotmem model fetch` is the
explicit, checksum-verified model download; run it once per machine):

```bash
hotmem model fetch
hotmem serve --db ./hotmem.sqlite
```

The provisioned model is stored under `~/.hotmem/models/potion-base-8M/`.
`hotmem model status --db ./hotmem.sqlite` reports its verification state and
the database's vector counts by embedding space. Convert existing rows with
`hotmem reembed --db ./hotmem.sqlite` after stopping the daemon; `--dry-run`
counts candidates without writing. To keep a store on the legacy space
instead, serve it with `--embedder hash`.

`/v1/health` reports the sanitized active descriptor
(`{"embedding": {"model": "local-m2v/potion-base-8M/rev:v1/norm:l2/pp:m2v-static-v1",
"dim": 256}}`).

**Restore a foreign-space package:** the restore rebuilds every vector from
text under the active embedder and reports it (`embedding_rebuilt`), keeps the
canonical record, and the data stays searchable — never hostage to a
provider. Same-descriptor restores reuse every vector (`embedding_reused`)
with zero embed work.

**Deliberate reindex after switching embedders:** rebuild the derived vector
index once (`POST /v1/vector-index/rebuild`); the marker is stamped from the
active descriptor, so a switch reads stale and falls back to the exact scan
until rebuilt — never auto-migrated at startup.

**Rolling back or switching embedders (derived index):** the vector index is
disposable derived state. Delete its directory — `<base_dir>/hotmem-vector-index/`
— before serving under a different (or pre-#78) version; search then falls
back to the deterministic SQLite scan, and you rebuild deliberately once the
runtime is settled. Never copy an index across embedding spaces, and never
let a stale marker outlive a version rollback: canonical SQLite/files/bundles
are the only state that must survive.

**Enable diversity re-ranking** where duplicates crowd the top-k:

```bash
hotmem serve --db ./hotmem.sqlite --embedder local-semantic \
  --embedder-model-path .models/potion-base-8M \
  --reranker mmr --reranker-lambda 0.5
```

## What the benchmark does not prove

- Fixtures are synthetic and small; results are local diagnostics on one
  machine, not cross-machine or enterprise-scale guarantees.
- No tenant authorization claim is made from these synthetic fixtures.
  Unscoped runs measure observed leakage; a scoped run checks exact namespace
  filtering without standing in for policy review.
- A ranker without abstention returns false positives on no-answer queries;
  the false-positive rate reports this honestly instead of hiding it.
- Small synthetic benchmarks must never be used for marketing claims.

## Changing ranking responsibly

#78 and #80 were gated by this evidence and are now delivered; the reports
above are the record. Any ranking change must regenerate `baseline.json`
and include category-level before/after metrics in the PR — the regression
test makes silent drift impossible. New reranking or embedding work needs
new evidence gates in the same shape: a committed report, a defined
denominator, and a documented tradeoff.

## Namespace scoping and abstention (WP2)

Search accepts an exact `namespace` and an inclusive `min_score` cutoff through
the CLI, HTTP, MCP, and Python clients. For example:

```bash
hotmem search "Meridian payment fee" --db ./hotmem.sqlite \
  --namespace finance --min-score 0.4
```

HTTP and MCP callers send the same `namespace` and `min_score` fields. A
daemon's caller policy still limits visible rows; a requested namespace can
narrow that scope but cannot widen it. Scoped and thresholded searches use an
exact candidate scan so the options apply to all eligible rows. This can cost
more than the vector-index path on large stores.

The measured semantic run on the historical synthetic fixture is recorded in
[`wp2-semantic-scope-threshold.json`](https://github.com/KnowGuard-AI/HotMem/blob/6a746f5/bench/retrieval/wp2-semantic-scope-threshold.json).
At `min_score=0.4`, overall false-positive rate moves from 0.767 to 0.154 and
all six no-answer queries return no results. Recall@5 moves from 1.000 to
0.786; only 34/48 queries return any results. The hash run is also recorded in
[`wp2-hash-scope-threshold.json`](https://github.com/KnowGuard-AI/HotMem/blob/6a746f5/bench/retrieval/wp2-hash-scope-threshold.json):
with the same cutoff, only 15/48 queries return results and Recall@5 falls to
0.302. The cutoff stays opt-in and must be tuned for the embedder and workload.
For the six scoped cross-project semantic queries, wrong-namespace results
move from 8/30 returned slots to 0/9. The benchmark's default run remains
unscoped.

## Tag filters and reserved slots (#113)

Two opt-in search options let a caller state what must be shown, instead of
hoping the ranker infers it:

- `tags` keeps only memories carrying at least one of the given tags.
- `reserve_tags` is a placement rule. Eligible memories carrying any of those
  tags take the first result slots, in their own score order and up to
  `top_k`. The remaining slots are ranked as usual, including any reranker.
  Each returned memory then carries `"reserved": true` or `false`.

```bash
hotmem search "glass resonance trace" --db ./hotmem.sqlite \
  --reserve-tag critical --reserve-tag pinned --top-k 3
```

HTTP, MCP and both Python clients take the same `tags` and `reserve_tags`
lists (at most 32 non-empty strings each). Reservation never changes a score
and never bypasses another filter: namespace, `min_score`, time selectors and
caller policy all still apply, and tags are matched as the caller is allowed
to see them after disclosure. Without these options, ranking and the response
shape are unchanged. Like the other scoped options, they use an exact
candidate scan.

Motivation: in the KnowB Lucid Loop spike, a near-verbatim, high-importance
tangent outranked a pinned anchor and a critical correction on both labelled
loops, because the labels had no way to reach HotMem. Deciding whether a
reserved result should interrupt the user stays with the caller.

The current evidence does not isolate a fusion-weight ablation. WP2 retains
cosine 0.6 / FTS5 BM25 0.2 / importance 0.2: on the historical fixture, the
semantic report shows semantic-paraphrase Recall@5 rising from 0.333 to 1.000
with exact-lexical Recall@5 held at 1.000, while the cutoff separately
addresses no-answer queries. The later WP3 runs below measure the expanded
fixture under both embedders.

## Expanded benchmark and CI gate (WP3)

The deterministic generator now emits 1,000 memories and 368 graded queries
across the same eight categories. The original 60/48 inputs remain frozen for
`baseline.json`; the WP2 scope and cutoff reports also remain tied to that
smaller fixture. New hash-stack and semantic reports are committed as
[`wp3-hash.json`](https://github.com/KnowGuard-AI/HotMem/blob/735d78c/bench/retrieval/wp3-hash.json) and
[`wp3-semantic.json`](https://github.com/KnowGuard-AI/HotMem/blob/735d78c/bench/retrieval/wp3-semantic.json).

The CI job evaluates both embedders against these reports on Python 3.13. It
compares ordered result IDs and quality metrics, while ignoring run timings
and raw similarity scores that may vary slightly by machine. The semantic run
explicitly fetches the pinned 30 MB model once per CI run; no provider-backed
model calls are involved.

| Metric | Hash | Local semantic |
|---|---:|---:|
| Recall@5 | 0.592 | 0.929 |
| MRR@5 | 0.483 | 0.864 |
| False-positive rate | 0.876 | 0.801 |
| Semantic-paraphrase Recall@5 | 0.587 | 0.957 |
| Near-duplicate diversity duplicate-slot rate | 0.039 | 0.270 |
| Clone equivalence | 1.000 | 1.000 |

The expanded result shows better semantic recall and the still-visible cost:
false-positive rates remain high, and semantic retrieval returns more near
duplicates in the diversity category. These synthetic measurements support
regression checking; they do not establish production performance or a
head-to-head advantage over mem0 or cognee. The 1,000-row p50/p95 timings are
recorded in the JSON reports as local diagnostics only.
