# Release, Versioning, and Packaging Policy

Approved on 2026-10-25. Package versions identify published releases. Ordinary
feature, fix, documentation, and chore PRs can merge without a version bump;
several PRs can contribute to one release. A focused urgent fix may justify its
own release.

Implementation of the version/packaging checks is tracked in
[#129](https://github.com/KnowGuard-AI/HotMem/issues/129); the Daemonite feature
release is tracked in [#130](https://github.com/KnowGuard-AI/HotMem/issues/130).

## Release sequence

| Target | Commitment |
| --- | --- |
| `0.2.7` | Deliver the owned-memory core (`#94`, `#96`, `#98`, `#99`, `#100`), shared daemon and scoped disclosure (`#109`, `#110`, `#111`), native Claude/Codex task sync (`#125`), minimal management/detachable interface, and two-harness incident proof in [#112](https://github.com/KnowGuard-AI/HotMem/issues/112). |
| `0.2.8` | Retained showcase and adoption scope in [#131](https://github.com/KnowGuard-AI/HotMem/issues/131): Hermes `#70`, OpenClaw `#71`–`#72`, Dots/Muse and personal-agent qualification `#113`–`#117`, the v0.2.8 handoff, and accepted privacy, retrieval, lineage, and security improvements. `#95`, `#97`, `#105`, `#106`, and `#116` were transferred to v0.2.9 with their full acceptance. |
| `0.3.0` | Next planned desktop feature release ([#130](https://github.com/KnowGuard-AI/HotMem/issues/130) & [#129](https://github.com/KnowGuard-AI/HotMem/issues/129)): complete Daemonite tray/pop-up integration, common memory operations, safe memory swaps, and supported system relay controls. |
| `1.0.0` | A deliberate commitment to a documented stable public API and compatibility contract. |

The `0.2.7`–`0.2.8` feature/showcase sequence and planned `0.3.0` release are
owner-approved transition targets; `0.2.8` includes new functionality under the
existing patch number. Beginning with `0.4.0`, planned feature releases advance
the minor number: `0.3.0` → `0.4.0` → `0.5.0`. Patch
increments (for example, `0.3.1` or `0.4.1`) are reserved for fixes,
documentation changes, and essential housekeeping; planned feature work does
not go into a patch release. Before `1.0.0`, an incompatible public API change
requires a minor increment, migration notes, and an explicit compatibility
decision. Released artifacts are immutable; corrected contents require a new
version.

## Product versions and compatibility

Use `pyproject.toml` as the authoritative HotMem product version. The Python
distribution, runtime, daemon/CLI, and desktop distribution report that same
product release. Platform build identifiers may supplement it.

TypeScript clients and ecosystem adapters remain separately versioned packages.
Publish them when their own changes require a release and declare the supported
HotMem range and tested core/adapter combinations. Their version numbers do not
need to match the core product number. A difference alone is not a defect.

Record the renderer dependency by its own pinned version or revision. Protocol,
record, snapshot, interchange, and identity-algorithm versions are separate
compatibility contracts. Change them only when their contracts require it, with
the corresponding reader behavior and migration or rejection rules.

## Release PR and package cut

1. Merge the intended implementation PRs and record their changes under
   `Unreleased`. Identify remaining acceptance and compatibility limits.
2. Prepare one release PR that aligns the authoritative version, runtime
   `__version__`, `uv.lock` editable-root entry, release notes, and the metadata
   of every included product artifact. Record independently versioned packages
   and dependency pins in the release compatibility mapping.
3. Build and install the intended artifacts. Compare installed Python metadata,
   CLI/daemon version reporting, and the intended tag. When a desktop/container
   artifact is included, check its version, core compatibility, and source
   revision against the same release mapping. Verify published dependency and
   platform claims using the declared supported combinations.
4. Review and merge the release PR, then verify the tag, publication, artifact
   identities, and release links. Development builds use a source revision or
   distinct prerelease identifier rather than replacing a published version.

Today, changing `pyproject.toml` on `main` invokes the auto-tag workflow. If its
version has no existing tag, the workflow creates `v<version>` and dispatches
the PyPI release workflow. Treat the release PR merge as publication intent.
The existing workflow checks Python metadata/runtime/tag consistency; broader
lockfile, desktop, container, and adapter checks remain implementation work
until their evidence is recorded. This policy does not itself bump a package,
publish a release, or prove those additional checks exist.

## Daemonite integration boundary

Daemonite is HotMem's planned desktop interface: a persistent system tray entry
and Docker-inspired click-to-open mini pop-up. HotMem owns its interface,
KnowGuard-inspired theme, tray integration, daemon lifecycle, store identity,
permissions, execution, and durable memory. The [desktop direction](daemonite-desktop.md)
records the Tauri 2/Rust shell, static TypeScript UI and Python packaging baseline.
The interface returns typed actions to the authenticated daemon boundary.

The first slice installs/starts or connects to HotMem, opens the tray pop-up,
shows the selected store and observed client state, performs one permitted
operation, and dismisses the pop-up while the daemon and clients continue.
The full feature release adds the committed common-operation map, safe memory
switching, and supported relay lifecycle controls with actual backend results.
Record the first desktop target, supported platforms, and failure/recovery
limits from observed runs.

Memory swaps, verified context handoff, native provider-session continuation,
and cross-device synchronization have distinct contracts. A tray control does
not establish all of them. Existing v0.2.7 acceptance remains in its own release.

Product docs, issues, packages, and release notes use HotMem/KnowGuard ownership
and product language. Private organizational provenance stays out of those
surfaces. Record actual shipping dependencies and their license obligations.
The core remains headless and independent of the desktop interface.

## Public language review (2026-12-22)

Baseline: `9cc9beb`, [v0.2.8](https://github.com/KnowGuard-AI/HotMem/releases/tag/v0.2.8)
and the visible GitHub records at review time. This is the
[#97](https://github.com/KnowGuard-AI/HotMem/issues/97) terminology review,
not a migration of the product identity owned by [#83](https://github.com/KnowGuard-AI/HotMem/issues/83).
Use the [contributor vocabulary](https://github.com/KnowGuard-AI/HotMem/blob/main/CONTRIBUTING.md#public-language).

| Surface checked | Finding and disposition |
| --- | --- |
| 104 open and closed issue titles and bodies | Keep #67 and #69 as historical technical specifications, with [#175](https://github.com/KnowGuard-AI/HotMem/pull/175) as the current clone evidence. Use public engineering references in #48, #49, #109, #111, #112, #113, #125 and #131, including the #125 title. Describe #101 as cross-runtime continuity. Keep #97's disclosure rule generic. Point #83 and #111 to the [current guide](daemon-and-management-ui.md) and #130 to the [desktop design](daemonite-desktop.md), not a retired branch. |
| 114 issue and PR discussion comments | Keep the technical constraints and dates in #49, #67, #68, #73, #79, #87-#90, #92 and #112. Replace non-public citations with the relevant contract, spike or release evidence. No comment on #69 needed correction. |
| [25 labels](https://github.com/KnowGuard-AI/HotMem/labels) and descriptions | Describe `priority:p0` and `priority:p1` by technical impact, `area:partnership` by public examples and `v0.2.9` by release scope. Preserve label names and assignments. |
| [11 milestones](https://github.com/KnowGuard-AI/HotMem/milestones) | Use technical outcomes for milestones 3 and 6. Distinguish historical scheduling in 19-21 and 23 from the [current transfer index](https://github.com/KnowGuard-AI/HotMem/issues/153). Do not move issues or change dates. |
| Project fields | GitHub GraphQL returned no linked repository projects or project items across the 104 issues. No visible fields to edit; this says nothing about inaccessible projects. |
| PR template and badges | The template checked tests, lint and dependencies but not disclosure. Link the publication checklist. The six README badges identify CI, package, Python versions, coverage, MIT and Ruff, not platform qualification. |
| Roadmaps and linked docs | Compare #147/#153 with the release sequence, [daemon runbook](daemon-and-management-ui.md) and [vision](vision-and-canon.md). Keep collaboration examples and distinguish design from shipped behavior. Cite public issues and retain measured limits. |
| Release notes | Screened 15 GitHub releases through v0.2.8. Preserve published credits and tags. In the repository changelog and linked interchange/delta notes, reference public technical contracts rather than planning identifiers. |

### Proposed wording for historical records

These are editorial replacements, not changes to acceptance, quoted output or
the state of closed issues. Preserve authorship, dates, measured results and
the original distinction between observations and proposals.

- #67: **Define the HotMem v1 interchange record and portable workspace package**.
  In the manifest comment: "Proposed fields require contract review; see the
  [interchange contract](https://github.com/KnowGuard-AI/HotMem/blob/main/docs/okf/interchange-v1.md)."
  #69: **Verify portable workspace export and clean, repeatable hydration**.
  Keep the original scope and examples; these titles are alternatives, not
  a requirement to remove company terminology.
- #1, #3-#7, #78 and #80: "The original proposal was outside the local runtime
  scope. Later optional retrieval work has its own evidence requirements."
  Keep the individual decisions and reasons for closing each proposal.
- #35, #37, #38, #41-#43 and #51: "HotMem records local state and signals
  readiness. External callers handle tier movement, replication and analytical
  execution." Use the applicable clause only. Describe unsupported formats
  by status and behavior without altering literal historical error output.
- #131 and #142-#144: "HotMem stores provenance and enforces scoped access.
  Callers decide which competing claim to approve." See the [API](api.md).
- #48, #49, #68, #73, #79, #87-#90 and #92: cite the relevant public spike or
  contract. "A local measurement is not a system-wide latency guarantee."
  Preserve ingestion, invalidation, annotation and rebuild constraints.
- #101, #109, #111-#113, #125 and #131: "Cross-runtime continuity is bounded by
  the handoff report. Client observations are separate from release acceptance."
  Use #125 and PR #133 for task engineering, #112 for local collaboration and
  #131 for the showcase. For #125 use "Discover Codex and Claude task syncing
  through HotMem MCP". Refer to downstream compatibility checks by function.

## v0.2.7 Release Compatibility Mapping & Known Limits

| Surface / Contract | Version / Identifier | Notes |
| --- | --- | --- |
| Core Python package & runtime (`pyproject.toml`, `hotmem.__version__`, `uv.lock`, CLI/daemon) | `0.2.7` | Authoritative product release version for [#112](https://github.com/KnowGuard-AI/HotMem/issues/112). |
| TypeScript client (`ts/package.json`) | `@hotmem/client@0.2.4` | Independently versioned; compatible with HotMem `0.2.7` `/v1` HTTP daemon contract. |
| SQLite store schema | `v7` | Auto-migrates from `v1`–`v6`; adds `store_meta`, `operation_ledger`, namespace-scoped identity (`v6`), and `memory_tombstones` (`v7`). |
| Memory Record schema | `schema_version: 2` | 27-field inventory (`#99`); reader remains backward-compatible with `schema_version: 1`. |
| Snapshot v2 manifest & semantic identity | `format_version: 2`, `snapshot_id_version: 2` (`hotmem-snapshot-id-v2`) | Deterministic semantic digest (`#96`); legacy v1 content-hash-list snapshots remain verifiable with explicit compatibility status. |
| Interchange & handoff packages | `hotmem-interchange-v1`, `hotmem-handoff-v1` | Compatible with `v0.2.5` / `v0.2.6` artifacts. |
| Replay cursor & session envelope | `hmc1` (`v1`), `hotmem-session-v1` | Single-writer sequential event log (`#94`) and explicit caller/harness/session provenance (`#111`). |
| Qualified native client surfaces | Claude Code CLI `2.1.292`, OpenAI Codex CLI `0.164.0-alpha.11.1` (`codex exec`) | Verified across both `#125` task sync and `#112` two-harness incident decision recall. |

**Known limits in v0.2.7:**

- Daemon policy enforces caller, namespace, operation, and share-approval isolation across HTTP and MCP relay boundaries; it does not sandbox OS processes running as the same local user with direct filesystem access to the SQLite database, backing files, or `policy.json`.
- Snapshots, interchange packages, and handoff bundles provide SHA-256 integrity verification and scoped redaction/omission, not encryption or cryptographic signing at rest.
- Event replay (`hmc1`) targets a single-writer sequential log. [#95](https://github.com/KnowGuard-AI/HotMem/issues/95) reconciles the [shipped clone contracts](https://github.com/KnowGuard-AI/HotMem/blob/main/docs/okf/company-brain-interchange.md#9-clone-reconciliation), not divergent histories or automatic multi-writer merge.

## v0.2.8 Release Compatibility Mapping & Known Limits

| Surface / Contract | Version / Identifier | Notes |
| --- | --- | --- |
| Core Python package and runtime (`pyproject.toml`, `hotmem.__version__`, `uv.lock`, CLI/daemon) | `0.2.8` | Authoritative HotMem product version for [#131](https://github.com/KnowGuard-AI/HotMem/issues/131). |
| Python support | `>=3.11`; CI covers 3.11–3.14 | The v0.2.8 release CI matrix is the qualification source. |
| TypeScript client | `@hotmem/client@0.2.4` | Independently versioned; exercised against the v0.2.8 HTTP contract in CI. |
| SQLite store schema | `user_version=7` | Existing stores migrate in place; temporal fields are added compatibly. |
| Memory Record | `schema_version: 2` | Temporal fields and derivation lineage are preserved; schema v1 remains readable. |
| Snapshot and semantic identity | Snapshot `format_version: 2`; `snapshot_id_version: 2` | Snapshot v2 remains the portable, integrity-checked format. |
| Interchange and handoff | `hotmem-interchange-v1`; `hotmem-handoff-v1` | The v0.2.8 handoff uses the existing versioned format; no native-session migration contract is claimed. |
| Default embedder | `potion-base-8M`; `model2vec==0.10.0` | Model files are pinned and checksum-verified; provision with `hotmem model fetch`. No implicit startup download or fallback. |
| Platform qualification | See [`docs/platform-registry.md`](platform-registry.md) | Distinguishes tested integrations, local package boundaries, and qualification-only results. No authenticated managed-agent invocation is claimed. |

**Known limits in v0.2.8:**

- The live Claude continuation was not run and is waived for v0.2.8 only by the [release-owner decision](https://github.com/KnowGuard-AI/HotMem/pull/173#issuecomment-7848376297). Live provider compatibility remains unqualified; no provider quota or spend was used.
- Managed-agent targets have public-surface qualification evidence only; no authenticated managed-agent/cloud invocation or vendor transfer was performed.
- Native Windows operator use, Linux rootless/SELinux operation, and actual power-loss behavior were not validated in v0.2.8. The supplemental WP25 qualification work is assigned to [#130](https://github.com/KnowGuard-AI/HotMem/issues/130).
- Snapshots and handoff packages verify integrity and report redactions/omissions; they do not encrypt or cryptographically sign data at rest. The runtime remains local-first and does not provide hosted sync or automatic multi-writer conflict resolution.
