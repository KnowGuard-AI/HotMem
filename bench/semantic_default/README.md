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
from the #113 branch (package version still 0.2.7). `potion-base-8M` was
provisioned with `hotmem model fetch`, and its pinned checksums were verified.

| Embedder | Cold start median / max | Warm p50 / p95 | Serve RSS |
| --- | ---: | ---: | ---: |
| hash | 424.7 / 468.0 ms | 1.216 / 1.599 ms | 65.2 MiB |
| local-semantic (`potion-base-8M`) | 881.2 / 1154.2 ms | 1.439 / 1.801 ms | 152.3 MiB |

The semantic default roughly doubles cold start (about 456 ms more at the
median) and adds about 87 MiB of resident memory. Warm search is nearly
unchanged. A reconnect-heavy caller pays the cold-start cost on every new
process. That is the case for a resident daemon, not a reason to keep hash.

Ranking (top three; useful items counted out of three):

| Loop | Embedder | Plain | With `reserve_tags` |
| --- | --- | --- | --- |
| development | hash | tangent, trace, anchor (2; misses the critical correction) | anchor, correction, tangent (2; nothing missing) |
| development | semantic | tangent, trace, correction (2; drops the pinned anchor) | correction, anchor, tangent (2; nothing missing) |
| held out | hash | tangent, anchor, warning (2) | anchor, warning, tangent (2) |
| held out | semantic | tangent, offset, warning (2; drops the pinned anchor) | warning, anchor, tangent (2; nothing missing) |

Hash plain ranking reproduces the spike's released-ranker result exactly.
The semantic model fixes one miss and creates another: it surfaces the
critical correction but pushes the pinned anchor out of the top three in
both loops. Reservation removes both kinds of miss under either embedder.
Neither embedder makes the remaining slot more useful: the near-verbatim
tangent still ranks first in plain mode. That points to `reserve_tags` as
the safer recall contract under the new default, independent of which
embedder ships.
