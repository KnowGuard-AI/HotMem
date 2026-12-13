# CLI Reference

## 1. Purpose

This document records the stable HotMem CLI. Existing commands and flags should
remain compatible as file-native behavior is added.

## 2. Common Commands

```bash
hotmem serve --port 8711 --mount ./data/hotmem
hotmem serve --db ./my.sqlite
hotmem serve --mount ./data/hotmem --host 0.0.0.0 --remote  # needs an auth policy
hotmem hydrate --file swap.jsonl --db ./my.sqlite
hotmem snapshot --file swap.jsonl --db ./my.sqlite
hotmem import --from okf --db ./company-wiki --target ./brain.sqlite --out ./wiki.jsonl
hotmem status --url http://127.0.0.1:8711
hotmem openapi --output openapi.json
hotmem openapi --output openapi.yaml --format yaml
hotmem model fetch
hotmem model status --db ./my.sqlite
hotmem reembed --db ./my.sqlite --dry-run
hotmem search "invoice approval" --db ./my.sqlite --namespace finance --min-score 0.4
```

### Temporal add and search

Add an overlapping pair of claims, then search at one subject time with two
knowledge cutoffs.

```bash
hotmem add contract "Original contract terms" --db ./my.sqlite \
  --valid-from 2026-01-01T00:00:00Z --valid-until 2026-04-01T00:00:00Z \
  --recorded-at 2026-01-05T00:00:00Z
hotmem add contract "Revised contract terms" --db ./my.sqlite \
  --valid-from 2026-03-01T00:00:00Z --recorded-at 2026-04-05T00:00:00Z

hotmem search contract --db ./my.sqlite \
  --valid-as-of 2026-03-15T00:00:00Z --known-as-of 2026-04-01T00:00:00Z
hotmem search contract --db ./my.sqlite \
  --valid-as-of 2026-03-15T00:00:00Z --known-as-of 2026-04-10T00:00:00Z
```

The first search returns the original terms. The second can return both
claims. Moving the validity time to April 1 excludes the original terms,
whose interval ends at that instant. Use `--url` in place of `--db` to run
the same commands against a daemon. See the [API temporal contract](api.md#temporal-retrieval-142).

These two `add` calls are independent claims. A correction recorded with
`POST /v1/corrections` supersedes its predecessor, and `hotmem search` then
returns only the current version; pass `--view history` to see every version
with its `current`, `supersedes` and `superseded_by` lineage. See
[current and historical views](api.md#current-and-historical-views-166).

## 3. Compatibility Rules

- `hydrate` and `snapshot` keep JSONL support.
- New snapshot formats must be additive.
- Existing flags should not change meaning.
- Future warnings about DB growth should be informational by default.

## 4. Commands

### 4.1 `serve`

Start the HotMem sidecar server.

| Flag | Default | Description |
|---|---|---|
| `--port` | 8711 | Port to listen on |
| `--mount` | — | Mount directory path |
| `--db` | — | Explicit database path |
| `--host` | 127.0.0.1 | Host to bind to. Any non-loopback host applies the `--remote` auth check |
| `--policy` | `<mount>/policy.json` if present | Daemon policy JSON file (or `HOTMEM_POLICY`) |
| `--remote` | off | Explicit remote exposure (or `HOTMEM_REMOTE=1`). Set it whenever Docker publishes the port beyond host loopback: the daemon cannot see the host port mapping, so it cannot detect or enforce this for you. Refuses to start, and rejects `/v1/policy/reload`, unless the policy sets `require_auth: true` and has an active credential. See [Production Hardening](production-hardening.md#intentional-remote-exposure) |
| `--embedder` | `HOTMEM_EMBEDDER`, else `local-semantic` | Runtime embedder: `local-semantic` (potion-base-8M via model2vec) or the explicit legacy `hash` |
| `--embedder-model-path` | verified `hotmem model fetch` artifact | Explicitly provisioned artifact for `local-semantic` (or `HOTMEM_EMBEDDER_MODEL_PATH`) |

The same `--embedder` flags apply to `mcp`, `add`, `search`, `hydrate`,
`import`, `delta apply`, `handoff hydrate`, `playground` and `reembed`.
Without a flag or `HOTMEM_EMBEDDER`, commands use `local-semantic`, which
needs the model from `hotmem model fetch` (§4.8). A missing model stops the
command before it opens a store: there is no download and no fallback to hash.
Without an explicit embedder, a command also refuses a store that already holds
vectors in another embedding space and leaves the store unchanged. The error
names the explicit choices: `hotmem reembed`, or keeping the store's space with
`--embedder hash`. An explicit selection proceeds and prints a warning on
stderr for rows that stay lexical-only. `--url` commands use the daemon's
embedder and need no local model.

### 4.2 `hydrate`

Load a swap file into the database.

| Flag | Default | Description |
|---|---|---|
| `--file` | swap.jsonl | Swap file path |
| `--db` | required | Database path |

### 4.3 `snapshot`

Export database memories to a swap file.

| Flag | Default | Description |
|---|---|---|
| `--file` | swap.jsonl | Output swap file path |
| `--db` | required | Database path |

### 4.4 `status`

Check if a HotMem server is running.

| Flag | Default | Description |
|---|---|---|
| `--port` | 8711 | Port to check |
| `--host` | 127.0.0.1 | Host to check |

### 4.5 `openapi`

Export the OpenAPI specification.

| Flag | Default | Description |
|---|---|---|
| `--output` / `-o` | stdout | Output file path |
| `--format` | json | Output format (json or yaml) |

### 4.6 `import`

Import memories from a foreign memory system or knowledge bundle into HotMem.

| Flag | Default | Description |
|---|---|---|
| `--from` | required | Source type: `mem0` (SQLite history DB), `cognee` (COGX directory or `.cogx.tar.gz`), or `okf` (OKF v0.2 bundle) |
| `--db` | required | Source database or export path for the selected importer |
| `--target` | temp DB | HotMem database to hydrate into |
| `--out` | temp file, deleted | Keep the intermediate JSONL for review |

The command always emits the intermediate JSONL before hydration — pass
`--out` to keep a reviewable artifact of exactly what will be loaded.

#### Cognee COGX exports (`--from cognee`)

Reads a Cognee COGX 0.x export directory or `.cogx.tar.gz` archive. Typed
documents, episodes, entities, facts, memories, and memory blocks become
textual HotMem memories; text-bearing raw nodes are also imported. Source
identifiers, scope, tags, and supported provenance fields are retained in
HotMem metadata. Graph links are not rebuilt as a graph. Record checksums are
verified when present; `permissions.json` is ignored.

```bash
hotmem import --from cognee --db ./cognee-export --target ./hotmem.sqlite
```

#### OKF bundles (`--from okf`)

Reads a Google Open Knowledge Format v0.2 bundle — a directory tree of
markdown concept pages with YAML frontmatter — and converts each page into
one deterministic record: identifier is the concept path (sans `.md`),
`fact_text` is the page body, frontmatter trust/lifecycle/provenance
families are preserved (trust tier, status, sources, generated/verified
timestamps), relative and bundle-absolute links are captured, and each
record carries the page's SHA-256 as `source_checksum`. The same bundle
always produces byte-identical JSONL.

Living-wiki conventions that import cleanly:

- An `index.md` per directory listing child pages (reserved; never a record).
- Compact, focused pages that link to each other rather than duplicating
  content — links become record relationships.
- Raw source material under `references/` stays distinct from compiled
  knowledge: it is recorded as provenance and marked in metadata, never
  fetched or inlined.

Safety envelope: per-file size cap (16 MiB), safe YAML only, symlink
escapes rejected, zero network access. Pages with malformed frontmatter
warn and are skipped — they never crash the import.

### 4.7 `handoff`

Verified session handoff: Codex → HotMem → Claude (#101). One canonical
`hotmem-handoff-v1` package; verify-before-hydrate; atomic, idempotent
hydration; explicit consent required.

#### `handoff prepare`

| Flag | Default | Description |
|---|---|---|
| `--source` | required | Source export directory (`codex-export-v1`) |
| `--out` | required | Handoff package output directory |
| `--mode` | `resume` | `resume` (bounded brief) or `archive` (full ordered stream) |
| `--consent` | required | Explicit consent statement; capture is never implicit |
| `--session` | — | Require this session id in the export envelope |

#### `handoff verify`

Fail-closed verification: exits non-zero with the structured reason on any
integrity problem. Read-only.

#### `handoff inspect`

Read-only report: identity, mode, counts, coverage, omissions, and
redactions — or the failure reason for invalid packages. `--json` emits
the full report and exits 0 with `valid: false` so scripts can parse
failures; the human mode fails loudly.

#### `handoff hydrate`

| Flag | Default | Description |
|---|---|---|
| `--db` | required | Target database path |
| `--embedder` | `HOTMEM_EMBEDDER`, else `local-semantic` | Runtime embedder (see §4.1) |
| `--embedder-model-path` | verified `hotmem model fetch` artifact | Explicitly provisioned artifact for `local-semantic` (or `HOTMEM_EMBEDDER_MODEL_PATH`) |

Atomic and idempotent: the selected durable memories plus exactly one
resume-brief record hydrate in one transaction; a repeat run of the same
package is a no-op reporting `already_applied`. The brief is a normal
memory record (`handoff/<label>/resume-brief`), retrievable through the
unmodified search path.

```bash
hotmem handoff prepare --source ./codex_export --out ./handoff \
    --mode resume --consent "I consent to capturing this session"
hotmem handoff verify ./handoff
hotmem handoff inspect ./handoff --json
hotmem handoff hydrate ./handoff --db ./claude.sqlite
# or verify + hydrate + search in one process:
hotmem handoff receive ./handoff --db ./claude.sqlite --query "resume brief" --json
```

### 4.8 `model` and `reembed`

Model downloads are explicit. `model2vec==0.10.0` installs with HotMem, and
`hotmem model fetch` is the only command that downloads a model; importing
HotMem, starting a server, searching, restoring, and testing never do.

```bash
hotmem model fetch
hotmem model status [--db PATH] [--json]
hotmem reembed --db PATH [--embedder hash|local-semantic] [--dry-run] [--batch-size N]
```

`model fetch` downloads the pinned `potion-base-8M` artifact (Hub revision
`bf8b056651a2c21b8d2565580b8569da283cab23`) and verifies its file checksums
before installing it in `~/.hotmem/models/` (or `$HOTMEM_MODELS_DIR`). The
default embedder loads only that verified artifact: a tampered or
hand-provisioned artifact at the default location is refused, and a
hand-provisioned one is usable only through `--embedder-model-path`.
`model status` reports whether the artifact is known and verified, and can
count vectors in each embedding space in a store.

`reembed` is the explicit path between embedding spaces. Without
`--embedder` it converts a store to the default (`local-semantic`);
`--embedder hash` converts it back to the legacy space. It changes only derived
vectors, leaves memory identity and provenance untouched, and can resume after
an interruption; stop the daemon before running it. `--dry-run` counts rows
without embedding or writing.

`hotmem search --namespace NAME` restricts local and daemon-backed results to
that exact namespace. `--min-score N` abstains from results below the inclusive
final hybrid score cutoff. Both are opt-in. Scoped or thresholded searches use
an exact candidate scan, which can cost more than the vector-index path on
large stores.

### 4.9 `mcp`

Start MCP over stdio with an embedded database or a running daemon:

```bash
hotmem mcp --db ./hotmem.sqlite
hotmem mcp --db ./hotmem.sqlite --read-only
hotmem mcp --url http://127.0.0.1:8711 --read-only
```

`--read-only` omits the add, snapshot, hydrate, and handoff preparation tools
from MCP discovery and rejects direct calls to them at the MCP server. In
embedded mode it requires an existing database, opens it with SQLite query-only
mode, and skips startup hydration. A mounted store must already have its
manifest and database. The flag applies to tools served by this MCP process;
it does not change the access policy of the daemon's HTTP API. Without the
flag, the existing writable MCP tool set is unchanged.

`--session-mode read-only|amnesia` (or `HOTMEM_SESSION_MODE`) starts a private
session (#160). With `--url`, every request carries the mode and the daemon
enforces it too, so a read-only relay cannot write even through the HTTP API.
`read-only` implies `--read-only`. `amnesia` lists no tools, rejects every
call, and never contacts the daemon or opens, creates or bootstraps a store.
Use `--session ID` (or `HOTMEM_SESSION_ID`) with a stable host session ID to keep
the same mode across MCP process restarts. Do not share that ID across unrelated
conversations. Without it, a relay-generated ID lasts only for one launch. The
CLI and file-backed daemons keep mode bindings in local SQLite sidecars. These
contain fingerprints and mode labels, not raw IDs or session content, and are
not evicted automatically. Preserve them across restarts. See
[private session modes](daemon-and-management-ui.md#private-session-modes-160).

```bash
hotmem mcp --url http://127.0.0.1:8711 --session "$HOST_SESSION_ID" --session-mode read-only
```

### 4.10 `task-sync`

Process one Claude Code or Codex CLI hook payload from stdin. The native
session ID in the payload identifies the conversation; the task-list ID
identifies a workstream and can be shared by intentional continuation
sessions. `--session-mode read-only` allows SessionStart recall but no task
writes. `--session-mode amnesia` does not contact the daemon or access the
outbox, but may record a local mode fingerprint.

Normal task events require a metadata-only write check before the hook stores
task text. Offline queueing is available only after online write confirmation
for the same native session, target, task list, and credential. `--flush`
retries the queue when connectivity returns; use the original configuration
and credential. Legacy queue entries without a write check are discarded on
first opening the outbox after upgrade, not replayed. Recall fails closed at
1000 events or if the rendered context exceeds 8000 characters. See
[task sync](daemon-and-management-ui.md#native-client-task-synchronization-125)
for setup and recovery details.

```bash
hotmem task-sync --client codex --task-list-id demo --url http://127.0.0.1:8711 \
  --session-mode amnesia
hotmem task-sync --client codex --task-list-id demo --url http://127.0.0.1:8711 --flush
```
