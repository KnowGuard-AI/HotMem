# Competitive evidence and claim boundary

**Updated:** 2026-11-18 — **Scope:** WP7 evidence that can be reproduced without calling provider APIs

This page reports what HotMem's committed benchmark establishes and identifies
what remains unmeasured. It does not claim HotMem beats Mem0 or Cognee.

## Pinned references

| Project | Reference version | Use in this report |
|---|---|---|
| HotMem | 0.2.7 source; WP3 benchmark commit [`735d78c`](https://github.com/KnowGuard-AI/HotMem/commit/735d78c) | The two local retrieval runs below |
| Mem0 Python SDK | [`v2.2.1`](https://github.com/mem0ai/mem0/releases/tag/v2.2.1) | Reference release only; not installed or benchmarked |
| Cognee | [`v1.6.7`](https://github.com/topoteretes/cognee/releases/tag/v1.6.7) | Reference release only; not installed or benchmarked |

The Mem0 and Cognee tags pin the versions considered for a future comparison;
they are not evidence that either system was run. The current importer work
validates local file formats and does not exercise either product's extraction
or retrieval pipeline.

## Reproduce HotMem's results

The reports use the same deterministic synthetic corpus of 1,000 memories and
368 graded queries. The semantic run uses the pinned local model; neither run
calls a hosted provider.

```sh
uv run python scripts/retrieval_eval.py \
  --output /tmp/hotmem-wp7-hash.json \
  --compare-to bench/retrieval/wp3-hash.json

hotmem model fetch
uv run python scripts/retrieval_eval.py \
  --embedder local-semantic \
  --output /tmp/hotmem-wp7-semantic.json \
  --compare-to bench/retrieval/wp3-semantic.json
```

`model2vec` is a standard HotMem dependency; `hotmem model fetch` provisions
the model artifact as described in the [retrieval benchmark guide](https://github.com/KnowGuard-AI/HotMem/blob/735d78c/bench/retrieval/README.md).
Each committed run is one-machine diagnostic evidence, not a service-level
guarantee. MRR@5 and Recall@5 are scored over 322 queries with relevant results;
false-positive rate is calculated over all 368 queries, including no-answer
queries.

## Results

| HotMem embedder | MRR@5 | Recall@5 | False-positive rate | Search p50 / p95 | Clone equivalence |
|---|---:|---:|---:|---:|---:|
| `hotmem-hash-v1` | 0.483 | 0.592 | 0.876 | 11.881 / 16.585 ms | 1.000 |
| `local-m2v/potion-base-8M` | 0.864 | 0.929 | 0.801 | 32.063 / 50.976 ms | 1.000 |

Sources: [`wp3-hash.json`](https://github.com/KnowGuard-AI/HotMem/blob/735d78c/bench/retrieval/wp3-hash.json) and
[`wp3-semantic.json`](https://github.com/KnowGuard-AI/HotMem/blob/735d78c/bench/retrieval/wp3-semantic.json). On this fixture,
the semantic embedder improves HotMem's retrieval metrics over its hash
fallback, with higher local search latency. The semantic run still has a 0.270
near-duplicate slot rate and a 0.801 false-positive rate; it does not establish
production behavior.

## Standard external comparison runs

For every future HotMem cross-system capability benchmark, run both the
**Memory Arena** and **LongMemEval** task families. Report them as separate
results; neither suite substitutes for the other, and the local synthetic
retrieval evaluation above does not replace either one.

For both suites, the default HotMem embedding choice is the same pinned local
semantic profile:

| Setting | Standard |
|---|---|
| Embedder | `local-semantic`, backed by `minishlab/potion-base-8M` |
| Model revision | Hub revision `bf8b056651a2c21b8d2565580b8569da283cab23`; model revision `v1` |
| Model artifact | 256 dimensions; `m2v-static-v1`; safetensors SHA-256 `f65d0f325faadc1e121c319e2faa41170d3fa07d8c89abd48ca5358d9a223de2` |
| Embedding library | `model2vec==0.10.0`, a standard HotMem requirement; keep `uv.lock` aligned |
| Selection | Explicitly select `--embedder local-semantic` and the provisioned model path |

Provision the model before timing with `hotmem model fetch`, then verify the
artifact checksum. A benchmark run must not fetch a model implicitly or silently
fall back to hash. If the semantic profile cannot be loaded, mark that run
blocked instead of reporting it as the standard profile.

Record the HotMem package version and source revision, Python and model2vec
versions, effective embedding descriptor and artifact digest, dataset release
and split, question-set digest, harness revision, reader and grader versions,
retrieval settings, latency boundary, and access/egress/oracle checks for each
suite. Keep each suite's question and oracle assets in its authorized harness;
this repository carries only approved synthetic fixtures and aggregate public
evidence.

This is the required comparison profile, not a claim that both external suite
runners are integrated into this repository. Their execution artifacts remain
with the repositories that own the respective harnesses.

Since v0.2.8 (#158) the same pinned model is also HotMem's runtime default,
and `model2vec==0.10.0` is a standard install requirement. Benchmark runs
still select the profile explicitly, so a run never depends on an operator's
`HOTMEM_EMBEDDER` setting. `HotMemRuntime()` never downloads a model at
import or startup, and it fails rather than falling back to hash when the
model is missing. A hash run can be reported as a separately labeled
diagnostic, but it does not replace either required semantic benchmark run.
Neither external suite was run as part of #158, and its changes are not
evidence for either.

## What the comparison supports

- HotMem can run its retrieval evaluation locally, and its snapshot/hydration
  checks report clone equivalence of 1.000 on this fixture.
- The local semantic model improves this fixture's retrieval scores over the
  hash fallback.
- These results say nothing about Mem0 or Cognee retrieval quality, latency,
  memory use, or extraction quality. Their result cells are intentionally
  absent because no peer run was performed.
- HotMem has a documented, verifiable JSONL interchange and import paths for
  Mem0 history and Cognee COGX exports. That establishes a migration path; it
  does not establish a head-to-head advantage.
- HotMem core does not perform LLM extraction; see the
  [WP4 extraction decision](decisions/extraction-boundary.md).

No provider calls were made for this report. A head-to-head result would need
an approved spend limit and credentials for the competitor extraction steps,
then a controlled run of these pinned releases on the same benchmark. Until
that work is authorized and recorded, the supported claims are limited to
HotMem's measured local behavior and documented portability.
