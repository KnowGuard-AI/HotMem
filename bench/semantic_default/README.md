# Semantic-default qualification (#113)

v0.2.8 changes the default embedder from `hotmem-hash-v1` to the pinned local
`potion-base-8M` model (#158). Before the release is cut, this harness
measures what that costs and changes on one fixed workload:

| Measure | How |
| --- | --- |
| Cold start | Spawn `hotmem serve --mount` until `/v1/health` answers (5 runs, median and max) |
| Resident memory | RSS of the serving process after load and warm searches |
| Warm search | 100 searches over one keep-alive HTTP client (p50, p95) |
| Ranking | Two labelled synthetic loops from the KnowB Lucid Loop spike: useful items in the top three, missed critical cues, missing pins; plain ranking and with `reserve_tags` |

```bash
uv run hotmem model fetch            # once; the only command that downloads the model
uv run python bench/semantic_default/run_bench.py --out bench/semantic_default/results.json
```

An embedder whose model is not provisioned is recorded as `not run`. It is
never substituted with another model or an unverified artifact.

## Current results

[`results.json`](results.json) was measured on macOS arm64, Python 3.11.9,
from the #113 branch (package version still 0.2.7).

| Embedder | Cold start median | Warm p50 / p95 | Serve RSS |
| --- | ---: | ---: | ---: |
| hash | 413.8 ms | 1.155 / 1.552 ms | 65.5 MiB |
| local-semantic | not run | not run | not run |

**local-semantic is not measured yet.** The pinned model was not provisioned
on the measuring machine. A local copy existed but failed the pinned
checksums, so it was not used. Run `hotmem model fetch` and rerun before the
v0.2.8 cut. That run is the release gate this harness exists for.

Ranking on hash:

| Loop | Plain top three | With `reserve_tags` |
| --- | --- | --- |
| development | tangent, trace, anchor (2 useful; misses the critical correction) | anchor, correction, tangent (2 useful; nothing critical or pinned missing) |
| held out | tangent, anchor, warning (2 useful) | anchor, warning, tangent (2 useful) |

Plain ranking reproduces the spike's released-ranker result exactly.
Reservation removes the misses it is designed for: no critical cue or pinned
item is left out. It does not make the remaining slot more useful. The
near-verbatim tangent still outranks the useful trace, which is a relevance
question for the embedder comparison, not for reservation.
