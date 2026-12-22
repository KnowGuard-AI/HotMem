# OKF: Portable Company Brain and Ecosystem Strategy

Status: Accepted
Owner: HotMem maintainers
Last updated: 2026-12-22
Scope: Portable memory interchange, company-brain cloning, and ecosystem demonstrations

## 1. Purpose

HotMem uses JSONL as its canonical memory interchange stream. Use the
[interchange v1 contract](interchange-v1.md) for verified plain or compressed
packages and [Snapshot v2](../snapshot-v2.md) for snapshot directories with
optional attachments. Sections 2-8 record the original design and sequence,
not current delivery status. See the reconciliation below for shipped behavior.

This direction makes HotMem the local-first runtime for agent memory that can
be inspected, transferred, restored, and integrated without requiring a
proprietary hosted control plane.

## 2. Strategic Decision

The intended model is:

```text
knowledge source or agent memory
  -> deterministic importer or HotMem dump
  -> versioned JSONL interchange stream
  -> checksummed compressed package
  -> verify and hydrate
  -> runnable HotMem company-brain clone
```

JSONL is the protocol layer. Compression is a transport concern. A manifest is
the trust and compatibility layer. The SQLite mount remains HotMem's local
runtime store.

The first release is a trusted local transfer and clone workflow. It must not
claim encryption, signing, remote synchronization, or multi-writer conflict
resolution until those capabilities are explicitly designed and implemented.

## 3. Compatibility Commitments

- Existing JSONL and JSONL.GZ hydrate and snapshot workflows remain supported.
- New package metadata is additive and versioned.
- Hydration is idempotent and reports loaded, skipped, and invalid records.
- Content hashes, source identity, source paths or URIs, and provenance remain
  available after import and hydration.
- Stored embeddings are reused only when compatible. Otherwise, HotMem may
  re-embed from the canonical record content.
- The core remains local-first, SQLite-backed, and free of required external
  services or storage engines.

## 4. Input Formats

The first importer targets are:

1. Google Open Knowledge Format v0.2 bundles: Markdown, YAML frontmatter,
   hierarchy, links, provenance, freshness, and generated `index.md` files.
2. Karpathy-style living Markdown wikis: an index, compact linked pages, and
   a clear separation between preserved source material and compiled knowledge.
3. Existing HotMem JSONL, JSONL.GZ, and supported snapshot artifacts.

Importers run locally. They preserve source identity and hashes, do not fetch
remote links, and reject paths that escape the selected bundle root. Imported
material is evidence for memory retrieval, not an automatic declaration that
every source claim is verified or safe to act on.

## 5. Ecosystem Demonstrations

### Hermes Agent

`hotmem-hermes` is the reference deep integration. The showcase should prove
that HotMem persists and retrieves useful memory across the Hermes lifecycle,
then survives a dump and hydrate cycle. It should use the existing memory
provider contract rather than introduce a second Hermes integration path.

### OpenClaw

OpenClaw currently has a Markdown workspace-memory model and pluggable memory
engines. The first HotMem issue is a compatibility spike that chooses and
documents the supported boundary: workspace import and sidecar retrieval,
memory-plugin integration, or a wiki bridge. No public claim of native
replacement should be made before that spike is complete.

## 6. Delivery Sequence

1. Define the interchange and clone-package contract, including schema,
   manifest, integrity, provenance, and compatibility tests.
2. Build the OKF and living-wiki importer to deterministic JSONL.
3. Build and verify the dump, compressed package, and clean-instance hydrate
   workflow.
4. Publish the Hermes reference showcase.
5. Complete the OpenClaw compatibility spike, then publish the chosen
   integration showcase.
6. Design incremental sync only after the clone workflow is stable. It needs
   an explicit delta, ordering, provenance, and conflict contract.

## 7. Boundaries and Open Questions

- HotMem is not becoming a remote data lake, distributed database, or required
  vector service.
- Relational, vector, cache, and data-lake integrations belong behind optional
  adapters. They must not replace the canonical local memory record or make
  external services mandatory.
- The documented Snapshot v2 directory contract and the active hydrate and
  snapshot implementation must be verified together before the clone package
  is marketed as a stable public contract.
- Incremental synchronization needs a deliberate conflict policy. Whole-brain
  clone and restore ship first.

## 8. Issue Relationship

GitHub issues own implementation scope and acceptance criteria. The current
delivery set is:

1. [#67 Interchange and clone-package contract](https://github.com/KnowGuard-AI/HotMem/issues/67)
2. [#68 OKF and living-wiki import](https://github.com/KnowGuard-AI/HotMem/issues/68)
3. [#69 Verified portable company-brain dump and hydrate](https://github.com/KnowGuard-AI/HotMem/issues/69)
4. [#70 Hermes Agent reference showcase](https://github.com/KnowGuard-AI/HotMem/issues/70)
5. [#71 OpenClaw compatibility spike](https://github.com/KnowGuard-AI/HotMem/issues/71)
6. [#72 OpenClaw reference showcase](https://github.com/KnowGuard-AI/HotMem/issues/72)
7. [#73 Incremental company-brain synchronization](https://github.com/KnowGuard-AI/HotMem/issues/73)

Update this note when an issue changes the direction or when an implementation
contract becomes public behavior.

## 9. Clone reconciliation

The 2026-09-14 progress note described steps 1-3 on `codex/company-brain-67-69`.
[PR #102](https://github.com/KnowGuard-AI/HotMem/pull/102) supersedes that
in-flight status. [#95](https://github.com/KnowGuard-AI/HotMem/issues/95)
checks the resulting contracts against v0.2.8 (`7797968`), not just the PR.
S and A refer to scope and acceptance bullets in their original order.

### [#67](https://github.com/KnowGuard-AI/HotMem/issues/67): interchange contract

| Item | Disposition | Evidence and limits |
| --- | --- | --- |
| S1, A1: JSONL record fields | verified-current | [Schema](interchange-v1.md#1-record-schema) distinguishes required, conditional, optional and forward-compatible fields; [record fixtures][records] cover legacy normalization and unknown metadata keys. |
| S2: manifest | verified-current | [Manifest](interchange-v1.md#6-manifest) and [writer tests][package] cover format/version, count, logical content ID, stored and decompressed digests, source and embedding descriptors. Mount/cursor fields are additive. |
| S3: compressed transfer | verified-current | [Transport](interchange-v1.md#4-compression-and-transport) specifies JSONL.GZ; [plain/gzip comparison][package] does not require identical gzip bytes across zlib builds. |
| S4: idempotent reporting | verified-current | [Restore tests][restore] distinguish `loaded`, `skipped_dupes` and `invalid`. Invalid records are not integrity failures. |
| S5: stored vectors | verified-current | [Descriptor fixtures][records] check model, dimensions and vector validity. [Restore tests][restore] distinguish reuse from rebuilding with the active embedder. |
| S6: Snapshot v2 directory | verified-current | [Directory contract](../snapshot-v2.md) and [round trips][snapshot] cover manifest, records, metadata and opt-in attachments. A file reference alone does not transfer source bytes. |
| S7: compatibility and round-trip fixtures | verified-current | [Legacy and v2 records][records], [package restores][restore] and [snapshot round trips][snapshot] exercise distinct readers. |
| A2: verify before hydration | verified-current | [Package reader][reader] verifies before inserting; [restore tests][restore] check unchanged target state and rollback. |
| A3: deterministic logical identity | verified-current | [Package tests][package] vary insertion order and compression. Content-set `logical_id` is not the [Snapshot semantic ID][identity] or a replay cursor. |
| A4: existing JSONL and JSONL.GZ | verified-current | [Legacy tests][snapshot] exercise plain and gzip streams without requiring package manifests. These streams do not acquire package integrity guarantees. |
| A5: duplicate-free clean restore | verified-current | [Clean, repeated and namespace-scoped restores][restore] skip duplicates within a namespace, not equal content across namespaces. |
| A6: actionable checksum failure | verified-current | [Bit-flip test][restore] expects `digest_mismatch`; the [reader][reader] identifies the file and expected/actual digests. |

### [#69](https://github.com/KnowGuard-AI/HotMem/issues/69): verified dump and restore

| Item | Disposition | Evidence and limits |
| --- | --- | --- |
| S1: CLI and API | verified-current | [Surface tests][surfaces] exercise `snapshot --package`, `--gz`, verification, HTTP export/restore and corrupt-package rejection (409). |
| S2: versioned manifest and payload | verified-current | [Layout tests][package] check `hotmem-interchange-v1` with `memories.jsonl` or `memories.jsonl.gz`. This is not a gzipped Snapshot v2 directory. |
| S3: provenance and compatible vectors | verified-current | [Clone test][clone] compares source URI, checksum, provenance and metadata; [reuse test][reuse] checks zero embedding calls. |
| S4, A3: integrity failures halt restore | verified-current | [Failure variants][failure] leave the preexisting target fingerprint unchanged. Checksums do not authenticate the sender. |
| S5, A2: idempotent counts | verified-current | [Retry][clone] loads 0 and skips 3 after an initial 3 loaded, 0 skipped, 0 invalid. Retrieval stays unchanged. |
| S6, A1: source to clean instance | verified-current | [Executable example][clone] imports a synthetic wiki into a source database, writes the package and restores another database. Run it below. |
| S7: retrieval compatibility | verified-current | [Search probes][clone] compare identifiers and rounded scores before and after restore, including a separate gzip run. |
| A4: vector compatibility | verified-current | [Embedding tests][reuse] reuse compatible vectors and rebuild incompatible ones from usable text. Equal dimensions alone are insufficient. |
| A5: legacy snapshot and hydrate | verified-current | [Legacy snapshot tests][snapshot] and [old-format clone gate][clone] exercise plain and gzip flows alongside the package reader. |

From a development checkout, run the source-to-target example and gzip variant
in pytest's temporary directories, without using a live mount:

```sh
uv run pytest -q tests/test_e2e_clone.py -k 'full_clone_gate or gate_gz_package_parity'
```

### Disposition and ownership

Keep #67 closed as delivered by the written contract and #69 closed as
delivered by the verified workflow. No remaining requirement above needs a
split. The proposed extra manifest fields in [section 6.1](interchange-v1.md#61-proposed-fields-not-emitted-pending-contract-review-per-adr-003)
are separately deferred pending contract approval, not required v1 fields.

Use the existing foundation records rather than duplicating acceptance:
[mount lineage and cursors #94](https://github.com/KnowGuard-AI/HotMem/issues/94),
[semantic snapshot identity #96](https://github.com/KnowGuard-AI/HotMem/issues/96),
[mutation and tombstone replay #98](https://github.com/KnowGuard-AI/HotMem/issues/98),
[record fidelity #99](https://github.com/KnowGuard-AI/HotMem/issues/99) and
[namespace-safe deduplication #100](https://github.com/KnowGuard-AI/HotMem/issues/100).
Restoring a package does not reconcile divergent writers.

[clone]: https://github.com/KnowGuard-AI/HotMem/blob/7797968/tests/test_e2e_clone.py#L103-L213
[surfaces]: https://github.com/KnowGuard-AI/HotMem/blob/7797968/tests/test_package_surfaces.py
[failure]: https://github.com/KnowGuard-AI/HotMem/blob/7797968/tests/test_package_hydrate.py#L356-L391
[reuse]: https://github.com/KnowGuard-AI/HotMem/blob/7797968/tests/test_package_hydrate.py#L273-L318
[records]: https://github.com/KnowGuard-AI/HotMem/blob/7797968/tests/test_interchange_record.py
[package]: https://github.com/KnowGuard-AI/HotMem/blob/7797968/tests/test_package.py
[restore]: https://github.com/KnowGuard-AI/HotMem/blob/7797968/tests/test_package_hydrate.py
[reader]: https://github.com/KnowGuard-AI/HotMem/blob/7797968/src/hotmem/interchange/hydrate.py#L414
[snapshot]: https://github.com/KnowGuard-AI/HotMem/blob/7797968/tests/test_snapshot_v2.py
[identity]: https://github.com/KnowGuard-AI/HotMem/blob/7797968/tests/test_snapshot_identity.py
