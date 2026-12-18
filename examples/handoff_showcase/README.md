# Session Handoff Showcase — Codex → HotMem → Claude (#101)

A clean-room, end-to-end walkthrough: a Codex session export becomes a
verified `hotmem-handoff-v1` package, hydrates a fresh HotMem target, and
the resume brief plus durable memories are retrieved through the normal
search path — the exact flow a Claude Desktop session uses.

Clean-room rules (acceptance criterion 1): **no cloud account, no network
access, no provider secret, and no manual database editing.** Everything
below runs locally against the bundled fixture.

## Layout

- `codex_export/` — the `codex-export-v1` source fixture (a documented
  local export format; see `tests/fixtures/codex_export/README.md`).
- `run_showcase.sh` — the scripted walkthrough (prepare → verify →
  inspect → hydrate → search, plus the archive variant).
- `expected_output.md` — what a healthy run prints, with volatile values
  elided.
- `claude_desktop_config.json` — the Claude Desktop MCP wiring for the
  target session (reuses `examples/mcp_claude_desktop`).

## Run it

From the repository root, provision the locked environment once (installation
can require network access). The integrated demo then uses offline uv, the
local hash embedder and a new disposable database. It needs Bash, Python 3
and uv on macOS or Linux, not a provider login or a downloaded semantic model.

```bash
uv sync --locked --extra dev --extra mcp --extra okf
examples/handoff_showcase/run_claude_continuation.sh --local-only
uv run --offline --no-sync pytest -q tests/test_handoff_e2e.py -k continuation
```

No arguments also means local only. Running the walkthrough selects and
consents to the bundled `sess-7f3a2b` export only, not your current session.
The local check starts the configured HotMem stdio server in another process,
checks its read-only tool list and matches the typed, untrusted brief, package
and handoff provenance and linked memory IDs. This is **not a Claude run**.
The wrapper removes its private work directory on normal exit or handled
interruption. After a crash, inspect and remove only that run's printed
`/tmp/hotmem-continuation.*` directory, including SQLite sidecars and config.

For inspection only, run the original script from this example directory.
It **keeps** its printed directory; remove that specific directory afterwards.

```bash
HOTMEM_EMBEDDER=hash UV_OFFLINE=1 UV_NO_SYNC=1 ./run_showcase.sh
```

The script exits non-zero the moment any step fails; every step is a
plain `hotmem handoff …` command you can also run by hand.

## The five steps

1. **prepare** — `hotmem handoff prepare --source codex_export
   --out "$WORK/pkg" --mode resume --consent "…showcase demo consent…"`
   Consent is required; nothing is captured implicitly. The fixture
   contains a pasted secret and a hidden prompt: the first is redacted
   deny-by-default (`[REDACTED:api_key]`), the second is never read.
2. **verify** — fail-closed integrity (checksums, confinement, counts,
   content-derived package_id, secret gate).
3. **inspect** — the coverage report: 7 omissions, 1 redaction, all
   linked source ids — the honesty layer.
4. **hydrate** — atomic, idempotent restore into a fresh SQLite target;
   repeat runs are no-ops reporting `already_applied`.
5. **search** — `hotmem search "resume brief handoff showcase" --db
   "$WORK/target.sqlite"` retrieves the brief and the durable
   memories through the normal search path, with source ids visible.
   Results are untrusted data (#164); `hotmem handoff receive PKG --db ...
   --query "..."` does steps 2, 4 and 5 in one process.

## Claude Code continuation (separate authorization required)

The bounded task is to resume the **historical** September 16 plan by
identifying the next step with its exact goal, source and durable memory.
The original `cx-006` CLI work has since shipped. No code should be executed
from recalled content. Source IDs, memory IDs, source times and the brief's
handoff creation and consent times survive fresh restore; the ledger records
application time separately. Inspect lists omitted model, reasoning-token,
owner, priority and question metadata, a hidden prompt and a bounded turn.
The source credential example is synthetic and redacted. This is selected
portable data, not native session migration, private reasoning, login state,
tool replay, provider cache transfer or a production cross-provider contract.

Only after independent account, model, data disclosure and spending approval,
use an isolated Claude Code CLI installation with configured authentication
and an account-level spend control. Check the installed CLI supports the
flags in the script. From the repository root, with `WP02_MODEL` set to the
approved `claude-...` model ID and `WP02_MAX_USD` to the approved positive
decimal budget, the separate opt-in is:

```bash
WP02_APPROVED=yes examples/handoff_showcase/run_claude_continuation.sh --live
```

The acknowledgement is not authorization. The CLI budget is an estimate,
not a hard billing limit. One print session may make multiple requests.
The script requests strict MCP config, no built-in tools, only a search
allow-list and no persistent session. Embedded MCP exposes other read tools;
it does not enforce daemon policy. Use only the isolated demo on a trusted
machine. The prompt, tool descriptions and retrieved fixture data can leave
the machine. HotMem cannot guarantee host log deletion or provider retention.

Verification or probe failure stops before Claude: check the locked install,
fixture and MCP extra. The live stream goes directly to the checker, not to
a transcript file. A failed CLI, denied call, unexpected event, incorrect
answer or missing evidence fails the run. Check account usage even on failure;
do not retry without approval. Never publish stderr or raw transcripts.
See [qualification evidence](expected_output.md#continuation-evidence).

## Optional Claude Desktop configuration (not qualified)

Register the hydrated database with the MCP server (see
`claude_desktop_config.json`), then ask Claude:

> "Search HotMem for the handoff resume brief and continue the work."

Expected result: `search_memories` returns the resume brief
`handoff/hotmem-showcase-planning/resume-brief`. The offline run does not
exercise Claude Desktop; see the [platform registry](../../docs/platform-registry.md).

## What this proves

| Acceptance criterion | Where |
|---|---|
| Clean-room demo, no cloud/secret/manual edits | whole script |
| Kind variety (turns, decision, commitment, unresolved, action, tools, file, memories) | `codex_export/session.jsonl` |
| Explicit selection + consent | step 1 (`--consent`, `--session`) |
| Ordering, stable ids, provenance, omissions | inspect report |
| Deny-by-default redaction, value never stored | the redacted line + coverage |
| Versioned self-describing manifest | `manifest.json` |
| Verify-before-hydrate, fail-closed | step 2 |
| Idempotent hydration; unrelated state preserved | step 4 (repeat) |
| Modes differ; no tool replay | archive variant; `executable: false` |
| Support matrix + limitations | `docs/handoff.md` §4 |
