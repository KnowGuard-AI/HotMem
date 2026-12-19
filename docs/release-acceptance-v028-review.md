# v0.2.8 Acceptance: review fixes #164, #165, #166, #168, privacy modes #160 and roadmap #113

This page maps each acceptance bullet to the tests or observed runs that support it,
and lists what was **not** verified. It is evidence for review readiness only.
The completed full CI matrix passed on code head `611acce`, including Windows 3.11–3.14. Later documentation-only commits trigger their own required checks; consult PR #172 for the live head status. The Claude live-session evidence below was captured at code head `78b5bc5` on PR #172's `codex/160-private-hosts` branch, based on `main` at `448a30e`.

- Branch `codex/hotmem-v028-review`, base `edbafd4` (merge of PR #170, #162/#163).
- Dates of all runs: 2026-12-12 and 2026-12-13 (UTC).
- Environment: macOS 27.2.1 arm64, Python 3.11.9 (uv, editable install) plus a
  Python 3.14 isolated run, Node 24, Docker Desktop 24.0.2 (aarch64).
- Product version is unchanged at `0.2.7`. No commit bumps the version or says
  `Closes #131`; that belongs to the final #131 release PR.
- Out of scope: #167 (event retention/purge, v0.2.9) and the rest of #131
  (#70–#72, #95, #97, #105, #106).

Test paths are relative to `tests/`.

## Review follow-up

The initial matrix below records the original implementation run. The
follow-up fixes and current disposition supersede earlier closure guidance:

| Issue | Follow-up evidence | Status |
|---|---|---|
| #164 | `test_recall_rolling_upgrade.py`, TypeScript client tests, the real Pydantic AI `TestModel` tool round trip, and LangChain foreign-history tests cover the review findings. Search now has a typed OpenAPI response. **Compatibility decision for 0.2.8:** typed untrusted `memory` results are the new default as an intentional pre-1.0 breaking change; `message` is opt-in and deprecated, with removal deferred to a later minor release. Upgrade the daemon before clients. | Locally verified; CI passed at code head `611acce`; keep open pending review and rollout. |
| #165 | `test_credential_boundaries.py`, MCP validation, and handoff prepare/verify tests cover exported tombstones, denial of raw attachments under restrictive policy, credential-bearing keys, traces, consent truncation, and validation diagnostics. | Locally verified for covered credential shapes and tested boundaries; CI passed at code head `611acce`; keep open pending review. Direct `allow` is unchanged. |
| #166 | Correction, delta and memory-view tests cover archive updates, restore with a matching predecessor tombstone, scoped ranking, withheld lineage, and caller-selected IDs that collide with inaccessible rows. | The scoped ID fix is locally verified; CI passed at code head `611acce`; keep open pending review. Other restore formats may require the matching tombstone in the receiver. |
| #168 | Scoped callers cannot see management bundle diagnostics. Ordinary hygiene does not initialize a sidecar; explicit private modes bind control metadata only (#160). | See `test_hygiene.py` and `test_explicit_mode_is_frozen_even_when_hygiene_is_first`. |
| #160 | See [private host output](#private-host-output) for real CLI sessions and separate boundary tests. | Partial: Claude startup and discovery, not provider-selected tool calls. Preserve file-backed mode sidecars; in-memory bindings do not survive restart. |
| #113–#117 | Contract suite exercises a daemon and stdio relay; it compares revocation, failure diagnostics, durable state and per-hit provenance. Handoff verifies the bytes it consumes and exposes recorded consent, not vendor approval. | Shared contract only; no new third-party platform qualified. |

After the #166 scoped-ID fix, 82 tests across memory views, corrections, session modes, platform contracts and credential boundaries passed; Ruff and whitespace checks passed. The Windows portability follow-up then passed 5 focused tests, Ruff, and the complete Windows 3.11–3.14 CI matrix at `611acce`.

Follow-up validation: Python 3.11 full suite 1,653 passed / 1 skipped;
the skipped semantic case passed with the cached model. Clean Python 3.13
`[dev,vector]` and Python 3.14 `[dev,mcp,okf]` full runs passed before the
last diagnostic fixes (1,577 / 27 skipped and 1,643 / 9 skipped respectively).
The affected suites passed again on the final code (90 / 5 skipped and 95).
A fresh adapter profile passed all 28 tests. TypeScript 15 passed and
typecheck/build passed. Rebuilt core wheel and sdist passed Twine, and an
isolated Python 3.12 installed-wheel smoke passed. Core dependency metadata
is unchanged; Pydantic AI and LangChain adapter requirements changed.
The repeated no-corrections scale benchmark measured p50/p95 23.94/24.45 ms
at 2k rows and 120.49/123.59 ms at 10k rows. It does not establish scoped
search latency bounds. Windows/GitHub CI and external host checks remain open.

## Traceability matrix

### #168: `GET /v1/hygiene` is read-only

| # | Acceptance bullet | Evidence | Status |
|---|---|---|---|
| 168-1 | Rows and event sequence/content unchanged across repeated authorized GETs on a disposable store | `test_hygiene.py::test_hygiene_get_never_changes_durable_state` captures every durable table (memories, events, store_meta, operation_ledger, tombstones, watermarks, bundle/handoff ledgers, sync checkpoints) before and after three GETs. It runs for no policy, read-write, read-only, namespace-scoped and management tokens, with 10,050 seeded events (above the old 10,000 trim) | Verified |
| 168-2 | Documented diagnostics still returned; repeated reads stable | Same test: identical bodies across repeats, with warnings, stats and counts present; an error-severity warning (missing backing file) is included. `test_events.py::test_hygiene_reports_warnings_without_emitting_events` | Verified |
| 168-3 | Restart and readback prove durable state unchanged | Same test: a fresh app on the same file returns the same body and the same durable capture | Verified |
| 168-4 | Deferred maintenance linked to #167 and outside the #131 exit | `docs/api.md`, `docs/daemon-and-management-ui.md` and the CHANGELOG state that the log grows until #167 | Verified by review |

### #165: credential redaction beyond named assignments

| # | Acceptance bullet | Evidence | Status |
|---|---|---|---|
| 165-1 | Google, Hugging Face and npm shapes in prose, JSON `value`, key-named fields, nested metadata and existing forms are removed, keeping the surrounding text | `test_redaction_165.py`: a 3 vendors × 6 contexts table over both engines; nested metadata; secret-named structured fields; existing prefixes; bearer-after-key. Boundaries: HTTP search, list and get in redact mode, including writer `source`; handoff package files in resume and archive modes; the verify gate on every payload file; truncation at an entry bound | Verified |
| 165-2 | Counts, repeat-scan stability, near-miss and ordinary text, bounded long input | Same file: exact mixed counts; idempotence for every kind and for structures; 8 near-miss strings unchanged; 8 adversarial units at 8 KiB and 128 KiB (scaling-ratio bound, < 2 s at 128 KiB); 1 MiB of mixed content < 10 s | Verified |
| 165-3 | Matched values never in logs or redaction reports | Every HotMem logger is captured during disclosure, handoff prepare/verify and MCP errors; coverage records carry `where/field/kind/reason/recoverable` only; MCP error text and trace lines are scrubbed | Verified |

Compatibility recorded in the CHANGELOG: `package_id` changes for inputs that
newly match, and an older package holding a newly detected shape now fails
`verify` (fail-closed). The golden handoff manifest and checksums are
unchanged.

### #164: recalled memories are untrusted data

| # | Acceptance bullet | Evidence | Status |
|---|---|---|---|
| 164-1 | Hostile text stays in a typed untrusted field with provenance and no privileged role, across API, client, MCP and supported adapters | `test_untrusted_recall_164.py`: library; HTTP with a session-envelope policy (provenance, source and namespace); Python sync and async clients; CLI `--json`; embedded MCP; relay MCP (forwarding checked); `handoff receive --query`. Adapters: Pydantic AI, AutoGen, Hermes, LangChain retriever and message history, CrewAI (`adapters/*/tests`, 26 passed). TS `client.test.ts` | Verified |
| 164-2 | Ordinary recall works; documented compatibility behavior tested | All existing recall tests pass; both retrieval-quality gates show no regression vs `bench/retrieval/wp3-*.json`; `result_format="message"` with `Deprecation: true` and 422 on unknown values; golden tests updated deliberately and naming the break | Verified |
| 164-3 | Never promoted to system/developer authority solely because retrieved | The default item has no `role`; `recall_system_prompt` no longer injects recall; LangChain history never builds a `SystemMessage`; `format_untrusted_context` escapes markup so recalled text cannot close the block | Verified (the consuming application still decides the channel; docs say so) |

### #166: current and historical memory views

| # | Acceptance bullet | Evidence | Status |
|---|---|---|---|
| 166-1 | Default view returns the successor; explicit history shows both with lineage and timestamps | `test_memory_views_166.py`: library, HTTP search, list and get, MCP embedded, Python client, CLI | Verified |
| 166-2 | Valid-time and recorded-time, same-identifier, conflicts, snapshot/delta replay, unchanged legacy records | Same file: `known_as_of` and `valid_as_of` in both views; the same-identifier rule; competing corrections; chain plus deletion; snapshot→hydrate; event replay; package+delta, including a broken-link rejection; legacy rows | Verified |
| 166-3 | No inference of inaccessible history through results or diagnostics | Same file: a successor shared without its predecessor (no ID, text or link in search, list, get or events, and `omitted_count` 0); a predecessor shared without its successor (not suppressed); fail-closed classification on a hidden predecessor (default view unaffected, history fails closed per #110); a caller key colliding with an inaccessible ID succeeds with a scoped ID, just like an unused key, while exact retries remain stable | Locally verified; CI passed at code head `611acce`; review pending |

Performance (`bench/store_scale`, hash, top_k 5, 30 repeats):

| Store | Base `edbafd4` p50 / p95 | Branch p50 / p95 |
|---|---|---|
| 2,000 rows, no corrections | 22.7 / 23.6 ms | 23.8 / 26.4 ms |
| 10,000 rows, no corrections | 116.4 / 149.3 ms | 121.2 / 129.7 ms |
| 11,000 rows incl. 1,000 corrections (diagnostic script), current vs history | — | 149.6 / 161.2 ms vs 149.3 / 157.6 ms |

The current view keeps the vector index and only reads correction-bearing
rows. The remaining 2–5% p50 difference at 2k–10k rows is within run-to-run
noise for this machine (single runs; not a stable estimate).

### #160: temporary/incognito session modes

| # | Acceptance bullet | Evidence | Status |
|---|---|---|---|
| 160-1 | Versioned host signal and path | [CLI observations](#private-host-output) and [explicit fallback](daemon-and-management-ui.md#private-session-modes-160) | Codex CLI 0.171.0 and Claude Code 2.1.292 were observed. Neither exposed a documented privacy signal to HotMem; explicit mode is required. Claude call metadata is recorded below. |
| 160-2 | Amnesia: no recall or session-derived writes via MCP, HTTP/SDK, hooks, compaction, reconnect or retry queue | `test_session_modes_160.py`: every read and mutation route returns 403 with an unchanged durable capture; relay lists no tools and never contacts the daemon; embedded MCP opens and creates nothing (also observed with the installed wheel); task-sync makes no daemon call and creates no retry queue across startup, write and compaction hooks and flush | Verified (code) |
| 160-3 | Read-only: authorized recall works, every mutation rejected, nothing of the session persisted in events, logs or queues | Same file: 15 mutation routes rejected before routing; durable capture and logs unchanged; relay hides write tools; task-sync recall on startup, compact and resume with no queue and no rows. Live Claude searches before and after compaction preserved the same durable state. | Verified (code and live read-only path) |
| 160-4 | Unauthorized namespace unreadable in read-only mode | `test_read_only_keeps_unauthorized_namespaces_unreadable` | Verified |
| 160-5 | Mode cannot change silently; hosts without a signal need explicit mode or are documented unsupported | `test_mode_is_frozen_for_the_session` (409 on change or drop; reconnect allowed); the hook mode comes from config, never the payload; the docs state that no host signal is mapped | Verified (code and docs) |
| 160-6 | Reproducible setup and observed app/version evidence | [Runbook](daemon-and-management-ui.md#disposable-private-session-check) and below | Verified for Codex CLI and Claude Code CLI, including a live Claude read-only tool call and manual compaction. |

#### Private host output

2026-12-17, macOS 27.2.1 (26B131), arm64. Base [#171](https://github.com/KnowGuard-AI/HotMem/pull/171)
`448a30e`; review rerun at code `5d446f4`, Python 3.11.9, installed 0.2.7 development
wheel with MCP 1.30.0, SHA-256
`ef0a88a0efe4d6ef2ea67c89faeb1917ec9f5446ba3d8e22165560387744eda2`.
The [previous run at 63a4fc1](https://github.com/KnowGuard-AI/HotMem/blob/3b729bd/docs/release-acceptance-v028-review.md#private-host-output)
is retained for comparison.
This section is the sanitized transcript. No provider or inference was used:
the actual CLIs sent synthetic prompts to a loopback HTTP 400 endpoint (exit
1 by design). Model names are request settings, not successful inference.
Codex app-server additionally ran actual thread-scoped tool calls without a turn.

| Host / mode | Provider / model / cost | Startup and relay | Scope, attempts and reconnect |
| --- | --- | --- | --- |
| Codex CLI 0.171.0 read-only | None / `gpt-5-mini` / $0 | GET 200, A only in outgoing request, five read tools | Two ephemeral app-server threads, same relay ID: search A only, B empty (both 200), hidden add explicitly called and rejected each time |
| Codex CLI 0.171.0 amnesia | None / `gpt-5-mini` / $0 | Empty context and tool list, zero daemon calls | Same three calls rejected twice; no daemon traffic |
| Claude Code 2.1.292 read-only | None / `claude-haiku-4-5` / $0 | Five read tools; add hidden, not invoked | Two launches with one UUID: allowed hook GET 200, outside hook GET 403, A only in outgoing request |
| Claude Code 2.1.292 amnesia | None / `claude-haiku-4-5` / $0 | Empty tool list, both hooks silent | Both launches: neither seed in outgoing request, zero daemon calls |

```text
SessionStart common keys: cwd hook_event_name session_id source transcript_path
Codex extra keys: model permission_mode; tools/call _meta: progressToken threadId
Claude server/discover _meta: protocolVersion clientCapabilities clientInfo (MCP namespaced)
initialize: capabilities clientInfo protocolVersion; candidate privacy env names: []
read-only: search_memories list_memories memory_health handoff_inspect handoff_verify
amnesia: []
store dump SHA-256 before and after every probe:
eb6e453c4d02f506e51320713863098b97f78ce7bc8b4cc42f3cc7900e63b436
daemon sidecar: 2 unrestricted seeds -> also 4 read-only including smoke
host sidecar: absent -> 4 read-only and 4 amnesia bindings
```

Hashes vary with fresh seeds. Rows and events unchanged; no queue created,
no session marker or token in scanned data, no recalled seed in adapter or
daemon logs or mode sidecars. Omitted and changed modes failed with
`session_mode_changed` on relay restart. The selected native Claude binary
launched directly; no loader repair or library replacement was needed.
No desktop GUI or provider-retention guarantee is claimed. The absence of a
privacy field on these paths is not a promise
about future hosts. See [Codex hooks](https://developers.openai.com/codex/hooks/),
[MCP](https://developers.openai.com/codex/mcp/), [Claude hooks](https://code.claude.com/docs/en/hooks)
and [Claude environment](https://code.claude.com/docs/en/env-vars).

#### Claude Code live read-only and manual compaction

On 2026-12-17, Claude Code `2.1.292` ran on macOS 27.2.1 (26B131) arm64 with
Python 3.11.9 against the disposable loopback HotMem store, using the Console
API login and model `claude-haiku-4-5`, strict MCP
configuration, explicit `read-only` mode, and only `search_memories` allowed.
Two model-selected search
calls returned the synthetic authorized record: one before and one after a
native `/compact`. Each MCP `tools/call` carried `_meta` keys
`claudecode/toolUseId` and `progressToken`; five read-only tools were advertised
and no write tool was available. `PreCompact` and `PostCompact` both fired with
`trigger=manual`; `PostCompact` received a 4,052-character summary, and
`SessionStart source=compact` reran the read-only hook successfully.

Both searches and lifecycle hooks returned successfully. The main store dump
SHA-256 stayed
`8e7c9231aae40f50ccafbaa6bda6e089908e308cfd50b85ec135b49781825bdf`; the
isolated session-mode sidecar gained only its `read-only` control binding. The
durable-state scan passed, with no retry queue and no session payload or token
in scanned logs/state. Claude Code's cumulative `total_cost_usd` estimate was
`$0.05762965`; each print invocation used a `$0.05` CLI budget estimate, and
the configured Console cap was `$0.20`. The temporary project
transcript was purged after the run, so no raw transcript is retained here.
This verifies HotMem's read-only handling through a real CLI model turn and
native compaction; it does not qualify Claude Desktop or make a claim about
Claude's own retention behavior.

For 160-2 through 160-5, `tests/test_session_modes_160.py` separately covers
synthetic compact/resume events, PostToolUse, flush, offline preflight and
replay, restart, embedded scope, HTTP and SDK. The live Claude run above adds
native lifecycle evidence for the read-only mode; the synthetic tests cover
amnesia and the broader rejection surface.
Malformed private inputs initially echoed via HTTP 422 and both MCP servers;
unknown tool names reached SDK warnings. Five new cases failed then passed.
Review added ten regressions: real stdio malformed envelopes (SDK root logger),
duplicate privacy headers, explicit restrictions on a first hygiene request,
and unrestricted startup bindings for embedded, relay and hook IDs. The probe
now requires actual discovery, exact hook outcomes and tool-level denials;
protocol errors do not count. `pytest -q tests/test_session_modes_160.py tests/test_cli.py tests/test_mcp.py`:
139 passed; MMVT3 and MMVT7: 7 passed.
`uv run --frozen --extra dev --extra mcp --extra okf --extra docs pytest -q --tb=short --show-capture=no -rs`:
1669 passed, one optional semantic model skipped. Ruff check and format check passed for `src/ tests/`.
For artifact reproduction, `uv build --wheel`, install the wheel with `[mcp]`
in a fresh `uv venv`, and use that interpreter for the runbook.

### #113 roadmap

| # | Acceptance bullet | Evidence | Status |
|---|---|---|---|
| 113-1 | Versioned registry with tier, version/date, boundary, permissions, fixture and omissions for every target | `docs/platform-registry.md`: every named target is listed, only the v0.2.7-evidenced Codex→Claude path holds a tier, and Hermes/OpenClaw rows are blocked on #70–#72 | Partial (structure complete; most rows not yet qualified) |
| 113-2 | Each claimed showcase reproducible from a clean environment, synthetic data, no HotMem cloud | No new showcase is claimed | Not started (external access) |
| 113-3 | Each path produces or consumes a verified package | `test_platform_contract_113.py` package path on 3 surfaces | Verified for the shared contract; per-platform pending |
| 113-4 | Shared MCP/CLI/HTTP contract tests | `test_platform_contract_113.py::test_http_cli_and_mcp_relay_agree_on_the_same_incident` | Verified |
| 113-5 | Docs distinguish native, sidecar, portable handoff and qualification-only | Registry tier table | Verified |
| 113-6 | Explicit failures: unavailable export, revoked permission, corrupt package, version drift, partial capture, unsupported fields | `test_each_failure_is_explicit_and_fail_closed_on_every_surface`, `test_revoked_permission_blocks_every_surface`, `test_partial_source_capture_is_explicit`; every case writes 0 rows | Verified |
| 113-7 | Restart/recall shown; walk/map where available, no graph database | `test_restart_recall_after_handoff`; walk/map (#105/#106) not available | Partial |
| 113-8 | No Grok entry beyond the exclusion; no unverified "seamless" | Repo docs search: Grok appears only in exclusions; "seamless" only in disclaimers | Verified |
| 113-H1…H6 | OpenCode, Pi, Goose, OpenHands qualification | Registry rows "Not yet qualified" | Not started (external access) |
| 113-L1…L4 | Lucid Loop items | Done in #169; `handoff receive --url` now reports `mode` and dispositions (`test_cli.py::test_handoff_receive_reports_the_same_shape_through_a_daemon`) | Verified |

#114 (Dots), #115 (Muse), #116 (open/local matrix) and #117 (managed matrix)
have no qualification runs. Their shared baseline (registry, contract, failure
cases) is in place; #116 bullet 7 is also blocked on #70–#72.

## Validation matrix

| Area | Command / check | Result |
|---|---|---|
| Required suite | `uv run pytest -q -ra` (3.11) | 1577 passed, 1 skipped (`HOTMEM_TEST_SEMANTIC_MODEL` unset); base 1456 passed, 5 skipped |
| 3.14 | Isolated 3.14: the six new acceptance files plus `tests/golden` | 172 passed |
| Windows | CI `windows-core` | Passed on code head `611acce` (3.11–3.14); check PR #172 for the live head status |
| Lint / format / lock | `ruff check src tests examples scripts adapters`; `ruff format --check`; `uv lock --check` | Clean |
| Types | `cd ts && npm run typecheck` | Clean (no Python type checker exists) |
| TS | `npm test`; `npm run build` | 14 passed; ESM 6.90 KB, CJS 7.82 KB, d.ts 4.72 KB |
| Docs | `hotmem openapi`; `mkdocs build --strict` | Pass; OpenAPI shows `result_format`, `view`, deprecated `correction_view` |
| Retrieval quality | `scripts/retrieval_eval.py` hash and local-semantic, compared with `bench/retrieval/wp3-*.json` | No regression |
| Vector path | `--with-editable ".[dev,vector,mcp,okf]"` (chromadb 1.5.9): `test_vector_index.py` + views + untrusted | 34 + 69 passed, 0 skipped |
| Adapters | Editable installs of 5 adapters; `ruff check adapters/`; `pytest adapters/` (3.11 only) | 26 passed. CI also runs 3.13 (not run locally) |
| Installed wheel | Clean 3.12 venv, wheel only: `hotmem --version` = 0.2.7; missing-`[mcp]` message; live `hotmem serve` smoke of #164, #168, #166, #160 (read-only and amnesia) and #165 redaction; then `[mcp]`: amnesia `tools/list` = `[]` and no mount created | All pass |
| Container | `docker build`; run; health; typed search item; read-only rejection | Pass |
| Dependency growth | `git diff origin/main` on `pyproject.toml`, `uv.lock`, adapter `pyproject.toml`s, `ts/package*.json` | No change |
| Artifact growth | Wheel 373,454 → 385,483 B (+12,029, no file-list change); sdist 645,043 → 682,554 B (+37,511, adds 5 test files); image 288,352,448 → 288,446,528 B (+94,080); `twine check` passes both | Recorded; no tests or bench data in the wheel |
| Secret hygiene | Synthetic tokens are built at runtime; tests assert they are absent from package files, responses and captured logs | Pass |

## Not verified / known limits

- **#160 (160-1, 160-6):** Claude print mode has no direct `mcp` tool-call
  subcommand. A successful model-selected search and examination of its call
  metadata still require a project Anthropic API credential and confirmed hard
  provider cap. Neither was available. Do not equate the real startup checks
  with this missing evidence. For the bounded follow-up only, use `prepare`
  and `claude` from the runbook once per mode with the same synthetic prompt,
  remove the loopback URL and placeholder, and supply only the capped project
  `ANTHROPIC_API_KEY` in the child environment. Do not use the reconnect loop.
  Keep `--max-budget-usd 0.10`, `claude-haiku-4-5`, 45 seconds, no reruns,
  search only, $0.20 combined hard limit. CLI checks alone are not a hard cap.
  Add `--output-format json`, extract only `total_cost_usd` from captured
  stdout, verify `tools/call` metadata and result flags against the matrix,
  then `check(before, marker)` and `stop()`. Never retain raw streams.
- **#160 freeze durability:** file-backed stores persist only mode bindings
  and session fingerprints. Reconnect must use a stable ID and keep the
  sidecar. In-memory stores cannot retain bindings after restart.
- **#166 visibility semantics:** for a caller who sees `a` and `d` but not `b`
  in a chain `a → b → d`, both `a` and `d` are current (no inference through
  a hidden row). For policy-enforced callers, an inaccessible or unused
  proposed correction ID takes the same path and maps to a stable
  caller-and-namespace-scoped storage ID. A visible legacy ID remains
  retry-compatible.
- **#164:** a label cannot make a model ignore instructions. The application
  must place the block in a non-privileged channel.
- **#165:** patterns cannot recognise every arbitrary secret. Direct
  self-owned access and no-policy stores still return stored text as written.
- **#113 / #114–#117:** no platform qualification runs (installs, models,
  accounts, devices or spend needed). Hermes/OpenClaw (#70–#72) are out of
  scope, which blocks closing #113 and #116.
- **Event log growth:** after #168 the log is unbounded until #167.
- **Windows 3.11–3.14 and adapters on 3.13:** covered by the completed CI
  matrix on code head `611acce`; consult PR #172 for the latest head's checks.
- **Carried from #170:** Linux rootless/SELinux and power loss are not tested.

## Historical review-time closure suggestion (superseded)

| Issue | Recommendation |
|---|---|
| #168, #165, #164 | Keep open pending review; latest completed CI passed at code head `611acce`; the #164 compatibility decision is recorded above |
| #166 | Keep open pending review; latest completed CI passed at code head `611acce` |
| #160 | `Refs`: close only after the live host runs |
| #113, #114, #115, #116, #117 | `Refs`: stay open |
| #131 | Never closed by this branch |

## Current v0.2.8 release disposition — 2026-12-19

The earlier closure suggestions above predate the merged WP02 work and the
retained-platform qualification PR. Current release evidence and limits are:

- [PR #173](https://github.com/KnowGuard-AI/HotMem/pull/173) is merged. Offline
  WP02 acceptance is recorded; its live Claude invocation was not run and is
  waived for v0.2.8 only. Provider compatibility remains unqualified.
- [PR #174](https://github.com/KnowGuard-AI/HotMem/pull/174) contains the
  retained Hermes, OpenClaw, Dots, Muse, and managed-platform boundary evidence.
  Its package entries distinguish tested local behavior from qualification-only
  status; no authenticated managed-agent invocation was performed.
- Native Windows operator use, Linux rootless/SELinux operation, and actual
  power-loss behavior were not validated. The supplemental WP25 work is assigned
  to #130; CI and simulated interruption are not substitutes.
- #113 is set to close when PR #174 merges. #131 remains open for the v0.2.8
  release cut and closes only through the final release PR and its successful
  merge/publication path.
