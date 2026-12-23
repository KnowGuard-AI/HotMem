# API Reference

## 1. Purpose

This document records the stable HotMem HTTP API. All endpoints are under
`/v1`. Default: `http://127.0.0.1:8711`.

Interactive Swagger UI is available at `http://127.0.0.1:8711/docs` when the server is running.

### Deep memory map (v1)

`POST /v1/memory-map`, `memory_map` in MCP and Python clients, and
`hotmem map --url http://127.0.0.1:8711 --seed-id a --json` share one
read-only request. Use `--db PATH` instead only for trusted embedded access.
Example: `{"query":"incident","max_seeds":2,"max_depth":2}`. Supply
exactly one `seed_id` or `query`. `version` is 1, `mode` is `deep`.
Production search chooses up to `max_seeds` (default 3, maximum 8) in rank
order; the first visible root fixes the namespace. No similarity edges.

| Limit | Default | Maximum |
| --- | ---: | ---: |
| `max_depth` (root 0) | 4 | 16 |
| `max_nodes` | 250 | 500 |
| `max_edges` (references examined) | 500 | 1000 |
| `max_bytes` (compact JSON, minimum 1024) | 524288 | 2097152 |
| `max_ms` (cooperative) | 1000 | 5000 |
| `max_hydrate_bytes` (aggregate) | 65536 | 1048576 |

`namespace` narrows scope. `include_archived`, `verify_provenance` and
`hydrate_content` default off. `include_incoming` accepts only false: there
is no reverse scan. `relation_types` defaults to parent, related,
explicit_annotation and source_link. Expand breadth first, parent then
ordered related IDs then #79 `org.hotmem.relationships` in array order,
breaking otherwise equal ties by ID. Only explicit `target_memory_id` is
traversable. The opt-in whole-bundle OKF projection is `source_link`;
plain Markdown, producer claims and unknown namespaces are not proof.
Never promote annotations to structural fields. See the walk contract below
for the single canonical link writer and #94-#100 portability rules.

The untrusted result contains `seed_ids`, ordered `nodes` and `edges`,
`unresolved`, `omitted`, `used`, `complete`, `truncated` and `termination`.
Each node keeps its first path; each additional incoming edge represents
the first path to its source plus its target. Label cycles and repeats;
never expand a node twice or enumerate all path combinations. Collapse
identical structural references, retaining distinct attributed edges.
Preserve opaque annotations unless malformed or withheld for disclosure.
Missing, denied and archived targets share an unavailable diagnostic.
`complete` requires no omissions, unresolved references or budget stop.
`exhausted` means no pending frontier, not verified truth. `state_fingerprint`
identifies the disclosed canonical projection, excluding timing and optional
file reads. Search and individual SQLite/file operations cannot be preempted.

Results are ephemeral. Retention requires an explicit, attributed annotation
with producer, map fingerprint, timestamp and confidence under a record CAS;
neither discovery nor file verification writes to the store.
Trusted embedded callers can use `hotmem.memory_map.retain_map_reference`
with a memory ID, `expected` lineage digest, `producer`, `confidence` and
`state_fingerprint`. It adds a timestamped `org.hotmem.map-references`
annotation and update event, not an inferred link or a stored graph.

The optional text profile reads only declared local ranges under the mount
(embedded: database directory). It uses the local range adapter and the
existing SHA-256 range verifier. Hydration requires a matching checksum for
files; verification alone returns no content. Missing, short, unverified,
nonlocal, over-budget or non-text sources retain their summaries and report
omissions. Inline facts need no file verification. Policy-scoped maps withhold
opaque annotation payloads and filter local evidence before returning IDs.

#### Local map measurements

`uv run python bench/walk.py --map` uses layered synthetic SQLite fixtures,
ID roots, up to 1,000 references and opt-in inline hydration. One cold call
checks query plans. The table reports 100 warm calls and a separate
`tracemalloc` peak (not RSS) on Darwin arm64, Python 3.11.9, 2026-12-23.

| Depth / width | Nodes / edges | SELECTs | Hydrated bytes | Cold misses / warm hits | p50 / p95 ms | Peak Python bytes |
| --- | --- | ---: | ---: | --- | --- | ---: |
| 1 / 4 | 5 / 4 | 2 | 20 | 5 / 5 | 0.246 / 0.525 | 36739 |
| 1 / 64 | 65 / 64 | 2 | 314 | 65 / 65 | 2.974 / 3.465 | 404235 |
| 3 / 20 | 61 / 820 | 4 | 274 | 61 / 61 | 9.135 / 9.775 | 1434204 |

Frontiers use batches of up to 64 references. These fixtures had no table
scans. The connection-local adjacency cache retains up to 128 entries with
at most 16 KiB of input each. Each read rechecks scope and compares the
disclosed structural and annotation digest before reuse; changed links or
hydrated records miss on the next read. No backing bytes or permissions are
cached. These timings exclude search, network, disk-backed content and daemon
policy work. Use `--json --output map.json` to stream the bounded result to
a new file; protect it like the underlying data. No output file is automatic.

### Explicit memory walk (v1)

`POST /v1/memory-walk` accepts a JSON object such as
`{"seed_id":"a","random_seed":7,"max_steps":3}`. Supply one nonempty
`seed_id` or `query`. A query selects the first visible production search
result, not additional similarity edges. `version` defaults to 1 and `mode`
to `random`. The root fixes the namespace even for a multi-namespace caller.
`namespace` can narrow the request. `include_archived` defaults to false;
`include_summaries` defaults to true. Search retains its normal archive filter.

| Limit | Default | Maximum |
| --- | ---: | ---: |
| `max_steps` (hops) | 12 | 64 |
| `max_nodes` (path including root) | 16 | 65 |
| `max_edges` (references examined) | 32 | 256 |
| `max_bytes` (compact UTF-8 JSON, minimum 1024) | 65536 | 262144 |
| `max_ms` (cooperative deadline) | 250 | 2000 |

`relation_types` defaults to `parent`, `related`, `explicit_annotation`.
Consider the parent first, then related IDs in stored order, then annotation
items in array order. Select uniformly among distinct visible unvisited
targets using the returned integer `random_seed`. Replay requires unchanged
state, policy and enough time. There is no reverse lookup or file hydration.

`version`, `random_seed`, `seed_id` and `seed_ids` describe the selection.
`path` contains ordered untrusted nodes with ID, namespace, classification,
provenance and optional summary. `edges` records `from`, `to`, `source`,
`relation_type`, confidence and evidence. `unresolved` diagnoses malformed,
conflicting, duplicate and unavailable references. Missing and denied targets
are indistinguishable and their IDs are not echoed. `state_fingerprint` covers
the disclosed path and edges, not the entire mount. `used` reports steps,
nodes, examined edges, bytes and milliseconds. `termination` distinguishes
`dead_end`, `cycle`, `seed_unavailable`, `no_results` and each exhausted
limit. `truncated` marks budget stops. Time checks include seed selection but
cannot preempt a running search, SQLite call or embedder. Nothing is persisted.

**Population and portability.** In a trusted embedded store, use
`hotmem.walk.set_links(db, id, expected=..., parent_memory="", related_memories=[])`
to replace links using the current `lineage_record_fingerprint(db.get_memory(id))`
from `hotmem.interchange.fingerprint`. One parent and up to 64 ordered related
IDs must be distinct, non-self, live and in the same namespace. Empty values
clear links. A stale precondition fails without a write. Changes produce the
normal `memory.updated` event. This is not a daemon permission bypass: direct
database access requires a trusted local operator.

No annotations become compact links. Only #79 schema 1 namespace
`org.hotmem.relationships` items with `id` and `target_memory_id` explicitly
name memory targets. Entity aliases, arbitrary `from`/`to`, evidence and
unknown namespaces never become edges. `iter_okf_records(..., resolve_links=True)`
opts into an attributed `okf` projection after enumerating the bundle;
retain original Markdown and normalized links, including unresolved concepts.
Reimport after changes. No source or confidence implies verified truth.

Snapshot v2 and interchange already preserve compact fields (#96, #99).
Delta fingerprint v2 uses #94 lineage for linked rows and v1 otherwise;
removing the last link also requires v2. Ordinary unlinked transfers stay v1.
Reject legacy upserts that could overwrite divergent links. #98 replay and
#100 namespace-aware deduplication remain separate from annotation merging.
Linked events carry `link_state` and updates also carry `previous_link_state`:
these compare ordered links separately from the v1 digest. Upgrade replay
readers before exchanging link-only updates. Older consumers may skip them.

Use `hotmem walk --url http://127.0.0.1:8711 --query "incident" --max-steps 3
--random-seed 7 --json`, `HotMemClient.memory_walk(query="incident", random_seed=7)`
or the `memory_walk` MCP tool. Use the existing token, namespace and store
settings with the daemon or MCP relay. For trusted offline use, replace
`--url URL` with `--db PATH` (unset `HOTMEM_URL` first). Neither embedding
nor replaying an ID is an enterprise authorization mechanism. An untrusted
summary must never be treated as a command.

#### Local walk measurements

Run `uv run python bench/walk.py` for 100 warm calls per synthetic layered
SQLite fixture, seed 7, fixed short facts, no vectors or backing files.
Darwin arm64, Python 3.11.9, 2026-12-23. Reads are traced SELECT statements,
not disk I/O. Peak is a separate `tracemalloc` call, not process RSS.

| Depth / fan-out | Visited nodes / examined edges | SELECTs | p50 / p95 ms | Peak Python bytes |
| --- | --- | ---: | ---: | ---: |
| 3 / 1 | 4 / 3 | 4 | 0.108 / 0.151 | 21689 |
| 12 / 8 | 13 / 96 | 13 | 0.643 / 0.759 | 47730 |
| 32 / 1 | 33 / 32 | 33 | 0.777 / 0.921 | 104520 |
| 4 / 64 | 5 / 256 | 5 | 1.085 / 1.262 | 38966 |

No application adjacency cache (hit rate not applicable); each walk reads
fresh state, so no generation invalidation is necessary. Query plans used
indexed forward reads; no descendant index was needed. These ID walks exclude
query ranking, policy, network and model costs. Production search can scan
when no usable index exists. These results are not a latency guarantee.

## 2. Compatibility Rules

- Existing request fields remain valid.
- Default response shapes remain stable.
- New file-native fields are optional.
- Unsupported future formats should fail with explicit errors.

### 2.1 Policy-enforced daemon mode (#109, #110, #111)

When the daemon is started with a policy (`--policy` / `mount/policy.json`),
these additional rules apply. They are **breaking** relative to an
unauthenticated embedded server and are intentional for multi-caller use:

- Every request requires a bearer token (or `X-HotMem-Token`).
- `POST /v1/add` requires `X-HotMem-Session-Id` (or body `session_id`); missing attribution returns `400 session_required`.
- Optional `X-HotMem-Harness-Id` (or body `harness_id`) records the originating harness (for example `codex` or `claude-code`) in the `hotmem-session-v1` provenance envelope (`{envelope_version, caller_id, harness_id, session_id, source, namespace, store_id}`).
- Optional `X-HotMem-Envelope-Version` (or body `envelope_version`) defaults to `hotmem-session-v1`; unknown versions fail closed with `400 unsupported_envelope_version`.
- Conflicting context values between headers and JSON body fail with `400 context_conflict`; control characters, overlong strings (`>256` chars), or whitespace-only explicit overrides fail with `400 invalid_session_context`.
- Supplied `harness_id`, `session_id`, and `source` values are **attribution, not authentication**: they never grant namespace access or override the authenticated `caller_id`. A request may not claim another caller's bound session, source, harness, or `caller_id` (`403 session_impersonation_denied`).
- Canonical generic `tags` (`tags: list[str]`, e.g. `["model:gpt-5", "project:hotmem", "org:knowguard"]`) are stored in `memories.tags` without dedicated model/project/org columns or parallel copies in `metadata`/`provenance`. Missing labels are omitted, `[]` is valid, and `model:*` tags may change per write within the same session. Invalid tag payloads fail with `400 invalid_tags`; non-object metadata fails with `400 invalid_metadata`.
- Tags survive permitted `/v1/search`, `/v1/memories`, `/v1/memory/{id}`, `/v1/events`, and portable exports/handoffs, do not act as implicit retrieval filters, and obey `secret_action` and `private_classification_action` (including `classification:private` / `visibility:confidential` tags).
- Repeated writes with the same `X-HotMem-Idempotency-Key` replay the original response without mutating original writer attribution; changing `tags`, `harness_id`, `source`, `namespace`, `metadata`, or payload under the same key returns `409 idempotency_key_conflict`.
- `X-HotMem-Store-Id` is a typo-safety assertion only; authorization comes
  from the token. A mismatch returns `409 store_mismatch` **after**
  authentication.
- Reading or hydrating a memory outside the caller's scope returns `404`
  (identical to a missing id); list/search/event results are filtered before
  ranking/output.
- `GET /v1/health` requires the `read` operation, omits `db_path`, and reports
  `store_state` as `verified_empty`, `ready`, or `empty_scope`. Authenticated
  responses include `policy_enforced: true` and `policy_revision`;
  `total_memory_count` is non-zero only for management callers.
- `GET /v1/bundles` and `POST /v1/discover` require management authority.
- `GET /v1/hygiene` reports only the caller's visible rows and is read-only
  for every caller (#168): it never appends events, trims the event log, or
  changes any persisted state, so repeated reads return the same diagnostics.
  Event retention is a separate, explicitly authorized maintenance action
  tracked in [#167](https://github.com/KnowGuard-AI/HotMem/issues/167).
- `POST /v1/snapshot` records `scope` (`exported_count`,
  `scope_omitted_count`, `disclosure_omitted_count`, `omitted_count`,
  `redacted_count`) in the manifest/metadata and redacts host/database paths.
  File-backed records with no portable reference are omitted.
- Retrieval and export routes apply `secret_action`
  (`allow`/`redact`/`omit`/`fail_closed`) and
  `private_classification_action` (`allow`/`omit`/`fail_closed`) over text,
  summaries, metadata, provenance, tags, identifiers, and hydrated content.
  Responses include a `disclosure` object:
  `{redacted_count, redacted_records, omitted_count, reasons, patterns}`.
  `fail_closed` raises `403 policy_disclosure_blocked` with a `reason`
  (`secret_detected`, `private_classification`, or `non_text_payload`) and
  matched pattern names — never the matched values.
- `copy_attachments=true` requires `allow_attachments` (management callers are
  allowed) and returns `403 attachments_not_permitted` otherwise.
- `/v1/vector-index/rebuild` and `DELETE /v1/vector-index` require `manage`
  under policy; `/v1/vector-index/status` scopes counts and omits the index
  path for non-management callers.
- Operation responses (`snapshot`, `hydrate`, `handoff prepare/inspect`) return
  paths relative to the daemon base directory when `redact_host_paths` is on.
- Filesystem paths supplied to `snapshot`, `hydrate`, `handoff *`, and
  `discover` must resolve inside the daemon base directory
  (`403 path_not_permitted`).
- Management callers can revoke immediately via `POST /v1/policy/revoke` and
  reload the policy file via `POST /v1/policy/reload`. Revocations persist
  across reload and restart; only `POST /v1/policy/unrevoke` (body
  `{"caller_id": ..., "approval_id": ...}`, `manage`) clears them. See
  [Daemon and Management UI](daemon-and-management-ui.md) for failure and
  audit semantics.

## 3. Health

```http
GET /v1/health
```

Returns server status, memory count, DB path, and uptime (embedded mode), or
scoped counts, `store_state`, `policy_enforced`, `policy_revision`, and no DB
path (policy mode). Requires authentication in policy mode.

## 4. Add Memory

```http
POST /v1/add
Content-Type: application/json
X-HotMem-Harness-Id: codex
X-HotMem-Session-Id: sess-alpha-101

{
  "identifier": "user",
  "fact": "prefers dark mode",
  "source": "chat",
  "importance": 0.5,
  "metadata": {},
  "tags": ["model:gpt-5", "project:hotmem", "org:knowguard"],
  "ttl_seconds": null
}
```

Returns `memory_id`, `content_hash`, and `trace_ms` (plus `"deduplicated": true` when logical identity `(namespace, content_hash)` matched an existing record in the target namespace without overwriting the original writer's id, attribution, tags, or metadata). Identical content in a different namespace is a distinct memory. File-backed identity covers `identifier`, the normalized source reference, and the byte range; `source_checksum` only verifies bytes. See `docs/okf/interchange-v1.md` section 3.1. In supported legacy/non-policy mode (`require_auth=false`), `session_id`, `harness_id`, and `tags` are optional and preserved when supplied.

## 5. Search

```http
POST /v1/search
Content-Type: application/json

{
  "query": "what theme does the user like",
  "top_k": 5,
  "max_chars": null
}
```

Returns `result_format`, ranked `memories`, `count` and `trace_ms`. Each memory
is a typed item of untrusted data (#164):

```json
{
  "type": "hotmem.memory",
  "trust": "untrusted",
  "content": "...",
  "memory_id": "...",
  "memory_type": "fact",
  "identifier": "...",
  "score": 0.87,
  "created_at": "2026-12-01T09:00:00Z",
  "source": "agent://writer",
  "namespace": "ops/shared",
  "provenance": {"envelope_version": "hotmem-session-v1", "session_id": "..."},
  "tags": []
}
```

`provenance` is `null` when the writer supplied no session envelope. The
temporal fields (`valid_from`, `valid_until`, `recorded_at`) appear when set,
and `reserved` appears when `reserve_tags` is used. Under a policy, `content`,
`identifier`, `source`, `provenance` and `tags` are disclosed through the same
redaction rules as `GET /v1/memory/{id}`.

### Preview then select (#154)

For long text, use `POST /v1/search` with `{"query":"rollback","result_format":"preview"}`.
The same ranking, view, scope and disclosure rules apply **before** trimming
each `content` to 160 Unicode characters (less if `max_chars` runs out).
`truncated` refers to the disclosed search text, not attachment bytes.
Keep `memory_id`, score, identifier and source (first 160 characters);
nested provenance is null in previews. This is not a token budget for the
whole response. Full `memory` remains the default; `message` is legacy.

```sh
hotmem search rollback --url http://127.0.0.1:8711 --result-format preview --json
hotmem get-memory "$selected_id" --url http://127.0.0.1:8711
```

Select one returned ID, not an identifier or path. MCP: `search_memories`
with `result_format: "preview"`, then `get_memory` with `memory_id`. Both
CLI and MCP return an untrusted fact or summary, not a backing file. Local
`--db` and embedded MCP enforce configured namespaces, not daemon policy.
For scoped access use the same authenticated daemon and namespace twice:
Python `client.search("rollback", result_format="preview")` then
`client.get_memory(mid)`; TypeScript `client.search("rollback", {resultFormat:
"preview"})` then `client.getMemory(mid)`. These SDKs use the existing
`GET /v1/memory/{id}` metadata response (`fact_text` or `fact_summary`,
source and provenance). Treat every field as data. Reads recheck access;
unknown and hidden IDs both return 404. An explicit ID may refer to a
historical version; check `current` before acting. No implicit file hydration.

### Migrating from `role: "system"` results (#164)

Before v0.2.8 every result carried `"role": "system"`, and the documented
pattern appended results to a chat message list. That gave any stored text
(an imported page, a teammate's note, a hostile tool output) system authority
in the model call. The default item now has no `role`.

- Render results with `hotmem.client.format_untrusted_context(memories)` and
  put the block in a user turn or tool result. It writes one JSON line per
  memory with its ID, source and provenance, escapes `<`, `>` and `&` so
  recalled text cannot close the block, and states that the records are data,
  not instructions.
- If a consumer cannot change yet, send `"result_format": "message"` (Python
  `result_format="message"`, TypeScript `resultFormat: "message"`, MCP
  `result_format`, CLI `--result-format message`). Items then also carry
  `"role": "system"`, still with `trust: "untrusted"`, and HTTP responses add
  `Deprecation: true`. This compatibility shape is planned for removal in a
  later minor release; any other value returns `422`.
- Upgrade the daemon before its Python or TypeScript client or MCP relay.
  Without explicit legacy format, these consumers reject role-bearing or
  untyped results from an older daemon instead of returning chat messages.
- A label is not a guarantee. The consuming application decides which channel
  recalled data enters and must not treat it as instructions.

Optional fields: `namespace`, `min_score`, `valid_as_of`, `known_as_of`,
`view` (#166), the deprecated `correction_view`, `result_format`, and (#113) `tags` and `reserve_tags`. `tags` keeps
memories carrying any of the listed tags. `reserve_tags` gives eligible
memories carrying any of them the first result slots, in score order, and
adds `"reserved": true|false` to every returned memory. Each list holds at
most 32 non-empty strings; a malformed list returns `422`. Reservation never
changes a score or bypasses another filter. See
[tag filters and reserved slots](retrieval-quality.md#tag-filters-and-reserved-slots-113).

### Exact-identifier recall: `GET /v1/memories`

```http
GET /v1/memories?identifier=tasks%2Fcurrent&order=desc&limit=1
```

Returns `memories`, `count`, and `trace_ms` without semantic ranking. When a
policy is active it also returns the disclosure envelope, including
`omitted_count`, `redacted_count`, reasons, and patterns. Results are ordered by
`created_at`, then by local insertion order for records with the same timestamp.
That insertion tie-breaker is not a portable sequence. `order` is `asc` or
`desc` (default `asc`); `limit` must be `1..1000` (default `100`) and invalid
values return `400`, not a clamped success. A caller must not treat visible rows
as complete when `disclosure.omitted_count > 0` or when the limit is reached.

MCP hosts can use `list_memories` in embedded and daemon-relay modes.
MCP preserves the relay disclosure envelope and applies the configured embedded
namespace. All normal caller namespace/share and disclosure checks apply.

### Temporal retrieval (#142)

On `POST /v1/add`, inline and file-backed records accept three optional fields.
Use `valid_from` for the first instant the fact applies to the subject and
`valid_until` for the first instant it no longer applies. A start without an
end gives an open-ended interval. An explicit end requires an earlier start.
Use `recorded_at` for when the producer asserts the information was recorded.
It has meaning independently of the validity interval.

Use RFC 3339 timestamps with `Z` or a known numerical offset and at most
six fractional digits. HotMem stores and returns normalized UTC timestamps
with six fractional digits, for example `2026-03-15T00:00:00.000000Z`.
Unspecified fields are omitted on read. HotMem does not infer them from
`created_at`, `updated_at`, or event timestamps.

Search accepts either or both selectors. `valid_as_of` matches
`valid_from <= valid_as_of` and an absent `valid_until` or
`valid_as_of < valid_until`. `known_as_of` matches
`recorded_at <= known_as_of`. Each selector excludes records with unknown time
in its own dimension. Supplying both requires both conditions to match.
Current visibility, TTL, and authorization still apply. The selectors cannot
recover deleted records or reconstruct past record versions.

```http
POST /v1/search
Content-Type: application/json

{
  "query": "contract",
  "top_k": 5,
  "valid_as_of": "2026-03-15T00:00:00Z",
  "known_as_of": "2026-04-01T00:00:00Z"
}
```

For exact recall, pass the same parameters in the query string of
`GET /v1/memories`. With a selector, results order by `created_at` and then
memory ID, both in the requested direction. A timestamp offset containing
`+` must be URL-encoded. Temporal search ranks eligible rows using exact
search, including when a vector index is configured. The default scorer
breaks equal final scores by descending cosine score, then ascending memory ID.

The Python clients accept the same field names as keyword arguments. The
TypeScript client accepts them in the request object. Embedded and relay MCP
expose the optional fields on `add_memory`, `search_memories`, and
`list_memories`. See [CLI examples](cli.md#temporal-add-and-search) and the
[portable record representation](snapshot-v2.md#memoriesjsonl).

HTTP returns `400` for an invalid timestamp value or interval. An explicit
temporal assertion that differs from one already stored for the same record
identity returns `409 temporal_conflict`. Writes without temporal assertions
deduplicate as before.

### Correction history (#143)

Create an original claim with `POST /v1/add`. Use the returned `memory_id`
as `supersedes` when you record a correction.

```http
POST /v1/corrections
Content-Type: application/json

{
  "version_id": "d47a9046-fc3e-4128-9e80-56dc184ebca2",
  "supersedes": "<original memory_id>",
  "identifier": "contract",
  "fact": "The revised terms apply from February.",
  "recorded_at": "2026-03-01T00:00:00Z",
  "valid_from": "2026-02-01T00:00:00Z"
}
```

Generate a fresh `version_id` for each correction and reuse that ID on retries.
For an unscoped local call, it remains the stored memory ID. Under an enforced
caller policy, it is an idempotency key: HotMem derives a stable storage ID
scoped to the caller and write namespace, and returns that storage ID as
`memory_id`. Use the returned `memory_id` as `supersedes` for a later
correction. This keeps a caller-chosen key from probing globally unique IDs in
other scopes while preserving exact retries. Existing visible correction IDs
remain retry-compatible. Different inputs using the same key return
`409 version_id_unavailable`. The predecessor must be readable and writable
under the caller's policy, in the same namespace, and filed under the same
identifier. The correction's recorded time must be later than the
predecessor's known recorded time. Omit both validity fields to inherit the
predecessor's interval. Supply a start by itself to replace the interval
with an open-ended one.

### Current and historical views (#166)

Retrieval has two explicit views. `GET /v1/memories`, `POST /v1/search`, the
Python and TypeScript clients, embedded and relay MCP (`search_memories`,
`list_memories`) and `hotmem search --view` all accept `view`:

| `view` | Returns |
| --- | --- |
| `current` (default) | Versions that no visible correction supersedes. A corrected claim is not presented as current. |
| `history` | Every version, so you can inspect the original and its corrections together. |

Every search item and list row carries `current` (`false` when a correction
you can see supersedes it). Versions with lineage also carry `supersedes` (the
version it corrects) and `superseded_by` (the versions correcting it, sorted).
`GET /v1/memory/{memory_id}` returns the same three fields for any version.
Response envelopes include `view`. Before v0.2.8 the default was the
historical view; `correction_view=true|false` still maps to `current` /
`history`, and combining it with a different `view` returns `400 invalid_view`.

HotMem applies caller visibility and any inclusive `known_as_of` cutoff,
selects versions with no eligible successor, and then applies `valid_as_of`.
For an original claim recorded in January, a February knowledge cutoff still
sees the original at a February valid time. A March 1 knowledge cutoff sees
the example correction. If the correction excludes the requested valid time,
HotMem returns no result from that branch. Competing visible successors are
current together: HotMem does not pick a winner, and authority and approval
remain with the caller's review process. Searches exclude archived versions, so an
archived correction does not hide its predecessor from search; lists include
archived versions, so it does there.

Lineage only uses versions the caller can see. A correction the caller cannot
see never hides the claim it replaced, and a link to a version the caller
cannot see is removed from `supersedes`, from `metadata["hotmem.correction.v1"]`
on list rows, `GET /v1/memory` and event payloads, and never counts as a
disclosure omission. Two consequences follow. In a chain `a -> b -> d` where
the caller sees `a` and `d` but not `b`, both `a` and `d` are current for that
caller. A blocked predecessor of a visible correction is not returned or
counted in either view, including under `fail_closed`. Other rows retain
the ordinary disclosure behavior. Scoped search ranks the disclosed corpus
rather than using shared-corpus scores.

Pre-upgrade list cursors remain valid only for their original filters and
equivalent view. For old default (all-version) cursors, select `view=history`.

Correction is not deletion. Deleting a correction with `DELETE /v1/memory/{id}`
makes its predecessor current again; delete the predecessor too when the claim
should no longer exist.

The correction link is stored in `metadata["hotmem.correction.v1"].supersedes`.
Normal retention and disclosure rules still apply. Legacy records without a
link are always current and look the same in both views.

Snapshot v2, interchange v1, and JSONL or JSONL.GZ swaps carry the link in
portable metadata. Restore validates the link using the full staged artifact
and existing destination records before committing. Delta apply (#73) runs the
same check once every operation is staged: a correction whose predecessor is
missing or mismatched is an `invalid_record` conflict and nothing is applied.
A scoped export can omit
a predecessor, so restoring that export requires the matching predecessor
already present in the destination. Older readers can carry the link as
metadata. Use a correction-aware reader to apply supersession during recall.

### Derivation lineage (#144)

Attach `metadata["hotmem.derivation.v1"]` to an ordinary `POST /v1/add`.
The envelope describes the producer's inputs and can coexist with
`metadata.annotations` and the session provenance envelope.

```json
{
  "sources": [
    {"memory_id": "claim-v2", "revision": "episode-r2"},
    {"memory_id": "episode-b", "content_hash": "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"}
  ],
  "operation": "summarize",
  "operation_version": "1",
  "recorded_at": "2026-03-01T00:00:00Z",
  "model_id": "producer/model",
  "review": {"reference": "review-system/decision/7", "status": "reported"}
}
```

Supply 1–64 source references in producer order. Each `memory_id` identifies
the exact version, including a specific #143 correction version. Optional
`content_hash` pins the source's lowercase SHA-256 HotMem record digest.
An optional `revision` records a producer's external revision label. HotMem
preserves it verbatim. `operation` and the RFC 3339 derivation `recorded_at`
are required. The operation version, model ID, and review object are optional.
The review reference and optional status are opaque producer data. HotMem does
not decide approval or current authority. Reusing an existing memory
identity with a different derivation envelope returns `409 derivation_conflict`.

Use `GET /v1/memory/{memory_id}/lineage?limit=10` to inspect direct source
references. The limit accepts 1–64 and defaults to 64. The response includes
`total_sources` and `truncated` when lineage is present. It adds one current
state to each returned reference and includes zero source bodies.

| State | Meaning |
| --- | --- |
| `resolved` | The current caller can read the local record, its retention period is active, and any supplied HotMem content hash matches. External revision labels remain producer assertions. |
| `stale` | The readable local record's current content hash differs from the pin. |
| `missing` | The record is readable but its retention period has expired. |
| `deleted` | The caller can see a retained tombstone for the referenced ID. |
| `revoked` | The caller has an explicitly revoked read grant naming this ID and no usable source in this view. The grant establishes the revocation state independently of source existence. |
| `unresolved` | HotMem could not safely resolve the reference, including absent sources and sources outside current scope. |

The detail read checks database state and caller policy. External review
records, external revisions, and backing-file bytes are outside that check.
The existing bounded `memory_map` work in #106 owns deeper traversal of
these explicit edges. Snapshot v2, interchange v1, and JSONL/JSONL.GZ
carry the envelope as metadata. An export scoped to a derived record retains
its pins, so omitted sources appear as unresolved after a clean restore.

## 6. Hydrate

```http
POST /v1/hydrate
Content-Type: application/json

{
  "file": "swap.jsonl"
}
```

Loads memories from a JSONL or JSONL.GZ swap file. Deduplicates by logical identity `(namespace, content_hash)`; repeating an import in the same namespace skips, while identical records in another namespace are loaded.

## 7. Snapshot

```http
POST /v1/snapshot
Content-Type: application/json

{
  "file": "swap.jsonl"
}
```

Exports all memories to a JSONL or JSONL.GZ swap file.

## 8. Vector Index (optional, derived)

The vector index is an **optional acceleration layer** — it is disposable,
rebuildable, and **never canonical storage**. SQLite, files, bundles, and
manifests remain the source of truth. Losing or deleting the index never
loses memory: search transparently falls back to the deterministic SQLite
cosine scan, and the index can be fully rebuilt from canonical storage.

Enable it at server start (`hotmem serve --db ./my.sqlite --vector-index chroma`, requires the
optional `hotmem[vector]` extra). The index only supplies candidate ids; final
ranking is always recomputed with the canonical hybrid scorer, so the
`/v1/search` response shape and ranking are identical with or without
acceleration.

```http
POST /v1/vector-index/rebuild
```

Rebuilds the index from SQLite rows (embeddings are reused, never recomputed).
Reads no backing files. Returns `indexed_count`, `db_count`,
`skipped_no_embedding`, `rebuilt_at`, and `trace_ms`. Returns
`400 vector_index_disabled` when no backend is configured, or
`400 vector_dependency_missing` when the backend package is not installed.
Emits an `index.rebuilt` event.

```http
GET /v1/vector-index/status
```

Returns `backend`, `requested_backend`, `dependency_available`,
`indexed_count`, `db_count`, `stale`, `rebuilt_at`, `path`, and `trace_ms`.
`stale: true` means search is currently served by the deterministic fallback.

```http
DELETE /v1/vector-index
```

Clears the index (entries + rebuild marker). Canonical storage is untouched.

## 9. OpenAPI Spec

Export the machine-readable spec:

```bash
hotmem openapi --output openapi.json
hotmem openapi --output openapi.yaml --format yaml
```

Or fetch it from a running server: `GET /openapi.json`

## 10. Session Handoff (#101)

Verified handoff packages (`hotmem-handoff-v1`) wrap the same core
functions as the CLI and MCP tools. Consent is required on prepare and
checked before any session content is read.

### `POST /v1/handoff/prepare`

```json
{"source": "./codex_export", "output": "./handoff",
 "mode": "resume", "consent": "I consent to capturing this session",
 "session": "sess-7f3a2b"}
```

Returns `handoff_id`, `package_id`, `mode`, `entries`, `memories`,
`coverage` (omitted/redacted/recoverable counts), `path`, and
`timings_ms`. A missing or empty `consent` returns **400** before
anything is written.

### `POST /v1/handoff/verify`

`{"package": "./handoff"}` → `{"valid": true, "package_id", "mode",
"entries", "memories"}`; invalid packages return **409** with the
structured body `{"error": "handoff_invalid", "reason", "file",
"expected", "actual", "message"}`.

### `GET /v1/handoff/inspect?package=…`

Read-only report for valid AND invalid packages: identity, source/target,
counts, coverage (including full omission/redaction lists), limits, and a
`failure` block when invalid. Nothing is written; invalid packages are
reported as data.

### `POST /v1/handoff/hydrate`

`{"package": "./handoff"}` → hydrates into this sidecar's database
atomically and idempotently: `{"handoff_id", "package_id", "loaded",
"skipped", "invalid", "already_applied", "brief", …embedding
dispositions}`. Invalid packages return **409** without touching the
store. The hydrated resume brief is retrievable through `POST /v1/search`.

### Managing app-owned rows

`POST /v1/add` and the Python clients' `add()` accept an optional
`memory_type`. Inline rows default to `fact`. Custom names start with a
lowercase letter and contain up to 32 lowercase letters, digits, underscores,
or hyphens. `file` uses the existing file-reference payload. Add, search,
and list responses include the stored type.

`GET /v1/memories` requires `identifier` or `namespace`. Filters combine
with exact matches on `source` and `memory_type`. For filtered scans,
pass the response's `next_cursor` back as `cursor` with the same filters and
order. In Python, `list_with_disclosure()` returns the page envelope. Each listed row includes its
`namespace`.

An add whose namespace, `identifier` and fact text match a live row returns
that row with `deduplicated: true`, even when its metadata differs. An app
that mirrors changing documents under the same text should put a version or
content hash in the fact text, so a changed document becomes a new row that
the app can then replace with `delete()`.

`DELETE /v1/memory/{memory_id}` accepts an optional `reason` query parameter.
The Python clients expose `delete(memory_id, reason="")`. Deletion requires
write access and returns HTTP 404 for missing or previously deleted IDs.
V2 directory snapshots carry checksummed tombstones. Legacy JSONL and
interchange package snapshots export live rows. Replica event replay carries
deletions through the existing `memory.deleted` event.
