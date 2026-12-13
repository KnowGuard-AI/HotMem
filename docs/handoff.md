# Session Handoff (Codex → HotMem → Claude)

Verified continuity with preserved context: move the useful working state
of a source agent session (Codex) through HotMem into a target session
(Claude) — without native transcript cloning, without cloud transport, and
with every unsupported, redacted, or omitted item visible to the operator.

## 1. How it works

1. **Prepare** — `hotmem handoff prepare` reads a documented source export
   (`codex-export-v1`: an `export.json` envelope plus an ordered
   `session.jsonl` log produced by an operator or adapter script), and
   writes one `hotmem-handoff-v1` package atomically:

   ```
   <package>/
     manifest.json        # identity, mode, counts, SHA-256 checksums, coverage
     session.jsonl        # ordered normalized entries
     memories.jsonl       # selected durable memories (hotmem-interchange-v1)
     resume-brief.json     # bounded, linked, target-friendly brief
   ```

2. **Verify** — fail-closed integrity before any target write: manifest
   schema ceiling, path confinement (no traversal, no symlink escapes),
   per-file checksums, record counts, entry ordering and duplicate ids,
   interchange validity of memories, coverage arithmetic, content-derived
   `package_id` recomputation, and the deny-by-default secret gate.

3. **Inspect** — read-only report with handoff/package ids, mode, counts,
   coverage, omissions, and redactions — useful on valid and invalid
   packages alike (`inspect --json` exits 0 with `valid: false` and the
   failure reason; `verify` is the gate).

4. **Hydrate** — atomic, idempotent restore into a HotMem database: the
   selected durable memories plus exactly one resume-brief record. The
   brief is a normal memory record (`handoff/<label>/resume-brief`), so
   Claude retrieves it through the **unmodified** search path.

## 2. Modes

| Mode | Package contents | Use |
|---|---|---|
| `resume` | Bounded turn stream (head/tail windows, omission records for the middle) + full brief + memories | A clean target session continues the work quickly |
| `archive` | Full ordered session stream within global caps + brief + memories | Audit and later inspection |

Modes differ in content and coverage — never inferred at the target.

## 3. Consent and redaction

- Consent is an **explicit, non-empty statement** required at every surface
  (CLI `--consent`, MCP `consent`, HTTP `consent`) and checked *before any
  session content is read*. Nothing is captured implicitly.
- Redaction is deny-by-default and layered: hidden prompts are never read
  at all, and source fields the adapter does not map (including
  credential-bearing metadata) are recorded by name only and never carried
  into the package; secret patterns (api keys, tokens, bearer headers, PEM
  blocks, vendor-prefixed credentials) are replaced with
  `[REDACTED:<kind>]`; and an output gate re-scans rendered briefs and
  error strings. Redaction records carry the secret *kind* and location —
  never the value.
- Vendor-prefixed credentials (`prefixed_credential`) cover GitHub (`ghp_`,
  `github_pat_`), OpenAI (`sk-`), HotMem (`hotmem_sk_`), Slack (`xox?-`), AWS
  (`AKIA`), Google API keys (`AIza`), Hugging Face (`hf_`) and npm (`npm_`)
  shapes in prose, JSON values and nested fields (#165). Redaction covers entry
  text and summaries, file-reference notes and paths, memory identifiers, facts
  and tags, the session label and the consent statement; `verify` gates every
  one of those fields. A cut at an entry bound never splits a credential.
  Patterns cannot recognise every arbitrary secret: a value with no known
  shape and no secret-named field is transferred as written.
- Every unsupported field, dropped item, or bound exceedance becomes a
  machine-readable omission record with a reason and a recoverability
  flag. The manifest's `coverage` block is the honesty layer.

## 4. Support matrix

| Dimension | Supported and tested |
|---|---|
| Source capture path | `codex-export-v1` documented local export format (fixture adapter). **Not** a claim of a native Codex export API |
| Target | HotMem SQLite ≥ 0.2.4 on Python 3.11–3.14. The Claude Desktop MCP configuration is illustrative, not a qualified live showcase. |
| Transport | Local files only |
| Surfaces | CLI (`hotmem handoff …`), MCP (`handoff_*` tools), HTTP (`/v1/handoff/*`) — same core functions |

### Limitations (explicit, never silent)

- Native Codex/Claude transcript restoration is **not** implied; HotMem
  owns the handoff representation, integrity, hydration, and adapter seams.
- No cloud transport, no encryption/authentication, no multi-writer sync.
- Historical tools are inert data — nothing is ever re-executed.
- Source-session provenance (`manifest.source.session_id`, optional `manifest.source.harness_id`, and per-record `provenance.handoff` + canonical `tags`) remains distinct from the caller preparing the package (`manifest.prepared_by`) and the caller/namespace hydrating it at the destination (`handoff.applied` event `hydrated_by` and destination `namespace` binding) (#111).
- Existing v0.2.5 `hotmem-handoff-v1` (`schema_version: 1`) packages remain verifiable, inspectable, and hydratable without migration.
- Until tombstone semantics land (#98), a package record deleted at a
  used target is re-inserted on repeat hydration; the showcase targets a
  clean database.

## 5. CLI

```
hotmem handoff prepare  --source ./codex_export --out ./handoff \
                        --mode resume --consent "…"
hotmem handoff verify   ./handoff
hotmem handoff inspect  ./handoff --json
hotmem handoff hydrate  ./handoff --db ./claude.sqlite
```

Repeat hydration of the same package is a true no-op: zero writes, zero
new events, `already_applied: true`.

`hydrate` always verifies first and writes nothing on failure, so a
separate `verify` is only needed to check a package without a target. To
receive a package and check what it brought in one process, use `receive`:

```
hotmem handoff receive ./handoff --db ./claude.sqlite \
                       --query "resume brief" --json
hotmem handoff receive ./handoff --url http://127.0.0.1:8711 --query "resume brief"
```

`receive` verifies (fail-closed), hydrates and runs each `--query` against
the target with the same store and embedder, then reports one result. It
avoids paying process start-up, store opening and embedder loading once per
step. Repeat receives are no-ops like repeat hydrations.

## 6. Agent surfaces

- **MCP** — `handoff_prepare`, `handoff_inspect`, `handoff_verify`,
  `handoff_hydrate`. `handoff_prepare` requires the `consent` argument, so
  no host can implicitly capture a session; `handoff_hydrate` targets the
  server's configured database and embedder.
- **HTTP** — `POST /v1/handoff/prepare`, `POST /v1/handoff/verify`,
  `GET /v1/handoff/inspect?package=…`, `POST /v1/handoff/hydrate`.
  Verification failures return 409 with a structured body
  (`error`/`reason`/`file`/`expected`/`actual`); prepare returns 400 when
  consent is absent — before anything is written.

## 7. Showcase walkthrough

See [`examples/handoff_showcase/`](https://github.com/KnowGuard-AI/HotMem/tree/main/examples/handoff_showcase)
for the clean-room runbook and script: no cloud account, no network, no
provider secret, and no manual database editing — prepare, verify,
inspect, hydrate, then retrieve the brief through the normal search path.

The normative contract is
[`docs/okf/handoff-v1.md`](https://github.com/KnowGuard-AI/HotMem/blob/main/docs/okf/handoff-v1.md).
