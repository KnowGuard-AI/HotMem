# v0.2.8 Acceptance: #162 Exposure Defaults and #163 Durable Revocation

This page maps each acceptance bullet in #162 (WP31) and #163 (WP32) to the
tests or observed runs that support it. It also states what was not verified.
It is evidence for review readiness only. PR CI, including the Windows job,
has not run on this branch. A local strict docs build was run on 2026-12-12;
the exact locked docs CI environment has not been run.

- Branch: `codex/hotmem-162-163`, base `80584aa` (merge of #161).
- Code under test: `0ebedd1`. Later commits on the branch change only docs
  and add one test (`ea13529`).
- Date of all runs: 2026-12-11 (UTC).
- Environment: macOS 27.2.1 arm64, Python 3.11.9 (uv venv, editable install),
  Docker Desktop 24.0.2 (aarch64), LAN interface `en0` = `192.168.0.225`.

Test paths below are relative to `tests/`. `rev163` means
`test_revocation_durability_163.py`.

## Traceability matrix

### #162: network exposure defaults

| # | Acceptance bullet | Tests | Observed run evidence | Status |
|---|---|---|---|---|
| 162-1 | CLI default remains loopback | `test_cli.py::test_serve_binds_loopback_by_default`, `test_serve_loopback_hosts_need_no_policy` | Run N1: listener `127.0.0.1:18712` only; loopback 200; LAN address refused | Verified |
| 162-2 | Documented/default Docker publication is host-loopback only | `test_cli.py::test_quickstart_docker_example_publishes_on_host_loopback`, `test_serve_container_listener_exempts_docker_wildcard`, `test_serve_container_listener_cannot_exempt_specific_host`, `test_serve_container_listener_refused_natively_without_auth`, `test_serve_container_listener_is_hidden` | Run D1: `docker port` = `127.0.0.1:18711` only; loopback 200; LAN address refused. A repo-wide search of docs, examples, adapters, Dockerfile and compose files found no publication other than `127.0.0.1:...` (local) or the documented `<host-ip>` remote step. The repo has no compose file. | Verified |
| 162-3a | Remote setup: startup fails closed when auth is missing | `test_cli.py::test_serve_remote_refuses_without_policy`, `test_serve_remote_env_alias_refuses_without_policy`, `test_serve_remote_refuses_policy_without_usable_auth[no-auth,all-revoked]`, `test_serve_remote_refuses_auth_policy_without_credentials`, `test_serve_native_non_loopback_requires_auth_policy[...]`, `test_serve_container_listener_still_honors_remote`, `test_serve_mount_remote_refusal_has_no_mount_side_effects`, `test_serve_remote_refusal_does_not_create_mount`; `rev163::test_remote_startup_does_not_count_stored_revoked_caller` | Runs N2 and D2: every missing or no-auth case exits 1 before binding, with no listener | Verified |
| 162-3b | Remote setup: authenticated request allowed, unauthenticated denied | `test_cli.py::test_serve_remote_starts_with_auth_policy`, `test_remote_requests_and_reload_keep_auth`, `test_serve_native_non_loopback_starts_with_auth_policy`, `test_serve_mount_autodiscovers_remote_policy` (these use the in-process TestClient, not a network socket) | Runs N3 and D3 over the LAN address: token gets 200; no token gets 401 `missing_credential`; wrong token gets 401 `invalid_credential` | Verified |
| 162-3c | Remote reload cannot drop auth (plan item) | test_cli.py::test_remote_requests_and_reload_keep_auth (409 remote_auth_required, previous policy kept), test_remote_reload_with_unreadable_or_malformed_policy_keeps_current | Live check L1 (2026-12-12): a real loopback daemon rejected a no-auth reload with 409 remote_auth_required, retained the existing token, rejected missing/wrong tokens with 401, then accepted a valid policy reload | Verified by tests and live process |
| 162-4 | Exact setup documented; docs do not imply the container's internal bind protects host publication | Docs: `quickstart.md` section 7, `production-hardening.md` sections "Local (default)", "Intentional remote exposure" and "Docker host publication", plus `cli.md` `--remote`/`--host`. The test only checks the quickstart command string. | Runs N3 and D3 followed the documented steps, with the deviations listed below. The docs state that `-p` is the boundary and that HotMem cannot detect host publication. | Verified by review and runs |

### #163: durable caller and share revocation

| # | Acceptance bullet | Tests | Status |
|---|---|---|---|
| 163-1 | Caller revocation denied immediately | `rev163::test_revoke_persists_ids_only_across_reload`, `test_revocation_survives_real_daemon_restart` | Verified |
| 163-2 | Caller revocation denied after `/v1/policy/reload` | `rev163::test_revoke_persists_ids_only_across_reload`, `test_revocation_survives_real_daemon_restart` | Verified |
| 163-3 | Caller revocation denied after closing/reopening the daemon on the same mount | rev163::test_revocation_survives_real_daemon_restart (separate process, new PID), test_new_runtime_on_same_mount_applies_store (in-process re-init), and Docker run D4 below | Verified (macOS, native process and Docker same-mount restart) |
| 163-4 | Share approval revocation: immediate, reload, restart | `rev163::test_share_revocation_reload_restore_restart_and_unrevoke` (immediate, reload, in-process re-init), `test_share_and_caller_revocation_survive_real_restart_and_cli_unrevoke` (real process restart) | Verified |
| 163-5 | Repeated revocation | `rev163::test_revoke_persists_ids_only_across_reload` (second revoke reports `revoked: 0`, one stored entry), `test_share_revocation_reload_restore_restart_and_unrevoke` (two repeats, no duplicate entries) | Verified |
| 163-6 | Explicit authorized unrevoke is the only clearing path; unauthorized is rejected | `rev163::test_share_revocation_reload_restore_restart_and_unrevoke` (no token 401; non-management 403; empty body 400; store unchanged; authorized 200 persists across reload and re-init; repeat unrevoke reports 0), `test_share_and_caller_revocation_survive_real_restart_and_cli_unrevoke` (CLI unrevoke with a non-management token fails; management succeeds; state survives a real restart), `test_revoking_last_management_caller_is_rejected_and_changes_nothing`, `test_unrevoke_keeps_literal_source_revocation`, `test_unrevoking_cascaded_caller_restores_its_share_approvals`, `test_unrevoked_approval_blocked_by_caller_tombstone_reports_caller`, `test_async_client_unrevoke_wrapper` | Verified |
| 163-7 | Explicit reissue (token rotated under the same `caller_id`) | `rev163::test_reissued_token_stays_revoked_until_authorized_unrevoke` (added in this sweep, `ea13529`): rotated token is denied until a management unrevoke; non-management unrevoke 403; old token 401 afterwards | Verified |
| 163-8 | Policy-file restoration does not restore access | `rev163::test_share_revocation_reload_restore_restart_and_unrevoke` (edited file, then the pre-revocation bytes, each reloaded), `test_share_and_caller_revocation_survive_real_restart_and_cli_unrevoke` (pre-revocation file restored, then real restart and reload; caller and share both stay denied), `test_cli_startup_passes_unmutated_source_policy_to_runtime` | Verified |
| 163-9 | Failed persistence is reported; no durable claim; in-memory denial holds; previous store intact | `rev163::test_persist_failure_keeps_memory_denial_and_reports_not_durable[write,fsync,replace]`, `test_combined_revoke_is_all_or_nothing_and_pinned_through_unrelated_write[write,fsync,replace]`, `test_unrevoke_failure_before_replace_keeps_denial_and_store[write,fsync,replace]`, `test_sync_failure_after_replace_is_reported_uncertain_not_restored`, `test_retry_after_post_replace_dir_fsync_failure_reestablishes_durability`, `test_posix_retry_fsyncs_store_opened_for_write`, `test_failed_store_write_after_marker_keeps_effective_state`; CLI: `test_cli_nondurable_in_memory_mutation_exits_nonzero`, `test_cli_reports_durability_audit_and_notes` | Verified (POSIX; failures are injected by monkeypatching) |
| 163-10 | Interrupted persistence (crash before replace) | `rev163::test_crash_before_replace_leaves_old_store_and_ignored_temp` (a subprocess exits before replace; the old store is intact and the temp file ignored) | Verified (POSIX, simulated crash; no power-loss test) |
| 163-11 | Corrupt or unsupported store fails closed | `rev163::test_corrupt_or_unreadable_store_fails_startup_before_bootstrap[invalid-json,bad-structure,unreadable]`, `test_corrupt_store_rejects_reload_and_keeps_current_policy`, `test_malformed_store_fails_startup_and_reload_closed[6 cases]`, `test_directory_store_migrates_per_database_and_old_binaries_fail_closed[v1,v2]`, `test_v1_store_is_read_and_rewritten_as_v2` | Verified |
| 163-12 | Concurrency with reload | `rev163::test_revoke_during_reload_cannot_be_undone_by_stale_swap`, `test_unrevoke_during_reload_waits_and_is_not_undone` | Verified |
| 163-13 | Unrelated callers and approvals keep their configured behavior | `caller-b` stays at 200 in `rev163::test_revoke_persists_ids_only_across_reload`, `test_new_runtime_on_same_mount_applies_store`, `test_revocation_survives_real_daemon_restart` and `test_reissued_token_stays_revoked_until_authorized_unrevoke`. `share-y` and caller-b stay open (`_access` maps) in the share and fault-injection tests. `test_two_databases_in_one_directory_do_not_share_tombstones`, `test_in_memory_database_has_no_cwd_store_and_no_shared_state` | Verified |
| 163-14 | Non-secret audit event; no credential values in logs | `rev163::test_policy_audit_events_are_allow_listed_and_management_only`, `test_unrevoke_audit_failure_keeps_durable_result_and_warns`, `_assert_no_secrets` / `_assert_no_any_secrets` on the store, daemon logs, CLI output and event payloads (real restart tests); `test_vector_index.py::test_fingerprint_ignores_policy_audit_events_only` | Verified |
| 163-15 | Native Windows durability | `rev163::test_windows_publish_uses_write_through_move` and `test_windows_move_failure_raises_win32_error_without_fallback` run on macOS against a fake `MoveFileExW`. They check call shape only. | **Not verified.** Nothing on this branch has run on Windows. Crash durability of the write-through replace is untested and not claimed equal to POSIX (now stated in `daemon-and-management-ui.md`, `8ac5d94`). |

### #153: per-device enrollment and revocation

Not covered by this work and not claimed. `git diff 80584aa HEAD` and the
branch commit messages contain no lines matching `device`, `enrol` or `153`,
and `src/` and `docs/` contain no enrollment code. #163 covers local policy
durability only. #153 keeps its own per-device enrollment and credential
revocation acceptance.

## Observed runs (2026-12-11)

### Full suite (one run, code `0ebedd1`)

`uv run pytest -q -p no:cacheprovider` (22:14:49Z to 22:15:26Z):
**1364 passed, 17 skipped, 0 failed, 1 warning** (an existing gzip
`FutureWarning` in `test_e2e_clone.py`). A focused `-rs` run of
`test_revocation_durability_163.py`, `test_cli.py`, `test_vector_index.py` and
`test_policy_security.py` (154 passed, 7 skipped) showed that the skips in
those files come from the optional `mcp` and `chromadb` extras. No #162/#163
test was skipped. The full suite was not re-run after `ea13529`. That commit
adds one test, which passed in a focused run along with the rest of
`test_revocation_durability_163.py` (51 passed).
`ruff check` and `ruff format --check` on `src/ tests/ examples/ scripts/`
passed.

### Deviations applied to every manual run

- Image: built from this checkout as `hotmem-pkge-63944:e` (sha256 `1ed8792a497c`)
  in place of `knowguard/hotmem`. The published image does not contain this
  branch.
- Host port: 18711 to 18714 in place of 8711, because an existing local
  process already listened on `127.0.0.1:8711`. The container port stayed
  8711. Container names were made unique, and `-d --name` was added to the
  quickstart command so the container could be probed and removed.
- Native runs used the repo venv's `hotmem` and `python`, and added
  `--embedder hash` to avoid provisioning the model on the host. The embedder
  does not affect the bind or auth path.
- Writes sent `X-HotMem-Session-Id`. Policy-enforced writes require it under
  the existing #111 rule: without it an authenticated write returns 400
  `session_required`, not an auth error.
- Tokens were generated as documented. They were never printed and the
  scratch directories were deleted afterwards.

### D1: local Docker quickstart (`quickstart.md` section 7)

`docker run -d --name hm-pkge-63944-local -p 127.0.0.1:18711:8711 -v ./data:/data hotmem-pkge-63944:e`

- `docker port`: `8711/tcp -> 127.0.0.1:18711`; host listener `127.0.0.1:18711`.
- `GET http://127.0.0.1:18711/v1/health`: 200. An unauthenticated add returned
  200, which is expected in local mode with no policy.
- `GET http://192.168.0.225:18711/v1/health`: connection refused (curl exit 7).

### N1: native CLI default

`hotmem serve --port 18712 --mount ./data/hotmem --embedder hash`: the
listener was `127.0.0.1:18712`; loopback returned 200; `192.168.0.225`
refused the connection.

### N2: native remote fails closed (exit 1, no listener)

| Command | Message |
|---|---|
| `hotmem serve --mount ./data/hotmem --host 0.0.0.0 --remote` (no policy) | `--remote requires an auth-enforcing policy: no policy file loaded ...`; the mount directory was not created |
| `hotmem serve --mount ./data/hotmem --host 0.0.0.0` (no `--remote`, no policy) | `non-loopback --host '0.0.0.0' requires an auth-enforcing policy: no policy file loaded ...` |
| `--remote` with a policy that has `require_auth: false` | `--remote requires an auth-enforcing policy: policy does not set require_auth: true` |
| `HOTMEM_REMOTE=1 hotmem serve --mount ./data/hotmem` (no policy) | `--remote requires an auth-enforcing policy: no policy file loaded ...` |

### N3: native intentional remote (`production-hardening.md`, steps 1 to 3)

`umask 077`, `make_policy.py` copied verbatim, `chmod 600`, then
`hotmem serve --mount ./data/hotmem --host 0.0.0.0 --remote --port 18713 --embedder hash`.

- `policy.json` mode `-rw-------`; it does not contain the token.
- Listener `*:18713`. Over `http://192.168.0.225:18713`: the documented
  `curl -H "Authorization: Bearer $HOTMEM_TOKEN" .../v1/health` returned 200;
  authenticated search returned 200; authenticated add (`X-HotMem-Token`,
  with a session header) returned 200.
- No token: search and add returned 401 `missing_credential`. Wrong token:
  search returned 401 `invalid_credential`.
- The token did not appear in the daemon log.

### D2: Docker remote fails closed

`docker run --user "$(id -u):$(id -g)" -p 192.168.0.225:18714:8711 -e HOTMEM_REMOTE=1 -v ...:/data hotmem-pkge-63944:e`

- No policy: exit code 1, `--remote requires an auth-enforcing policy: no policy file loaded ...`;
  nothing was written to `/data`.
- Policy with `require_auth: false`: exit code 1, `... policy does not set require_auth: true`.

### D3: Docker intentional remote (`production-hardening.md`, Docker steps)

Ran the documented commands verbatim (token from
`docker run --rm --entrypoint python ...`, policy written by
`--entrypoint sh ... -c 'umask 077 && exec python - /data/policy.json' < make_policy.py`,
then `docker run -d --user "$(id -u):$(id -g)" -p 192.168.0.225:18714:8711 -e HOTMEM_REMOTE=1 ...`),
with the image, name and port changed as listed above.

- `docker port`: `8711/tcp -> 192.168.0.225:18714`. Host loopback
  `127.0.0.1:18714` refused the connection (not published).
- Health with token: 200. Authenticated search: 200. Authenticated add: 200.
  No token: 401 `missing_credential` (search and add). Wrong token: 401
  `invalid_credential`.
- `policy.json` was `-rw-------`, owned by the host user, and did not contain
  the token. The database files were created `-rw-r--r--` by the container,
  but `data/hotmem` is `drwx------` under the documented `umask 077`. Only
  the owning account (and root) can reach them, which matches the docs.
- The token did not appear in the container log.

### L1: live remote reload guard (2026-12-12)

A real daemon ran with remote mode enabled and bound to 127.0.0.1:18731.
Replacing policy.json with require_auth: false and posting to
/v1/policy/reload as the management caller returned 409 remote_auth_required.
The original reader token still returned 200; no token and a wrong token
returned 401 missing_credential and invalid_credential. Restoring an
auth-enabled policy then reloading returned 200. This was a separate daemon
process. Its log contained neither synthetic token, and the temporary policy
and mount were removed.

### D4: Docker stop/start with the same mount (2026-12-12)

Built the image from this branch as hotmem-verify-162-163:20261212 (image ID
sha256:1ed8792a497c3f944dde63ab6928ee58982b29b84045445022e8dbd1b5caa09f).
Published only on 127.0.0.1:18732 and mounted a fresh temporary directory. A
reader initially returned 200; management revoke returned 200 with durable
true; the reader then returned 403 revoked_credential. After docker stop and
docker start on the same container and mount, the reader still returned 403
while the management caller returned 200. The per-database revocation file
contained the caller ID but neither token; Docker logs contained neither
token. The container, image and scratch mount were removed. Shared Docker
build cache was left intact.

### Strict documentation build (2026-12-12)

Generated OpenAPI into a disposable clone using this branch's hotmem openapi
command, then ran mkdocs build --strict --clean with MkDocs 1.6.1 and the
output directed to /private/tmp. Exit code 0. MkDocs emitted informational
messages for the acceptance evidence and Windows field-check pages not being
in the navigation. The repository's exact locked uv sync --extra docs CI
environment was not recreated.

### Cleanup

All containers named `hm-pkge-63944-*` were removed, along with the image
`hotmem-pkge-63944:e` and the scratch directory
`/private/tmp/hm-pkgE-63944`. No other container, image or listener was
touched.

## Not verified

- Native Windows: no tests or runs on Windows for this branch, including
  revocation crash durability (163-15). The Windows CI job has not run on
  this branch.
- Linux Docker, rootless Docker, user-namespace remapping and SELinux hosts.
  Only Docker Desktop on macOS was exercised, as the docs already state.
- `--network host`, IPv6 binds and a TLS reverse proxy were not exercised.
- The exact locked documentation CI dependency environment was not run; the local strict build above passed.
- Power-loss durability. Crash behavior is covered only by the simulated
  pre-replace crash and injected fsync/replace failures.
