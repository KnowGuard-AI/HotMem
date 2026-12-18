# Expected showcase output

## Continuation evidence

2026-12-18, macOS 27.2.1 arm64, Python 3.11.9, HotMem 0.2.7 on the WP02
branch (base `b176607`): the bundled `codex-export-v1`
fixture (declared version 1.4.2, not an installed Codex CLI observation)
produced resume package prefix `be0da68685c8`, 11 entries, two memories,
seven omissions and one redaction. A second hydration was a no-op. A fresh
read-only stdio server (MCP Python 1.30.0, hash embedding) returned the typed
brief with the originating handoff and linked IDs. The wrapper ends with
`Local-only: Claude was not invoked. Live continuation remains unverified.`

The minimized `continuation` fixture in `tests/test_handoff_e2e.py` uses
public Claude Code event shapes from [2.0.70 tool use and string results](https://github.com/anthropics/claude-code/issues/14308)
and [1.0.61 MCP text blocks](https://github.com/anthropics/claude-code/issues/4496).
Only event structure was used. IDs and answer values are synthetic and
search data comes from the freshly hydrated fixture. No public transcript
content, paths or account details are needed. This checks the parser, not
current CLI compatibility or actual Claude behavior.

WP02 Claude CLI/model: not run. Provider cost: USD 0, no quota used.
No live transcript exists. For a separately authorized run record UTC date,
source SHA, HotMem and CLI versions, effective model, billing basis, approved
limit, reported cost (or unknown), package ID, tool/result and checker status,
sanitized evidence location and cleanup here. Keep only reviewed structural
events with substituted IDs and fixture values, never raw provider output.

## Standalone walkthrough

Healthy-run transcript with volatile values elided (`<…>`). The script
exits non-zero on the first failing step, so reaching the end IS the check.

```
work dir: /tmp/hotmem-showcase.XXXXXX

== 1/5 prepare (resume) ==
handoff-prepare
  already_applied: False
  handoff_id: <uuid32>
  memories: 2
  mode: resume
  omissions: 7
  package_id: <sha256-12>
  redactions: 1
  entries: 11
  path: /tmp/hotmem-showcase.XXXXXX/pkg
  total_ms: <float>

== 2/5 verify ==
handoff-verify
  entries: 11
  memories: 2
  mode: resume
  package_id: <sha256-12>
  valid: True

== 3/5 inspect (coverage: omissions + redactions) ==
inspect: ok — 11 entries, 2 memories, 7 omissions, 1 redaction

== 4/5 hydrate (fresh target; repeat proves idempotence) ==
handoff-hydrate
  ... loaded: 3 ... already_applied: False ...
repeat hydrate: ok — already_applied=True, zero writes

== 5/5 retrieve through the normal search path ==
search: ok — brief retrieved with source ids and the no-re-run marker

== bonus: archive mode keeps the full ordered stream ==
archive: ok — 12 entries, no resume bounding

showcase complete: /tmp/hotmem-showcase.XXXXXX
```

Notes:

- The redaction count of 1 is the fixture's pasted `HOTMEM_API_KEY` — the
  value never appears in any package artifact; the name survives.
- The 7 omissions are 5 unsupported source fields, 1 policy-denied hidden
  prompt, and the 1 middle turn bounded by resume mode (recoverable from
  the source; archive mode keeps it).
- The hydrated target holds 3 records: 2 durable memories and the resume
  brief at `handoff/hotmem-showcase-planning/resume-brief`.
