# Platform registry (#113)

This registry records what HotMem has actually qualified with each personal-agent
platform. It is versioned with the repository: a row changes only when a dated,
reproducible run changes it. Every name below is a qualification target, not a
claim of support, until its row says otherwise.

**Registry version:** 2026-12-18 (v0.2.8 development, HotMem 0.2.7 base `ee35231`).

## Support tiers

| Tier | Meaning |
| --- | --- |
| **Native integration** | The platform's own public lifecycle seam (memory provider, hook, extension) calls HotMem, tested against a pinned version. |
| **MCP/API sidecar** | The platform calls HotMem tools over its documented MCP or HTTP tool boundary; the platform keeps its own memory and session state. |
| **Portable handoff** | The platform produces or consumes a verified `hotmem-handoff-v1` package; no live connection. |
| **Package stop** | Only HotMem's local package boundary is tested. No vendor consumption, tool invocation or session restore is claimed. |
| **Qualification only** | The public seams were examined and the precise missing capability is recorded; no showcase is claimed. |
| **Not yet qualified** | No dated run exists. Nothing is claimed. |

A row may move up a tier only when every #113 layer for it has passed:

1. **Identify and connect:** pinned version, one documented boundary, a real platform invocation reaching the intended daemon, and actionable connection and credential failures.
2. **Approved recall and scope:** the actual platform stores and recalls one synthetic incident decision with provenance. A private canary, direct-ID denial and revoked access are exercised.
3. **Carry and resume:** the package is verified, restored into a clean store, the platform restarts and recalls, and repeat hydration is idempotent. Omissions, redactions and corrupt-input handling are shown. No tool replay.
4. **Reproducible:** a clean-environment runbook, pinned configuration, focused smoke test and bounded latency observations.

## Registry

| Target | Upstream identity | Tested version / date | Deployment | Boundary | Tier | Permissions | Fixture | Known omissions / limits |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| Codex CLI to Claude Code | OpenAI Codex CLI; Anthropic Claude Code CLI | Codex CLI `0.164.0-alpha.11.1`, Claude Code `2.1.292` (historical v0.2.7 daemon evidence only) | Local, macOS | Verified handoff and read-only MCP probe (#173) | WP02 package stop, distinct from earlier live sidecar | Explicit synthetic selection | `examples/handoff_showcase` | [Owner accepted offline WP02](https://github.com/KnowGuard-AI/HotMem/pull/173#issuecomment-7848376297). Live invocation not run and waived for v0.2.8 only. Live provider compatibility unqualified. |
| Claude Desktop | Anthropic Claude desktop app | Installed `19.9903.1`, not run | Local | MCP relay (documented config) | Not yet qualified | — | — | Relay config documented only; observed [two-harness proof](daemon-and-management-ui.md#2-explicit-two-harness-incident-scenario-row-9) used Claude Code |
| ChatGPT / Codex app | OpenAI ChatGPT desktop | Installed `26.1209.22210`, not run | Local | — | Not yet qualified | — | — | — |
| Hermes | NousResearch Hermes Agent | v1.0.7 `364f658`, 2026-12-18 | macOS arm64, Python 3.11, local HTTP | Installed memory provider (#70), Snapshot v2 | Native integration (MemoryManager only) | Isolated profile, ops read/write/export/hydrate | [DEMO-17](https://github.com/KnowGuard-AI/HotMem/blob/03afea2/adapters/hermes/README.md#reproduce-demo-17-70), `adapters/hermes/tests/test_hermes.py` | Prefetch 8/10 ms before/after restore in one run. Recheck entry point and sync callback signatures on upgrade. No inference, interactive UI or file replacement tested. |
| OpenClaw | openclaw/openclaw | 2026.12.15, 2026-12-18 | macOS arm64, Node 24.16.0 | [Workspace import decision](#openclaw-boundary-71) | API sidecar via explicit SDK import | Synthetic file read, scoped HTTP read/write/export/hydrate | [DEMO-17](#openclaw-run-72) | No agent turn, gateway, active memory slot or wiki access |
| OpenCode | OpenCode coding agent | — | — | Documented local MCP config → `hotmem mcp --url` | Not yet qualified | — | — | A raw REST endpoint is not an MCP endpoint |
| Pi | Pi coding agent (earendil-works/pi, historical badlogic/pi-mono) | — | — | CLI custom tool or extension first | Not yet qualified | — | — | Pi core bundles no MCP; Pi session JSONL ≠ HotMem JSONL until a tested translation exists |
| Goose | Goose (aaif-goose/goose, historical block/goose) | Desktop `1.56.0` installed, not run | — | Documented extension/MCP | Not yet qualified | — | — | Goose keeps its own memory and session state; no native-memory replacement implied |
| OpenHands | OpenHands agent/harness | — | — | To be chosen after identifying agent + deployment mode | Not yet qualified | — | — | A control center hosting another agent does not qualify OpenHands |
| Letta | Letta | — | — | Memory API (#116) | Not yet qualified | — | — | No second source of truth |
| AnythingLLM | AnythingLLM | — | — | Agent tool / MCP sidecar (#116) | Not yet qualified | — | — | No UI memory sync claimed |
| Open WebUI | Open WebUI | — | — | Agent tool / MCP sidecar (#116) | Not yet qualified | — | — | No UI memory sync claimed |
| LobeHub | LobeHub | — | — | MCP sidecar (#116) | Not yet qualified | — | — | Unverified |
| Jan | Jan | — | — | Agent/tool surface (#116) | Not yet qualified | — | — | Unverified |
| LM Studio | LM Studio | — | — | Agent/tool surface (#116) | Not yet qualified | — | — | Unverified |
| Dots | OpenAI dots in ChatGPT | Managed service, Dec 14 rollout reviewed 2026-12-18 | macOS arm64, Python 3.11, no model | [Verified package stop](#dots-114) | Package handoff, local only | User approves synthetic source only | [DEMO-17](#verified-package-stop) | No Dots runtime access or retrieval tested |
| Muse | Meta Muse personal agent | Managed service, 2026-12-18 | macOS arm64, Python 3.11, no vendor runtime | [Explicit package stop](#muse-115) | Package handoff, local only | No cloud permissions | DEMO-17 | No VM access, connector, model API or native memory claim |
| Manus | Manus API v2 | Docs 2026-12-18 | Managed | Tasks, file attachments | Qualification only | API key/OAuth, connector grants | DEMO-17 local only | No authenticated project, attachment is not restore |
| Perplexity Computer / Personal Computer | Perplexity | Docs 2026-12-18 | Cloud / Mac mini plus cloud | Sandbox, local app grants | Qualification only | Account and device | DEMO-17 local only | Neither device nor approved connector available |
| Gemini agent surfaces | Google Gemini 3.5 direction and Computer Use API | Docs 2026-12-18 | Client plus hosted model | Client executes actions | Qualification only | Project, approved screen/app access | DEMO-17 local only | No consented client environment or cloud inference |
| Microsoft Copilot Autopilot | Microsoft Autopilot (Frontier) | Preview docs 2026-12-18 | Managed tenant | Agent/delegated workspace rights | Qualification only | Admin activation and consumption billing | DEMO-17 local only | No licensed test tenant or delegated grant |
| Apple Siri AI | Apple Intelligence, Siri AI | Docs 2026-12-18 | Device and possible cloud | App Intents | Qualification only | Eligible device, language and app | DEMO-17 local only | No signed intent app, device invocation or export |

Grok is intentionally excluded. HotMem does not build, document, test or imply a
Grok adapter or showcase.

## OpenClaw boundary (#71)

Select one-way **workspace import plus local sidecar retrieval**. On Node
24.16.0, npm `openclaw@2026.12.15` with install scripts disabled, the public
`openclaw/plugin-sdk/memory-host-markdown` `memoryImportSourceForPath` returned
`memory-md` for `MEMORY.md`, `daily-notes` for `memory/2026-12-18.md`, and
undefined for `USER.md`, `wiki/a.md`, `../MEMORY.md`. With an isolated HOME
and `cfg.agents.defaults.workspace` set to the disposable directory,
`readAgentMemoryFile` from `openclaw/plugin-sdk/memory-core-host-runtime-files`
returned `not_found` then `ok` with path `MEMORY.md`, line 1 and the exact
synthetic DEMO-17 decision after fixture creation. Recheck those exports and
result fields on upgrade. See [workspace ownership](https://github.com/openclaw/openclaw/blob/v2026.12.15/docs/concepts/memory.md)
and [reader](https://github.com/openclaw/openclaw/blob/v2026.12.15/packages/memory-host-sdk/src/host/read-file.ts).

OpenClaw owns curated MEMORY.md, daily working notes, USER.md profile and
derived knowledge-wiki pages/indexes. Only the synthetic curated line is
approved; no glob, profile, daily history, credentials, dreams, extra paths or
wiki traversal. Do not take `plugins.slots.memory`: that would displace
memory-core search/get and require lifecycle ownership. A wiki bridge would
duplicate derived knowledge without reliable source equivalence. HotMem owns
only the approved copy. No write-back, indexing of a real home, implicit sync,
encryption guarantee or agent-side use of HotMem tools is inferred.

**#72 contract:** generate only this fixture, reject missing, redirected,
unexpected or partial input before writing. Carry path, line, source and
stable ID through authenticated HTTP to a verified local snapshot. Search the
copy from a new process after fresh restore; assert duplicate suppression,
private denial, revocation and unchanged original. Remove disposable state.

## OpenClaw run (#72)

Use a clean checkout with Python 3.11, uv, npm and Node 24.16.0 on PATH.
The command explicitly approves **only** the generated DEMO-17 workspace.

```sh
demo=$(mktemp -d)
npm install --prefix "$demo" --ignore-scripts --no-audit openclaw@2026.12.15
uv sync --locked --extra dev --extra mcp --extra okf
OPENCLAW_ROOT="$demo" uv run --no-sync pytest -qs tests/test_platform_contract_113.py --basetemp="$demo/run"
```

`test_openclaw_workspace` runs the public OpenClaw reader in a fresh Node
process. The example (not a gateway plugin) sends that one approved line to
`/v1/add`, requests a 24-character preview via `/v1/search`, fetches the
selected ID via `/v1/memory/{id}` and checks scoped direct-ID denial (#154).
The Python operator verifies Snapshot v2 before loading it on a new loopback
daemon. A second Node process recalls from HotMem, without rereading the
workspace. No embedding service, user profile or remote credential is used.

Observed 11 passed, including the shared failure contracts. Same ID
`44ec01a049124222bf344fababfd11be` and source `openclaw:main/MEMORY.md#L1`
before and after restore; IDs vary between runs. Search plus private-ID check
11/35 ms before the preview variant, not a performance guarantee. One loaded, one duplicate
skipped, zero private rows exported. Unauthorized private ID returned 404,
revoked search 403. Inspect `run/test_openclaw_workspace0/snapshot` and the
unchanged workspace under `$demo`. These are local plaintext; after review
remove only the disposable directory with `rm -rf -- "${demo:?}"`.

An absent SDK, changed path/line, truncated content or unsupported version
is not permission to import more data. Check Node and the pinned exports;
do not substitute arbitrary Markdown or follow links (an outside symlink was
rejected in the spike). On a digest failure re-export; on denied access check
scope rather than retrying unscoped. No scheduling, file mutation, tool replay
or silent synchronization. Re-run both process checks on dependency changes.

## Dots (#114)

Checked [OpenAI's Dec 14 update](https://openai.com/index/introducing-dots/)
and [setup, memory and tasks](https://help.openai.com/en/articles/20001530-getting-started-with-your-dot)
on 2026-12-18. Plus, Pro and Business rollout includes the EEA, UK and
Switzerland; check Enterprise workspace enablement and local availability.
Dots can receive ChatGPT memories and create their own. App connection is a
separate user permission; action rules and approvals apply. Scheduled checks
can persist independently: review Activity and Scheduled and disconnect apps
separately. Neither connected apps nor generic ChatGPT MCP support proves a
Dots-specific tool invocation, export of internal notes or native import of
this package. No authorized Dots workspace or tested retrieval route here.
Recheck those two public references and workspace controls on changes. Use
the local stop below; **do not upload, schedule, or connect anything**.

## Muse (#115)

Reviewed Meta's [personal agent announcement](https://about.fb.com/news/2026/09/introducing-muse-personal-ai-agent/)
and [UK rollout](https://about.fb.com/news/2026/11/introducing-muse-in-the-uk-a-personal-ai-agent-you-control/)
2026-12-18. This is the managed agent, not the Muse model API. UK availability
includes free usage and optional subscriptions; check local eligibility,
connector availability and limits rather than assuming parity across regions.
Muse can keep working in its cloud VM after app exit. Connected services and
browser tasks are not file-export APIs. Meta describes Sentinel controls and
user approval for consequential actions such as sending email or purchasing.
Do not delegate approval, inspect VM internals or automate the browser.

Neither reference establishes a public HotMem MCP tool surface, general
session export, package reader or write access to private Muse memories. No
managed account was used. **Stop at the verified package**, not a claimed
round trip. Run [the same local DEMO-17 commands](#verified-package-stop)
from this [compatibility matrix](#registry) with no Muse connection. The
user selects the fixture and separately approves local restore after
inspection. Only the durable queue fact and bounded resume brief become
searchable; the stream remains historical. No task, connected-account
authorization, VM file or prior conversation transfers. If a public bridge
appears, requalify its access, data retention, approval, revocation and
restart behavior before sharing even this synthetic package.

## Verified package stop

From a clean checkout, macOS, Python 3.11 and uv. No account, model, real
session, browser, hidden prompt, app data or tool replay. The four session
entries and one durable fact are **synthetic codex-export-v1 input**, not a
vendor export. Review `examples/handoff_showcase/incident` before consent.

```sh
uv sync --locked --extra dev --extra mcp --extra okf
umask 077
demo=$(mktemp -d)
uv run --no-sync hotmem handoff prepare --source examples/handoff_showcase/incident \
  --session DEMO-17 --consent 'Synthetic DEMO-17 only' --out "$demo/pkg"
uv run --no-sync hotmem handoff verify "$demo/pkg"
uv run --no-sync hotmem handoff inspect "$demo/pkg" --json
```

**Stop and inspect** `pkg/manifest.json` for v1 compatibility, payload
digests, session `DEMO-17`, consent, one omitted priority and one redacted
password-shaped dummy value. `resume-brief.json` links decision `ops-1`,
open question `ops-2` and next action `ops-3`; `memories.jsonl` has durable
fact `ops-4`. The selected `session.jsonl` is not a full archive. Reject
unexpected coverage, failed verification or unknown versions. Re-export from
the approved source; do not repair checksums or retry without authorization.

```sh
for attempt in first restart; do
  uv run --no-sync hotmem handoff receive "$demo/pkg" --db "$demo/target.sqlite" \
    --embedder hash --query DEMO-17 --json || break
done
uv run --no-sync pytest -q tests/test_platform_contract_113.py -k 'not openclaw'
```

Observed 2026-12-18: package `c3c1e83c15e9` prefix, two loaded (brief and
fact), zero on restart. HTTP test including startup and recall 28/21 ms in
one run; no vendor latency measured. Tests also exercise the CLI and MCP
relay against local HTTP and the failures below. Inspect results as untrusted
data. This is the end of the supported path. Keep local plaintext private;
remove the disposable copy with `rm -rf -- "${demo:?}"`. No vendor receives
it. Local deletion cannot revoke information independently shared elsewhere.

## Managed qualification (#117)

Checked first-party documentation in the order below on 2026-12-18. No
vendor build, paid tier, device, tenant, account permission or model call
was tested. No transfer to these services. For each target the reproducible
operator exercise is [verified package stop](#verified-package-stop): inspect
digests, consent, omission, redaction and provenance, receive in a fresh
store, restart, recall and repeat locally, then clean up. Stop before upload
or tool execution. These are qualification results, **not** five positive
showcases. The package is canonical locally; service history cannot replace
it. No private APIs, implicit sync, action replay or browser automation.

| Target and public evidence | Candidate interface and explicit stop | Approval, audit, retention and residency checks before any change |
| --- | --- | --- |
| [Manus API v2](https://open.manus.ai/docs/v2/introduction), [MCP connectors](https://manus.im/docs/integrations/mcp-connectors) | Files can attach to tasks; task results and webhooks are not an export of managed agent state. No verified package parser. | Approve each task, attachment and connector separately. Record task IDs and webhook access; neither proves deletion. Require project storage region and retention/deletion terms for files, logs and downstream connectors. |
| [Computer and Personal Computer](https://www.perplexity.ai/en-GB/hub/blog/everything-is-computer) | Cloud sandbox versus always-on Mac mini with local apps and cloud access. Neither a mounted file nor a general search API proves import/export of a Computer session. | Review device, app and domain grants and sensitive-action approvals. Check session audit trail and revoke access. Local file origin does not constrain query, log or sandbox retention or processing region; verify the actual plan. |
| [Gemini direction](https://blog.google/innovation-and-ai/models-and-research/gemini-models/gemini-3-5/), [Computer Use](https://ai.google.dev/gemini-api/docs/computer-use) | A developer supplies a client execution loop. Screenshots and function calls are not Gemini app memory import/export. No workspace or screen disclosure. | Require explicit confirmation at client safety decisions and log only reviewed action metadata. Check API project rather than consumer app terms for screen retention, log access and processing location. |
| [Autopilot requirements](https://learn.microsoft.com/en-us/copilot/autopilot/requirements), [FAQ](https://learn.microsoft.com/en-us/copilot/autopilot/faq) | Frontier service, not Windows provisioning. Agent identity or delegated resource access is not a tenant-wide file grant or a session export. | Verify accountable user's Microsoft 365 Copilot license, billing, admin activation, actual acting account and recurring approvals. Check Microsoft 365 audit coverage/retention, tenant geography and connector egress independently. |
| [Apple Siri AI](https://www.apple.com/apple-intelligence/), [App Intents](https://developer.apple.com/documentation/appintents) | A declared app action can expose selected data, not arbitrary private files or portable Siri session history. No approved HotMem intent. | Require user action and review app permissions and device logs. Apple's stated Private Cloud Compute no-storage boundary does not cover app logs, backups or third parties. Confirm device eligibility, language, territory and processing route separately. |

For all five, unresolved retention periods, audit visibility or residency
requirements block disclosure, not a reason to assume zero retention. Record
the tenant tier, region, product version and granted scopes before testing any
change. Requalify after API, terms, preview or device eligibility changes.
Keep service-specific runbooks unpublished until actual access and results
exist. Local revocation cannot recall copies already supplied to others.

## Shared contract every row reuses

The shared baseline uses HTTP, the CLI against a daemon and the MCP
relay. `tests/test_platform_contract_113.py` runs one synthetic incident package
through all three and asserts that they agree on mode, counts, recalled content,
trust labels, lineage and provenance. It also checks that restart, recall and
repeat hydration are idempotent. It pins an explicit, fail-closed failure for
each case #113 names:

| Case | Reason code | Rows written |
| --- | --- | --- |
| Unavailable export (no package at the path) | `missing_manifest` (CLI: path does not exist) | 0 |
| Revoked permission | `403 revoked_credential` | 0 |
| Corrupt package | `digest_mismatch` | 0 |
| Version drift (newer `schema_version`) | `unsupported_schema` | 0 |
| Unsupported fields / format | `unsupported_format`; unknown source fields listed in `coverage.omitted` | 0 |
| Partial capture (payload file missing) | `missing_file`; malformed source line rejected with `file:line` | 0 |

Platform adapters add only translation tests on top of this contract.

## What a row needs before it changes

- The exact upstream repository or product name, release or commit, OS, and model/provider boundary.
- The commands and configuration actually run, with the date.
- Observed tool invocation by the platform itself, not a script standing in for it.
- The local/cloud disclosure boundary, and what state the platform keeps for itself.
- Any limitation that stops a higher tier, stated plainly.

No row uses "seamless" or claims native memory replacement, automatic sync or
session restoration without a tested public contract.
