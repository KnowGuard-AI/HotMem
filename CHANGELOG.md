# Changelog

All notable changes to HotMem will be documented in this file.

Format follows [Keep a Changelog](https://keepachangelog.com/).

## [Unreleased]

## [0.2.8] - 2026-12-19

### Added

- **Private session modes (#160):** `X-HotMem-Session-Mode: read-only|amnesia`
  (Python `session_mode=`, `hotmem mcp --session-mode`, `hotmem task-sync
  --session-mode`, `HOTMEM_SESSION_MODE`). Read-only sessions recall within
  their existing policy and every mutation returns `403 session_read_only`;
  amnesia sessions perform no HotMem operation (`403 session_amnesia`), and
  amnesia MCP servers list no tools and never open a store or contact the
  daemon. Neither mode writes rows, events, ledger entries, task-sync retry
  entries or query text to logs. The daemon freezes the mode per session in
  memory and refuses a change with `409 session_mode_changed`. Recorded hosts
  (Codex CLI 0.171.0, Claude Code 2.1.292) document no private-session field
  for MCP or hooks, so private mode is explicit configuration, not automatic.
  Live host runs remain open; see `docs/release-acceptance-v028-review.md`.
- **Derivation lineage (#144):** Persist exact source references and opaque review
  data with derived memories. Inspect bounded current source state through the
  lineage endpoint, including unresolved inputs after a scoped restore.
- **Correction history (#143):** Record explicit supersession links, inspect
  both claim versions, and opt into correction-aware current and historical
  retrieval. Snapshot and interchange restore validate correction links.
- **Safe exposure defaults (#162):** `hotmem serve` binds loopback by default,
  the documented Docker run publishes on host loopback (`127.0.0.1:8711`), and
  any explicit remote or non-loopback bind refuses to start without an
  auth-enabled policy with usable credentials. Reloading a remote daemon cannot
  drop authentication. The container's internal wildcard bind is exempt only
  under `--container-listener`. See `docs/release-acceptance-162-163.md`.
- **Durable revocations (#163):** Caller and share approval revocations persist
  in a per-database `<db file>.revocations.json` beside the database and survive
  policy reload, daemon restart and restoring an older policy file. A legacy
  directory-wide `revocations.json` seeds every database in its directory and is
  kept as a marker older binaries refuse to start on; `:memory:` databases keep
  revocations in process only and report them as not durable. `POST /v1/policy/unrevoke`
  (`hotmem policy unrevoke`) is the explicit clearing path. Persistence is
  atomic and fails closed, and management-only `policy.*` audit events record
  revoke, unrevoke and persistence failure without credential values.
- **Temporal memory retrieval (#142):** Assert when a fact applies and when it
  was recorded. Exact recall and search accept either or both time selectors.
  Snapshots, interchange, legacy swap files, and event replay preserve the
  assertions. See the [temporal API contract](docs/api.md#temporal-retrieval-142).
- **Search tag filters and reserved slots (#113):** `tags` keeps memories
  carrying any of the given tags; `reserve_tags` gives memories carrying any of
  them the first result slots and marks each result `reserved`. Both are
  opt-in on the CLI (`--tag`, `--reserve-tag`), HTTP, MCP and Python clients,
  never change scores, and respect every other filter and caller policy. See
  [tag filters and reserved slots](docs/retrieval-quality.md#tag-filters-and-reserved-slots-113).
- **`hotmem handoff receive` (#113):** verify, hydrate and optionally search a
  handoff package in one process, against `--db` or a running daemon
  (`--url`), with one JSON report. Separate verify, hydrate and search CLI
  calls each paid process start-up, store opening and embedder loading; the
  KnowB Lucid Loop spike measured roughly 60–80 ms per step for that.
- **Semantic-default qualification bench (#113):**
  [`bench/semantic_default`](bench/semantic_default/README.md) measures cold
  start, serving RSS, warm search latency and labelled ranking per embedder.
  Both embedders are recorded. Compared with hash, `potion-base-8M` roughly
  doubles cold start (881 ms against 425 ms median) and adds about 87 MiB of
  serving RSS (152 MiB against 65 MiB). Warm search is nearly unchanged
  (1.44 against 1.22 ms p50). On plain ranking it catches the critical
  correction that hash missed, but it drops the pinned anchor from the top
  three in both loops. `reserve_tags` restores the anchor and leaves no
  critical or pinned item missing under either embedder.
- **Retained platform showcases (#70–#72, #113–#115, #117, #154):** Hermes
  exercises its public MemoryManager lifecycle; OpenClaw demonstrates scoped
  preview/select and sidecar recall; Dots and Muse demonstrate verified local
  package stop boundaries. The compatibility registry marks managed targets as
  qualification-only where appropriate. No authenticated managed-agent call,
  vendor transfer, or native Dots/Muse retrieval is claimed.

### Changed

- **Versioning after v0.3.0:** planned feature releases will advance the minor
  number (`0.3.0` → `0.4.0` → `0.5.0`). Patch releases such as `0.3.1` are
  reserved for fixes, documentation, and essential housekeeping. See
  [release and versioning policy](docs/release-and-versioning.md).
- **BREAKING: the current claim view is the default (#166):** search and list
  (HTTP, Python and TypeScript clients, embedded and relay MCP, `hotmem
  search`, `handoff receive --query`, task-sync recall) no longer return a
  version that a visible correction supersedes. `view="history"` returns every
  version. Items and rows carry `current`, plus `supersedes` /
  `superseded_by` when there is visible lineage; `GET /v1/memory/{id}` returns
  the same fields and envelopes add `view`. `correction_view` remains as a
  deprecated alias. Lineage only uses versions the caller can see: a hidden
  correction never hides its predecessor, links to hidden versions are removed
  from list rows, get and event payloads, superseded rows are not disclosure
  omissions, and fail-closed policy on a superseded version no longer fails a
  default read. Under caller policy, `version_id` is an idempotency key and
  HotMem derives a caller- and namespace-scoped storage ID for unseen or
  inaccessible proposed IDs, so a hidden global collision follows the same
  success path as an unused key. Existing visible correction IDs remain
  retry-compatible; changed content for the same key returns
  `409 version_id_unavailable`. Delta apply validates correction links like
  snapshot restore. The current view
  keeps the vector index and only reads correction-bearing rows, so stores
  without corrections take the existing search path. Deleting a correction
  still makes its predecessor current. **Migration:** pass `view="history"`
  (or `correction_view=false`) where the old all-versions list was intended.
- **BREAKING: recalled memories are untrusted data (#164):** search results
  from HTTP, the Python and TypeScript clients, embedded and relay MCP, the
  CLI and `handoff receive --query` no longer carry `"role": "system"`. Each
  item is `{"type": "hotmem.memory", "trust": "untrusted", ...}` with its
  `memory_id`, writer `source`, `namespace`, `provenance` (or `null`) and
  `tags`; the envelope adds `result_format`. Stored text can no longer claim
  system authority just because it was retrieved. **Migration:** render
  results with `hotmem.client.format_untrusted_context()` into a user turn or
  tool result. `result_format="message"` (`--result-format message`,
  `resultFormat: "message"`) temporarily restores the old role, still marked
  untrusted, with a `Deprecation: true` header; it is planned for removal in a
  later minor release. Adapters: Pydantic AI `recall_system_prompt` is
  deprecated and no longer injects recall (use the `recall_memories` tool);
  AutoGen `add_context` and Hermes `prefetch` return the delimited block;
  LangChain retriever metadata carries `trust`/`provenance`, and the message
  history keeps stored human/AI roles in insertion order and never builds a
  `SystemMessage`. Disclosure redaction now covers `source` on search and get.
  This is an incompatible change in a pre-1.0 release; see
  [docs/api.md](docs/api.md#migrating-from-role-system-results-164).
- **Default embedder is `potion-base-8M` (#158):** New HotMem runtime use
  (CLI, `HotMemRuntime`, the HTTP app, MCP and the playground) embeds with the
  pinned local `potion-base-8M` model through `model2vec` (`local-semantic`).
  `model2vec==0.10.0` moved from the optional `[semantic]` extra into the
  standard requirements. `hotmem[semantic]` remains an accepted, empty extra.
  The model artifact stays pinned by Hub revision and file checksums and is
  provisioned only by `hotmem model fetch`. A missing or unverified model stops
  startup with that instruction; HotMem never downloads it implicitly and
  never falls back to hash. The Docker image provisions it at build time.
- **Hash is an explicit legacy choice (#158):** select `hotmem-hash-v1` with
  `--embedder hash` or `HOTMEM_EMBEDDER=hash`. Low-level primitives called
  without an embedder keep hash semantics.
- **Existing hash-backed stores are preserved (#158):** without an explicit
  embedder, HotMem refuses a store holding vectors from another embedding
  space and leaves it unchanged. The error names both choices: keep it on hash
  with `--embedder hash`, or convert it with `hotmem reembed --db PATH`.
  Re-embedding changes only derived vectors and is reversible with
  `--embedder hash`. Explicit selections proceed with a warning for
  lexical-only rows. Hash snapshots keep their descriptor: a default restore
  rebuilds vectors and reports `embedding_rebuilt`, while `--embedder hash`
  reuses them. See
  [existing hash-backed stores](docs/retrieval-quality.md#existing-hash-backed-stores-and-re-embedding).
- **Default model location is verified-only (#158):** the default embedder
  loads only the checksum-verified `hotmem model fetch` artifact. A
  hand-provisioned artifact at that location is refused; pass it with
  `--embedder-model-path` instead.
- **External benchmark profile:** Future HotMem capability comparisons use both
  Memory Arena and LongMemEval with the pinned local `potion-base-8M` semantic
  profile, which is also the runtime default since #158. Benchmark runs still
  select it explicitly. Neither external suite was run for #158.

### Fixed

- **Credential redaction beyond named assignments (#165):** one shared engine
  now serves handoff, daemon disclosure (search, list, get, hydrate, events,
  export) and MCP error text. It adds Google (`AIza`), Hugging Face (`hf_`) and
  npm (`npm_`) shapes to `prefixed_credential` in prose, JSON `value` fields
  and nested metadata. Secret-named structured fields (`client_secret`,
  `accessToken`, `{"name": "NPM_TOKEN", "value": ...}`) redact their values as
  `api_key`. `token: Bearer <jwt>` no longer leaks the JWT. Every pattern is
  bounded, so long adversarial input stays near-linear. Handoff packages also
  redact file-reference notes and paths, memory identifiers and tags, the
  session label and the consent statement; `verify` gates all of them, and
  entry truncation never splits a credential. Reports and logs carry kinds,
  never values. **Compatibility:** `package_id` changes for inputs that newly
  match; an older package holding a newly detected shape now fails `verify`
  with `secret_content`; `max_tokens`-style fields are no longer redacted.
  Patterns cannot recognise every arbitrary secret.
- **`GET /v1/hygiene` is read-only (#168):** the endpoint no longer appends
  `hygiene.checked`/`hygiene.warning` events or trims the event log to the
  newest 10,000 entries for write-capable or unauthenticated callers. The
  diagnostic response is unchanged and repeated reads are stable. Because the
  trim was the only production retention path, the event log now grows until
  the explicit, authorized maintenance action in
  [#167](https://github.com/KnowGuard-AI/HotMem/issues/167) (v0.2.9) exists. A
  GET no longer advances `trimmed_through_seq`, so it cannot invalidate replay
  cursors (`stale_base`) or mark the vector index stale.
- **`--mount` with `--db` (#113):** v0.2.7 `serve` refused the pair outright,
  even when `--db` (often a global `HOTMEM_DB`) named the mount's own
  `hotmem.sqlite`. That redundant pair is now accepted and the mount is
  served. A `--db` naming any other store is refused by both `serve` and
  embedded `mcp`, and the error says whether each value came from a flag or
  the environment. Previously embedded `mcp` silently ignored a conflicting
  `--db`. **v0.2.7 users:** pass only `--mount DIR`, or unset `HOTMEM_DB`.

## [0.2.7] - 2026-11-04

### Added

- **Persistent shared daemon & multi-client routing (#109, #112):**
  `HotMemRuntime`, exclusive single-writer `StoreLock` with automatic stale-lock
  recovery, and unified `--url` / `HOTMEM_URL` routing across CLI, MCP
  (`hotmem mcp --url`), Python SDK (`HotMemClient` / `AsyncHotMemClient`), and
  TypeScript SDK (`@hotmem/client`).
- **Scoped runtime disclosure & policy management (#110):**
  Credential-bound namespace/operation/`ShareApproval` authorization, pre-ranking
  candidate filtering with exact post-filter ANN fallback, secret/PII and
  classification disclosure controls (`allow` / `redact` / `omit` /
  `fail_closed`), host-path redaction, and runtime revocation/reload
  (`POST /v1/policy/revoke`, `POST /v1/policy/reload`, `hotmem policy revoke|reload`).
- **Explicit session/harness attribution & canonical tags (#111):**
  `hotmem-session-v1` provenance envelope (`caller_id`, `harness_id`,
  `session_id`, `source`, `namespace`, `store_id`), canonical `tags`
  (`model:*`, `project:*`, `org:*`), writer attribution preservation on recall
  and deduplication, and scoped activity events (`GET /v1/events`).
- **Minimal detachable management interface (#112):**
  Scoped service, store, client, permitted activity, and permission state in
  `GET /v1/health` (policy mode), `hotmem status --url` (`--json`), and
  `hotmem playground --url` with stdlib terminal fallback, truthful poll/event
  freshness (`poll_and_event_observed`, `recorded_events`), authorized operations
  (`hygiene`, `search`, `revoke`, `reload`), disconnect/reconnect tracking with
  `runtime_generation` rotation detection, and close/reopen lifecycle independence.
- **Native Claude Code & Codex CLI task synchronization (#125):**
  `hotmem task-sync --adapter claude-code|codex` lifecycle hooks, deterministic
  `list_memories` MCP tool and `GET /v1/memories` exact-identifier recall,
  cross-process `seq` tie-break ordering, and durable hook outbox
  (`task-sync-outbox.jsonl`) with idempotent replay.
- **Portable mount identity & replay cursors (#94):**
  Distinct `mount_id`, `replica_id`, `history_id`, `runtime_generation`, and
  `store_id` contracts with opaque `hmc1` v1 replay cursor verification
  (`base_snapshot_mismatch`, `history_mismatch`, `cursor_out_of_range`,
  `history_truncated`).
- **Replay-safe state mutations & tombstones (#98):**
  `memory.updated`, `memory.deleted`, and `memory.forgotten` events, durable
  `memory_tombstones` table (store schema v7), idempotent replay, and read-side
  non-mutation invariance across `search`, `get_memory`, and `hydrate`.
- **Complete Memory Record v2 portable state (#99) & namespace-safe identity (#100):**
  27-field `MEMORY_FIELD_INVENTORY` (`preserve` vs. `derived`/`local_only`)
  round-trip across Snapshot v2 and interchange packages, and namespace-scoped
  logical identity `(namespace, content_hash)` (store schema v6).
- **MCP snapshot/hydrate dispatch & Windows qualification (#121):**
  Shared Snapshot v2 and JSONL/JSONL.GZ format dispatch across CLI/HTTP/MCP and
  built-wheel Windows lifecycle qualification.

### Changed (snapshot identity & daemon contracts)

- Snapshot v2 `snapshot_id` is now a canonical semantic digest
  (`snapshot_id_version: 2`, `hotmem-snapshot-id-v2`) over the 27 portable
  fields from `MEMORY_FIELD_INVENTORY` (#99), file-reference state, and the
  semantic namespace scope (#96). Reordering records or JSON keys, attachment
  bundling, packaging timestamps, and regenerated embeddings do not change it;
  legacy content-hash-list manifests stay verifiable under an explicit v1
  compatibility rule.
- Manifests now declare `snapshot_id_version`/`snapshot_id_algorithm`; a
  declared `state_fingerprint` is verified even without a replay cursor.
  `hmc1` v1 cursors are unchanged, and clone bindings persist the base
  snapshot's semantic scope so lineage comparison reproduces v2 ids.
- Policy-enforced writes now require `X-HotMem-Session-Id`
  (`400 session_required`).
- Out-of-scope memory ids return `404` (never `403`), removing an existence
  oracle.
- Scoped `/v1/health` omits `db_path`, distinguishes `verified_empty`,
  `ready`, and `empty_scope`, and requires the `read` operation.
- `/v1/bundles` and `/v1/discover` require management authority.
- Duplicate writes return the existing `memory_id` with `deduplicated: true`
  and record a `memory.deduplicated` event (previously silent).
- Snapshots/packages record `scope`, `exported_count`, and `omitted_count`;
  scoped exports redact host/database paths.
- Store identity is persisted; a conflicting `--store-id` against the policy
  or stored identity fails startup.
- `/v1/events` cursors advance over invisible events instead of ending the
  stream.

### Security

- Daemon mode authenticates before disclosing the store id, and scoped
  callers no longer receive other namespaces' records, counts, diagnostics,
  events, or absolute store paths (#109, #110).
- Hydration is namespace-scoped and fails closed before any write; daemon
  filesystem paths (`snapshot`, `hydrate`, `handoff *`, `discover`) are
  confined to the base directory; SQLite artifacts are rejected through the
  HTTP boundary (#109).
- Request-body `source` attribution can no longer impersonate another
  caller's bound source (#111).

### Fixed

- Decode percent-encoded local file URIs so spaces, Unicode, and literal
  percent signs round-trip through file-backed reads and checksums (#121).
- Synchronize the editable root-package version in `uv.lock` with the release
  version (#121, #112).
- Preserve checksummed source fixtures on Windows Git checkouts and make
  fixture encoding/newline/path expectations explicit (#121).

## [0.2.6] - 2026-10-21

### Fixed

- Snapshot v2 writes the exact UTF-8/LF bytes used for manifest hashes and sizes,
  avoiding Windows CRLF checksum failures during restore (#118, #119).
- Portable UTF-8/LF snapshot and swap I/O, Windows file URI resolution and path
  confinement, directory fsync handling, and temporary-file descriptor ordering
  in interchange operations (#119).
- Regression coverage for snapshot byte integrity, corruption rejection,
  Unicode, repeat hydration, and compatible embedding reuse (#119).


## [0.2.5] - 2026-09-17

### Added — session handoff showcase: Codex → HotMem → Claude (#101)

- **`hotmem-handoff-v1` package contract** (docs/okf/handoff-v1.md): one
  canonical, self-describing package — a versioned manifest (identity, mode,
  counts, per-file SHA-256, consent record, selection scope, compatibility,
  limits, and the full coverage/omission/redaction report), an ordered
  `session.jsonl` stream, `memories.jsonl` records in the existing
  interchange format, and a bounded `resume-brief.json`. Content-derived
  `package_id` (the interchange `logical_id` algorithm) stays stable across
  re-prepares; `handoff_id` identifies each prepare. Payloads are
  byte-stable, proven by committed goldens whose masked manifest itself
  verifies.
- **Source adapter with explicit selection + consent** (`codex-export-v1`
  documented local export format): consent is required and checked BEFORE
  any session content is read; session selection must match the envelope;
  hidden prompts are policy-denied and never read; unsupported fields are
  listed, never silently dropped; bounds truncate or cap with omission
  records and never crash; malformed sources fail closed with line-numbered
  diagnostics. Durable memories map to deterministic interchange records
  with handoff provenance.
- **Deny-by-default redaction** (layer 2 patterns: api-key/token/password
  assignments with the name kept visible, bearer tokens, PEM private keys,
  vendor-prefixed credentials → `[REDACTED:<kind>]` with records carrying
  the secret KIND and location only, never the value) plus a layer-3 output
  gate that re-scans briefs, entries, and error strings — and a
  bracket-excluded value charset so the engine's own placeholder can never
  re-match.
- **Bounded deterministic resume brief**: goal, decisions, commitments,
  unresolved questions, next actions, historical tool activity explicitly
  marked "do not re-run", files, and the durable-memory index — every item
  linked to its source entry id; trims least-important items first under
  the char budget.
- **Resume vs archive modes**: resume bounds the turn stream to head/tail
  windows with omission records; archive keeps the full ordered stream —
  demonstrably different packages, never inferred at the target.
- **Fail-closed verification and read-only inspect**: manifest schema
  ceiling, path confinement via `confined_relpath` (traversal + symlink
  escapes), size/digest checks, record-count checks, entry schema with
  duplicate-id and seq-order enforcement, interchange validity plus 64-hex
  `content_hash` strictness, provenance consistency, coverage arithmetic,
  content-derived `package_id` recomputation (tampering fails closed even
  with refreshed checksums), and the secret gate as a package invariant.
  `inspect` reports the full criterion-11 field list and degrades to a
  structured failure block on invalid packages.
- **Atomic idempotent hydration**: verify → ledger check → one transaction
  (memories + exactly one resume-brief record, a normal interchange record
  at `handoff/<label>/resume-brief`, so it is retrievable through the
  UNMODIFIED search path) → additive `handoff_ledger` row
  (user_version 5) + one `handoff.applied` event → commit. Insert-only;
  unrelated state preserved; content-hash identity dedupes shared memories
  across packages; repeats are true no-ops (`already_applied`, zero
  writes, zero events, identical fingerprint); mid-transaction failures
  roll back to state-equivalent targets.
- **One implementation, three surfaces**: `hotmem handoff
  prepare|verify|inspect|hydrate` (CLI), `handoff_prepare/inspect/verify/
  hydrate` MCP tools (consent is a REQUIRED argument — no host can capture
  a session implicitly), and `/v1/handoff/*` HTTP endpoints (409 with
  structured `error/reason/file/expected/actual` bodies; 400 on missing
  consent before anything is written).
- **Showcase walkthrough** (`examples/handoff_showcase/`): clean-room
  runbook + script — no cloud account, network, provider secret, or manual
  database editing — proving retrieval of the brief and durable memories
  through the normal search path with source ids visible, plus the support
  matrix and explicit limitations (documented `codex-export-v1` adapter
  boundary, no native transcript restoration, no cloud/encryption/
  multi-writer, tombstone limitation until #98).
- **Packaging fix**: restores the `[mcp]` extra accidentally dropped in
  #38 (CI already references it) — un-skipping the MCP test suites in CI
  and unmasking the #104 health `embedding` block, whose golden lock is
  updated here, plus a broken-since-ship embedder-injection test now
  exercising the real singleton wiring with proper isolation.
- **Golden proofs**: committed handoff package goldens (byte-stable
  payloads; masked manifest verifies), MCP tool-list/schema additive
  updates, migration version pins to user_version 5, and the end-to-end
  acceptance mirror including the no-second-source-of-truth proof —
  hydrated rows re-export through the EXISTING interchange writer and the
  clone verifies.

### Added — portable embeddings, lossless annotations, gated reranking (#78/#79/#80)
- **Portable embedding boundary (#78).** `Embedder` protocol + immutable
  `EmbeddingDescriptor` whose canonical key persists as the record
  `embedding_model` (the hash default stays exactly `hotmem-hash-v1`: zero
  migration, existing packages valid). Descriptor-based compatibility:
  equal dimensions never establish compatibility; absent legacy fields keep
  hash semantics; blobs are validated for length, finite values, and
  normalization policy. Rehydration reports reused/rebuilt/missing/failed
  dispositions; rebuilds stamp the active descriptor, provider failures
  preserve the canonical record. The runtime embedder injects through every
  write/search/hydrate/reindex path (CLI `--embedder`/`--embedder-model-path`
  + env fallback, validated before serving; sanitized descriptor in
  `/v1/health`). Mixed-space safety: foreign-descriptor rows score zero
  cosine and still surface lexically; the vector index stamps its marker
  from the active descriptor and reads stale across embedder switches. One
  optional local semantic adapter (`[semantic]` extra, model2vec) loads an
  explicitly provisioned, pinned local artifact — never downloads.
  Committed evidence (`bench/retrieval/semantic-local-m2v.json`,
  potion-base-8M): the #77 66.7pp semantic gap closed at zero lexical cost
  (Recall@5 0.333 → 1.000, lexical parity 1.000), MRR@5 0.537 → 0.882,
  nDCG@5 0.586 → 0.925, clone equivalence 1.000 under the semantic space.
- **Lossless annotation envelope (#79).** Reserved `metadata.annotations`
  envelope (schema 1): namespaced items with pinned ids, confidence bounds,
  local evidence references (resolved against package + target, forward
  references supported, dangling = actionable errors) and external URIs
  (preserved verbatim, never fetched). Unknown namespaces/keys preserved
  losslessly; malformed known structure fails with actionable errors
  (400 on `/v1/add`, counted-invalid records on interchange paths). Limits:
  128 KiB, 1000 items, depth 8. Deterministic merge on every
  content-hash-duplicate path — the case that silently dropped
  annotation-only changes: disjoint items combine, same-id/same-content
  replays are no-ops, same-id/different-content is an explicit conflict
  retaining both versions; never last-write-wins. Annotation-only delta
  changes ride the existing CAS. Contract: `docs/okf/annotations-v1.md`;
  reference fixture: `bench/annotations/mapping-fixture.json`.
- **Gated reranking (#80).** `Reranker` protocol + deterministic bounded
  MMR (evidence-driven lambda 0.5, pool 50) behind
  `--reranker`/`--reranker-lambda`/`--reranker-pool` (default off — the
  default ranking is byte-identical to the single-stage path). Invalid or
  failing reranker output falls back to the first-stage order; selection
  never enters canonical identity. The gate evidence
  (`bench/retrieval/post-p2-gate-80.md`) reads: diversity duplicate-slot
  rate 0.300 hash / 0.400 semantic, both above the 20% gate. Measured
  outcome (`bench/retrieval/rerank-mmr.json`): 0.400 → 0.167, clone
  equivalence 1.0 under the reranker, bounded overhead (~13ms p50 at
  50-pool/256-dim), and the documented recall allowance (overall Recall@5
  1.000 → 0.885; lexical parity unchanged).
- Compatibility matrix (#78/#79/#80): every transfer format × embedder
  scenario, canonical-vs-derived independence, and idempotent replay —
  including a fix for delta records whose embeddings were serialized as
  python reprs, forcing rebuilds on every same-space apply.

### Changed — reconciled #80 duplicate-slot gate denominator (#77/#80)
- The #77 guide read the 48-query aggregate duplicate-slot rate (7.5%) while
  the `near_duplicate_diversity` category — where the near-duplicates
  actually live — reports 30.0%. Reconciled: #80's entry gate reads the
  `near_duplicate_diversity` category (the category that measures duplicate
  occupancy), with the aggregate reported for context; when the category is
  absent the aggregate governs. The semantic-first recommendation rule is
  unchanged and both denominators are pinned by hand-calculated tests;
  `baseline.json` regenerated with one additive measured field (identical
  metric values). #80 is re-evaluated only after #78 lands, via a committed
  post-#78 report; until then it stays open.

### Added — deterministic retrieval evaluation harness (#77)
- `scripts/retrieval_eval.py` + `bench/retrieval/{corpus,queries,baseline}.json`:
  one offline command measures Recall@1/5, MRR@5, graded nDCG@5, negative-query
  false-positive rate, duplicate-slot rate, per-category metrics, clone
  equivalence (verified package -> clean hydration, per-query drift),
  latency p50/p95, package verify/hydrate throughput, and fresh-process
  cold start — all through the production ingest/search path, never a
  copied ranking formula. 60 synthetic memories / 48 graded queries cover
  all eight required categories with frozen clocks and deterministic bytes.
  Committed baseline from the unchanged stack is CI-guarded; the
  deterministic recommendation rule measured a 66.7pp semantic-vs-lexical
  Recall@5 gap (clone equivalence 1.0, duplicate slots 7.5%) pointing at
  #78. docs/retrieval-quality.md explains interpretation and limits.

### Added — verified incremental sync implementation (#73)
- `hotmem delta produce|apply` and `hotmem.interchange.delta`: verified
  one-way incremental transfer. The producer diffs a verified base package
  against current canonical state into deterministic compare-and-swap
  upserts (byte-stable, plain or gz); the applier verifies everything
  before any write, applies in one transaction with the sync checkpoint
  and a `sync.applied` receipt event, skips already-applied operations
  (idempotent replay), and reports every conflict (base_missing,
  state_divergence, id_reuse, invalid_record) with expected/actual
  fingerprints and recovery instructions — a conflicted or failing apply
  leaves the target byte-identical.
- New `interchange.fingerprint` state fingerprints (versioned, documented
  exclusions) detect every sync-relevant mutation including promotion
  transitions — which now round-trip through clone packages, deltas, and
  v2 snapshots (previously a clone silently resurrected archived memories
  as HOT).
- Event-log correctness fixes: `replay(after_seq=...)` honors its cursor
  (was silently restarting at 0); `replay_into` batches inserts and
  reports actually-applied counts; `memory.created` payloads carry the
  full canonical column set. The tested boundary stands: non-server
  ingestion emits no per-record events, so v1 sync uses verified state
  comparison, not event replay.
- `bench/sync/`: delta apply of a 1% change set costs ~10-30ms at ~0.06MB
  peak vs 0.22-1.07s at 5.7-7.5MB for the re-clone fallback (~20x faster,
  gap widens with store size); idempotent replay is nearly free; zero
  embedding calls across every scenario.
- End-to-end gate: wiki -> JSONL -> instance -> base package -> mutations
  -> delta -> receiver convergence (state + retrieval parity) -> repeat
  apply loads zero -> diverged receiver recovers via whole-brain clone.

### Added — verified incremental sync contract (#73)
- Added `docs/okf/delta-v1.md` — the normative `hotmem-delta-v1` contract:
  verified one-way incremental transfer built on the interchange clone
  format. Compare-and-swap upsert operations with per-record state
  fingerprints ([versioned exclusions](docs/okf/delta-v1.md)), explicit conflict
  taxonomy, no inferred deletion or tombstones in v1, atomic
  checkpoint/receipt commits, and whole-brain clone-and-restore as the
  recovery path.

### Added — deterministic OKF wiki importer (#68)
- `hotmem import --from okf <bundle-dir> [--out review.jsonl]` converts a
  Google Open Knowledge Format v0.2 bundle (markdown pages with YAML
  frontmatter) into deterministic, reviewable HotMem interchange JSONL —
  validated against the authoritative specification
  (GoogleCloudPlatform/open-knowledge-format) and a vendored slice of the
  public `acme_retail` fixture bundle (Apache-2.0) plus synthetic
  edge fixtures.
- Every page becomes one record: identifier = concept path, fact_text =
  body, fact_summary = description/title, SHA-256 source hash, namespace,
  tags, trust tier (§5.3), status/staleness, temporal provenance
  (generated/verified/sources/usage_window, with the v0.1 `timestamp`
  fallback), and normalized link relationships. Same bundle ⇒ byte-identical
  JSONL. Raw sources stay distinct from compiled knowledge (`references/`
  marked, never fetched). Safety envelope: 16 MiB per-file cap, PyYAML
  safe_load only (new `okf` extra), symlink/root confinement, zero network,
  malformed pages warn + skip.

### Added — verified clone packaging and restore (#69)
- `hotmem snapshot --file <dir> --package [--gz]` writes a
  `hotmem-interchange-v1` package: versioned manifest (record_count,
  logical_id, file + decompressed digests, source identity, embedding
  compatibility block) plus a canonical JSONL or byte-stable gzip payload
  (mtime=0). Publish is atomic (staging dir + rename); equivalent contents
  always share the same logical identity regardless of compression, order,
  or export time.
- `hotmem hydrate --file <dir>` dispatches packages to a verify-then-hydrate
  restore: verification (files, sizes, digests, record counts, schema,
  manifest path confinement) completes before any write; the restore runs in
  one transaction — corrupted or truncated packages leave the target
  byte-identical. Compatible embeddings are reused (zero re-embeds),
  incompatible ones re-embed from text, and records without usable text are
  reported as `invalid` and never stored. Repeat restores load zero records.
- `hotmem verify <dir>` verifies packages and Snapshot v2 directories with
  structured diagnostics; `/v1/hydrate` maps verification failures to 409
  (`package_verification_failed` + reason/file/expected/actual); `/v1`
  `/v1/snapshot` gains `package`/`gz` booleans; TS client
  `snapshot(file, {package, gz})`.
- Reproducible end-to-end example: `examples/company-brain-restore/`
  (README + `restore.sh`) — wiki → JSONL → source instance → package → clean
  instance → idempotent repeat. `docs/agent-memory-portability.md` documents
  the clone workflow.

### Changed — one shared record pipeline across all readers (#67)
- New `hotmem.interchange` package (canonical serialization, digests,
  record normalization/validation, embedding compatibility) is the single
  path behind legacy JSONL/GZ, Snapshot v2, SQLite hydration, bundles, and
  packages. Field preservation is unified: namespace, tier, tags,
  fact_summary, provenance, TTL, file-backed references, and unknown
  top-level keys (preserved under `metadata._interchange_unknown`) now
  survive every round-trip; Snapshot v2 embeddings are compatibility-checked
  before reuse instead of blindly decoded.
- Hydration results report `loaded` / `skipped_dupes` / `invalid` across
  CLI, API, MCP, and the event log (additive — existing callers unaffected).
- Structural performance: exports stream (`iter_rows`, hash-while-write)
  and dedup is database-backed (chunked batch lookups) — no per-record
  commits, no full destination hash-set loads, bounded batches everywhere.
  Benchmarks vs main at 10k/50k/100k records (`bench/interchange/`):
  memory peaks fall from 226–273 MB to a flat 2–4 MB at 100k (~60–70x)
  with comparable throughput; stored-embedding restores make zero embed
  calls. Some restore paths trade throughput for the new contract
  semantics (details + tables in `bench/interchange/README.md`).

### Fixed — Snapshot v2 documentation accuracy (#67)
- `docs/snapshot-v2.md` now matches the implementation: manifest key is
  `file_backed_references` (with the historical `file_references` read-alias
  noted), the manifest example includes the informational `created_at` /
  `hotmem_version` fields, record examples include `ttl_seconds` / `namespace`
  / `tier` / `tags` (which now round-trip), the determinism section no longer
  overclaims byte-identical `manifest.json` (wall-clock informational fields
  are excluded from checksums and identity), the legacy section states the
  actual legacy embedding field (`embedding_b64`, vs v2's `embedding`), and
  the hydration section documents the shared embedding-compatibility rule,
  loaded/skipped_dupes/invalid semantics, path confinement, and batched
  database-backed dedup.

### Added — company-brain interchange contract and planning docs (#67)
- Restored the issue-linked OKF planning notes under `docs/okf/`
  (`company-brain-interchange.md`, `file-native-memory-practices.md`,
  `format-and-maintenance.md`, `index.md`) from git history; they are excluded
  from the generated docs site via mkdocs `exclude_docs` so the public surface
  added by #82 is unchanged.
- Added `docs/okf/interchange-v1.md` — the normative `hotmem-interchange-v1`
  contract: required/optional/forward-compatible record fields, canonical
  JSON serialization, logical vs file digests, gzip transport rules, embedding
  compatibility, and loaded/skipped/invalid hydration semantics. Extension
  manifest fields are [proposed](docs/okf/interchange-v1.md) and are not emitted.

### Changed — JSONL inspection validation policy (#89)
- Inspection is **advisory** and now declares its assurance level:
  `FileInspection.metadata["validation"]` is `sampled` (default — only the
  declared sample window is parsed) or `full`. A malformed line beyond the
  sampled window is reported only under `validation="full"`; `row_count`
  semantics are unchanged. Full validation remains available via
  `inspect_file(..., validation="full")` and `hotmem inspect
  --full-validation`. Measured: 34 ms vs 115 ms per 11.6 MB file
  (~5.5x at 100 MB per the spike baseline). Authoritative verification of
  canonical content is unaffected — provenance checksums, not inspection.

### Changed — streaming verification for large ranges (#88)
- `provenance.verify_range` hashes ranges above `STREAM_VERIFY_THRESHOLD`
  (8 MiB) while streaming through the new optional adapter capability
  `LocalFilesystemAdapter.read_range_chunked` — O(chunk) memory instead of
  O(range), identical digest and `ProvenanceError` semantics. Adapters
  without the capability and ranges at/below the threshold keep the simple
  single-read path.

### Changed — single-read verified hydration (#87)
- Verified hydration now hashes the bytes it already read instead of
  re-reading the range through `provenance.verify_range` — one read per
  range (spike B1: ~+16% at 100 MB). Digest and `ProvenanceError`
  semantics are unchanged; new internal `provenance.verify_bytes` helper
  carries the identical checksum contract.

### Changed — embed_text trigram hashing (#90)
- Trigram hashing now runs through a bounded per-gram cache
  (`lru_cache`, 65 536 entries) replacing per-call md5 + hex parsing;
  vectors are **bit-identical** to the previous `hotmem-hash-v1` output
  (golden equivalence test over ASCII/unicode/random corpora). Measured
  ~5.9x faster per embedding on realistic text — directly attacks the
  37–78% of `parse_bundle` time the spike attributed to `embed_text`.

### Changed — derived vector index polish (#92)
- `search_by_ids` binds candidate ids in chunks of 900, so any configured
  `oversample` stays under SQLite's legacy 999-variable cap; chunk results
  are merged into the identical canonical order.
- The accelerated search path runs a single FTS pass — candidate unioning
  and BM25 normalization share one query (also true of the fallback path).
- Swallowed Chroma delete/clear failures are now logged at warn level; the
  derived index reuses `embed.unpack_embedding` for the blob format.

### Performance follow-ups from the native helper spike (#87–#92)

Work in progress — see PR for the unified acceptance criteria covering:
single-read verified hydration (#87), streaming range hash (#88), JSONL
inspection validation policy (#89), `embed_text` trigram batching (#90), and
derived-vector-index polish (#92).

## [0.2.4] - 2026-08-28

### Added — Optional derived vector index (#49)
- Pluggable vector index for search acceleration: `VectorIndex` protocol with
  a no-op `NullVectorIndex` (default — HotMem runs with zero vector
  dependencies) and an optional `ChromaVectorIndex` backend
  (`uv pip install 'hotmem[vector]'`, lazily imported; degrades to the null
  backend with a warning when chromadb is not installed).
- The index is disposable and rebuildable: SQLite, files, bundles, and
  manifests remain canonical storage. Index loss never loses memory —
  search falls back to the deterministic SQLite cosine+FTS scan whenever
  the index is absent or stale.
- Ranking contract preserved: the index only supplies oversampled candidate
  ids which are re-scored in SQLite with the identical hybrid formula
  (cosine + FTS + importance), so `/v1/search` responses are identical with
  or without acceleration (stores larger than the oversample window are
  approximate by design; the fallback remains the correctness floor).
- Rebuild reads only SQLite rows (embeddings reused, never recomputed) —
  backing files are never read; file-backed memories are indexed from
  eligible inline summaries/metadata only, preserving lazy content reads.
- Rebuild marker records the store fingerprint (count, max rowid, max event
  seq) for cheap staleness detection; staleness, missing dependencies, and
  rebuild state are observable via `GET /v1/vector-index/status`.
- New admin endpoints: `POST /v1/vector-index/rebuild` (emits an
  `index.rebuilt` event), `GET /v1/vector-index/status`, and
  `DELETE /v1/vector-index` (clear). `/v1/search` response shape unchanged.
- `hotmem serve --vector-index {none,chroma}` CLI flag (default `none`).

### Fixed — JSONL inspector line offsets (#86)
- `JSONLInspector._stream` computed line offsets in (carry+chunk) coordinates,
  overstating `unsupported_reason` offsets and `byte_ranges` by the carried
  byte count whenever an earlier line spanned the 1 MiB read-chunk boundary.
  Offsets are now exact file coordinates (regression test included; discovered
  by the native helper spike, #48/#84).

## [0.2.3] - 2026-08-07

### Changed
- Documentation canonical URLs now use the branded `docs.knowguardai.com`
  domain.
- Package and runtime version metadata are aligned for automated PyPI release.

## [0.2.2] - 2026-07-16

### Added — Bundle store (#52, #50)
- Loose local markdown bundle reader: a bundle is a directory containing
  `memory.md` (or `index.md`/`README.md`), optional `metadata.json`/
  `metadata.yaml`, `facts.json`, `events.jsonl`, and an `attachments/`
  directory. Files in `attachments/` become file-backed memory records
  (`memory_type="file"`) referenced by relative URI, not copied into
  SQLite. Symlinks escaping the bundle directory are rejected.
- Bundle discovery: `discover_bundles(root, max_depth=10)` walks a
  directory tree (no symlink following) and returns `BundleIndexEntry`
  records with path, primary file, metadata summary, attachment refs,
  checksum, modified time, size hint, and warnings.
- Bundle indexing: `index_bundles(db, root)` discovers and upserts into
  a `bundle_index` SQLite table in a single transaction. Resource caps:
  10 000 files per bundle, 1 GB per bundle, 16 MB per file.

### Added — Hydration profiles (#40)
- `HydrationProfile` literal: `agent` | `compact` | `audit` | `full`.
- `hydrate_with_profile(db, memory_id, *, profile, base_dir, verify)`
  returns a `ProfiledHydration` result with content, verified flag,
  provenance, warnings, and existence check.
- `compact`: metadata only, no file I/O (stat only for `exists`).
- `agent`: `fact_summary` or truncated `fact_text` (max 4096 chars), no
  file I/O — designed for LLM context windows.
- `audit`: full content (inline or file-backed bytes, lazy read), full
  provenance (`provenance_json`, checksums, warnings) — for compliance.
- `full`: everything `audit` has plus full `fact_text` for inline memories.
- `compact`/`agent` never call `adapter.read_range()`; `audit`/`full`
  may read file-backed content on demand.

### Added — API extensions (#43)
- `GET /v1/files` — list file-backed memory references.
- `GET /v1/bundles` — list bundle index entries.
- `POST /v1/discover` — trigger bundle discovery under a root directory.
- `POST /v1/memory/hydrate-batch` — batch hydrate with a profile.

### Added — Append-only event log (#41)
- `events` table with `seq` (AUTOINCREMENT PK), `event_id` (UUID4 hex),
  `memory_id` (nullable FK), `namespace`, `event_type`, `occurred_at`
  (ISO-8601 UTC), `payload_json`. Indexes on `(memory_id, seq)`,
  `(namespace, seq)`, `(event_type, seq)`, `(occurred_at, seq)`.
- `BEFORE UPDATE` and `BEFORE DELETE` triggers `RAISE(ABORT)` to enforce
  append-only semantics at the database layer.
- Built-in event types: `memory.created` (full row snapshot payload),
  `snapshot.imported`, `bundle.imported`, `bundle.discovered`,
  `hygiene.checked`, `hygiene.warning`.
- `replay(db, *, after_seq=0)` streams events in seq order (500 per
  batch) for state reconstruction.
- `replay_into(db, target_db)` reconstructs full memory state from
  `memory.created` events into a target DB via `insert_many_ignore`.
- `GET /v1/events` query endpoint with cursor pagination, filtering by
  `memory_id`, `namespace`, `event_type`, time range, and `after_seq`/
  `before_seq` cursors. `limit` 1–1000, default 100. Returns
  `next_seq` for cursor pagination.
- Atomic emission: events appended in the same transaction as the
  mutation they record.
- Retention: `trim_events(db, keep_last)` prunes old events while
  preserving the monotonic seq sequence.

### Added — Hygiene warnings (#51)
- Advisory hygiene checks surface as `hygiene.checked` and
  `hygiene.warning` events in the event log, queryable via `/v1/events`
  and `/v1/hygiene`.

### Changed
- `memory.created` event payload captures the full 30-field row
  snapshot (including `provenance_json`, `source_checksum`,
  `snapshot_id`, `promotion_state`, `parent_memory`,
  `related_memories`, `tags`, `fact_summary`) for deterministic replay.
- All existing public APIs (`hotmem.db`, `hotmem.mount`, `hotmem.search`,
  `hotmem.swap`, `hotmem.embed`) remain unchanged — the new modules are
  purely additive.

## [0.2.1] - 2026-07-08

### Added — Snapshot v2 directory format (#39)
- Snapshot v2 directory layout: `manifest.json` (authoritative, checksummed),
  `memories.jsonl` (sorted by id, base64 embeddings), `metadata.json`
  (informational, not checksummed), and an opt-in `attachments/` directory.
- `manifest.json` carries `schema_version`, `snapshot_id`, per-file SHA-256
  + size, an `overall_sha256` aggregate, and a `file_references` array for
  file-backed memories.
- Unified path-based dispatch: `hotmem snapshot/hydrate --file <path>` and
  `/v1/snapshot`/`/v1/hydrate` infer the format from the path (`.jsonl`/
  `.jsonl.gz` -> legacy single-file; directory -> v2). No new required flags.
- `--attach` flag (v2 only) copies small file-backed byte ranges (< 8 KB)
  into `attachments/`; large ranges stay referenced (reference-not-duplicate).
- Deterministic output: identical DBs produce byte-identical manifest +
  memories + attachments (only `metadata.json.created_at` differs).
- Manifest checksum verification on hydrate: any mismatch/missing listed file
  raises `SnapshotChecksumError` -> HTTP 409 with a precise JSON body.
- Legacy reader now tolerates stored-embedding records (#25) and v2 columns
  in JSONL; legacy writer now emits v2 columns + base64 embeddings.
- `.jsonl.gz` gzip support on legacy read/write.
- `/v1/snapshot` and `/v1/hydrate` accept `path` (new) with `file` as a
  deprecated alias for backwards compatibility.

### Changed
- `MemoryDB.all_rows()` now includes the `embedding` BLOB so snapshots can
  store embeddings instead of re-embedding on hydrate.
- `hotmem.swap` is now a thin re-export shim over `hotmem.snapshot.legacy`;
  existing imports and `tests/test_swap.py` keep working unchanged.

## [0.2.0] - 2026-07-08

### Added — File-backed memories (#38)
- Memory Record v2 schema with provenance columns (`memory_type`,
  `source_uri`, `byte_offset`, `byte_length`, `source_checksum`,
  `source_format`, `fact_summary`, `provenance_json`).
- Additive v1 -> v2 migration that relaxes `fact_text` to nullable and
  backfills existing rows as `memory_type='inline'`. Inline memories and
  existing `/v1/add` payloads using `identifier` + `fact` are unchanged.
- Storage Adapter abstraction (`hotmem.storage`) with a local-filesystem
  implementation (`hotmem.storage.local`) providing `read_range`,
  `checksum` (SHA-256 of the byte range), `exists`, and `stat`.
- `POST /v1/add` now accepts an optional `file_ref` object (URI + byte
  offset + byte length + format + optional checksum), mutually exclusive
  with `fact`. Stores a reference with **zero bytes copied** into SQLite.
- `GET /v1/memory/{id}` returns metadata without touching the backing file
  (lazy by construction).
- `POST /v1/memory/{id}/hydrate` materializes the payload on demand: inline
  memories return `fact_text` as bytes; file-backed memories read exactly
  `[offset, offset+length)` via the adapter and verify `source_checksum`
  on demand. Mismatch / missing / truncated files return HTTP 409 with a
  clear JSON body (`{"error":"provenance_mismatch", ...}`).
- Optional `summary` on file-backed memories is embedded so they remain
  searchable; the `/v1/search` response shape is unchanged.
- `HotMemClient.add_file_ref()`, `.get_memory()`, `.hydrate_memory()`.

### Changed
- Only local schemes are supported for file refs (`file://`, absolute,
  relative paths resolved against the mount dir). Remote schemes
  (`s3://`, `hdfs://`, `abfs://`, `gs://`) are rejected at the add
  boundary with HTTP 400 `unsupported_scheme`.
- Cosine UDF returns `0.0` for NULL embeddings (file-backed without
  summary) so they are excluded from ranked search but still retrievable
  via the metadata endpoint.

## [0.1.0] - 2025-05-02

### Added
- FastAPI sidecar server on port 8711
- SQLite storage with cosine similarity UDF
- Hash-based embedding (dim=64, zero external dependencies)
- Hybrid search: cosine similarity + keyword overlap + importance weighting
- LLM-ready message object output from search
- JSONL hydrate/snapshot for portable backup
- Mount directory concept (SQLite + swap + manifest)
- Python client SDK (`HotMemClient`)
- CLI: `serve`, `hydrate`, `snapshot`, `status`
- Structured JSON tracing to stderr
