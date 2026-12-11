# Production Hardening Runbook

This page covers SQLite concurrency and recovery, full-store backup and restore,
schema upgrades, and the boundaries provided by daemon authentication and MCP
read-only mode.

## SQLite concurrency and recovery

HotMem stores canonical records in SQLite with WAL enabled. SQLite serializes
writers; each committed batch is atomic. `MemoryDB` repairs the external-content
FTS index once per store and records that repair transactionally, rather than
taking a write lock and rebuilding the index on every process open.

The focused reliability checks are:

- Two independent SQLite connections start writes together and both commit
  their full 100-row batches.
- A writer process exits with an open, uncommitted transaction. Reopening the
  database retains the prior committed row, discards the interrupted row, and
  accepts another write.

These checks cover SQLite transaction recovery and two concurrent local
connections. They do not claim multi-host write coordination; the daemon's
store ownership lock remains the single-owner boundary.

## Full database backup and restore

Use SQLite's online backup API for a full-store backup. It includes the
canonical records, event and replay state, store metadata, and indexes while
the daemon is running. A HotMem snapshot is a portable memory export; it is
not a substitute when the goal is to preserve all internal SQLite state.

Create and verify a backup:

```python
import sqlite3

source = sqlite3.connect("./hotmem.sqlite")
backup = sqlite3.connect("./hotmem-backup.sqlite")
try:
    source.backup(backup)
    result = backup.execute("PRAGMA integrity_check").fetchone()[0]
    if result != "ok":
        raise RuntimeError(f"backup integrity check failed: {result}")
    print("schema user_version:", backup.execute("PRAGMA user_version").fetchone()[0])
finally:
    backup.close()
    source.close()
```

Keep the backup on protected storage. SQLite backups and portable snapshots
are not encrypted by HotMem.

To restore, stop HotMem first, preserve the current database, then copy the
verified backup into the configured database path. Reopen the database and
check both `PRAGMA integrity_check` and a representative local search before
reconnecting clients. Do not replace an active database file by copying over
it; a running process may have an open WAL transaction.

For a portable record export instead, use `hotmem snapshot --db PATH --file
./snapshot-v2`, verify it with `hotmem verify ./snapshot-v2`, and restore it
with `hotmem hydrate --file ./snapshot-v2 --db ./restored.sqlite`.

## Schema upgrades

Writable `MemoryDB` startup applies additive SQLite migrations automatically.
The current store schema reports `PRAGMA user_version = 7`. Before upgrading:

1. Make a full SQLite backup with the procedure above.
2. Record the current HotMem version and the database's `user_version`.
3. Test the new HotMem version against a copy of the backup.
4. Check `PRAGMA integrity_check`, confirm the schema version, and run a
   representative local search against the copied store.
5. Stop the old process, start the new version against the production store,
   and verify its status and search behavior.

Migrations run when a writable store opens; there is no downgrade command.
If an upgrade fails validation, stop the process and restore the pre-upgrade
backup rather than opening the migrated store with an older release.

## Daemon credential boundary

### Local (default)

`hotmem serve` binds to `127.0.0.1` and needs no policy. The Docker quickstart
publishes the port on host loopback only (`-p 127.0.0.1:8711:8711`). Without a
policy the API is unauthenticated: anyone who can connect can read and write
memories, so keep local mode on loopback.

### Intentional remote exposure

Native `hotmem serve` treats every non-loopback bind as remote exposure:
`--remote` (or `HOTMEM_REMOTE=1`), or any `--host` other than `127.0.0.0/8`,
`::1` or `localhost` (for example `0.0.0.0`, a LAN address or a hostname).
With remote exposure, `hotmem serve` exits non-zero before binding, and before
initializing the mount or creating any store files (it may read an existing
mount's `policy.json` to discover the policy), unless a policy is loaded, it sets
`require_auth: true`, and it has at least one credential that is not revoked. A
policy file alone is not enough. `/v1/policy/reload` then rejects a policy that
fails the same check (`409 remote_auth_required`) and keeps the current policy.

The Docker image is the one exception, described in
[Docker host publication](#docker-host-publication).

1. Create a high-entropy token (at least 32 random bytes) and keep it in your
   secret manager. Save this policy script as `make_policy.py`. The policy
   stores only the token's SHA-256 digest:

   ```python
   import os
   import sys

   from hotmem.policy import CallerCredential, PolicyConfig

   PolicyConfig(
       require_auth=True,
       credentials=[
           CallerCredential.from_token(
               token=os.environ["HOTMEM_TOKEN"],
               caller_id="remote-agent",
               operations=("read", "write"),
           )
       ],
   ).save(sys.argv[1])
   ```

   Grant each client only the namespaces and operations it needs.

2. Write the policy and start the daemon. `policy.json` in the mount is loaded
   automatically; pass `--policy PATH` to use another file.

   Native install (`hotmem` on the host):

   ```bash
   umask 077  # policy.json is private from creation
   mkdir -p data/hotmem
   export HOTMEM_TOKEN="$(python -c 'import secrets; print(secrets.token_urlsafe(32))')"
   python make_policy.py data/hotmem/policy.json
   chmod 600 data/hotmem/policy.json
   hotmem serve --mount ./data/hotmem --host 0.0.0.0 --remote
   ```

   Docker only (no host Python or `hotmem` needed). The image normally runs
   as uid 1001, which cannot read a `0600` policy owned by your account or
   write a bind-mounted directory it does not own. Run both containers as your
   own uid so the policy and database stay owned by, and readable only by, the
   same account. The host `umask` does not reach the container, so the policy
   step sets its own. Replace `<host-ip>` with the single host address to
   publish on:

   ```bash
   umask 077
   mkdir -p data/hotmem
   export HOTMEM_TOKEN="$(docker run --rm --entrypoint python knowguard/hotmem \
     -c 'import secrets; print(secrets.token_urlsafe(32))')"
   docker run --rm -i --user "$(id -u):$(id -g)" -e HOTMEM_TOKEN \
     -v "$PWD/data/hotmem:/data" --entrypoint sh knowguard/hotmem \
     -c 'umask 077 && exec python - /data/policy.json' < make_policy.py
   chmod 600 data/hotmem/policy.json
   docker run -d --name hotmem --user "$(id -u):$(id -g)" \
     -p <host-ip>:8711:8711 -e HOTMEM_REMOTE=1 \
     -v "$PWD/data/hotmem:/data" knowguard/hotmem
   ```

   Running as your own uid was checked with Docker Desktop on macOS only;
   Linux was not tested. Rootless Docker, user-namespace remapping or SELinux
   hosts may need different ownership of `data/hotmem` or a mount label (for
   example `:Z`) before the container can read and write it.

3. Clients send the token as `Authorization: Bearer <token>` (or
   `X-HotMem-Token`). Requests without a token get `401 missing_credential`;
   unknown tokens get `401 invalid_credential`.

   ```bash
   curl -H "Authorization: Bearer $HOTMEM_TOKEN" http://<host-ip>:8711/v1/health
   ```

### Docker host publication

The image's ENTRYPOINT listens on `0.0.0.0` inside the container's network
namespace and passes an internal flag that exempts that listener from the
native non-loopback check, so the local quickstart (`-p 127.0.0.1:8711:8711`)
runs without a policy. The process cannot observe Docker's host-side port
mapping, so HotMem can neither detect nor enforce how the port is published:
it cannot tell `-p 127.0.0.1:8711:8711` from a bare `-p 8711:8711` or
`--network host`. The `-p` publication is the exposure boundary. Whenever you
publish beyond host loopback, set `HOTMEM_REMOTE=1` so startup and reload apply
the remote auth check; HotMem cannot remind you if you forget. That includes
`--network host`, where the `0.0.0.0` listener binds directly on every host
interface and `-p` does not apply.

The exemption belongs to the image ENTRYPOINT and applies only to its `0.0.0.0`
(or `::`) listener inside a Docker container. If you override the ENTRYPOINT
(for example `--entrypoint hotmem ... serve --host 0.0.0.0`), the exemption is
gone and any non-loopback bind needs an auth-enforcing policy, as with a native
install.

The daemon API is plain HTTP and bearer tokens travel in request headers. For
any network you do not fully trust, put the daemon behind a transport that
provides TLS and network access controls (a reverse proxy, VPN or private
network), and restrict which hosts can reach the published port.

`CallerCredential.from_token` stores a SHA-256 token digest, and token checks
use constant-time comparison. Policy serialization writes the digest, not the
input token. Older policy files that still contain a `token` field are read
for compatibility and hashed in memory; replace those files with a newly saved
policy and protect them with restrictive filesystem permissions. Remote-auth
validation errors (the startup exit and `409 remote_auth_required`) name the
failed check, never a credential value. A policy file that is unreadable or
not valid JSON also fails closed: startup exits non-zero and a reload returns
an error while the current policy stays active, but those errors carry the
underlying file or parse error rather than a named check. HotMem application
traces do not include authorization header values. The database,
policy file, snapshots, and backups remain readable by operating-system users
who can access their files.

## MCP read-only mode

`hotmem mcp --read-only` works with embedded `--db` / initialized `--mount`
mode and daemon `--url` relay mode. In embedded mode, the database must already
exist and SQLite opens it with `mode=ro` plus query-only enforcement. The MCP
server does not perform startup hydration. In relay mode, the MCP process hides
and rejects the `add_memory`, `snapshot`, `hydrate`, `handoff_prepare`, and
`handoff_hydrate` tools before dispatch.

The flag is an MCP boundary. In relay mode, it does not change daemon policy
for other clients. The remaining MCP tools can still read memories and inspect
or verify a caller-supplied handoff package path; use OS access controls to
limit which files the MCP process can read.

```bash
hotmem mcp --read-only --db ./hotmem.sqlite
hotmem mcp --read-only --mount ./hotmem-mount
hotmem mcp --read-only --url http://127.0.0.1:8711
```

## Scale run

Run the local SQLite scale benchmark with:

```bash
python bench/store_scale/run.py --output bench/store-scale/results.json
```

It creates temporary synthetic stores at 100,000 and 1,000,000 rows, records
ingest time, default-path search p50/p95, peak resident memory, and database
plus sidecar size, then removes the stores. It uses the default exact-scan
search path and makes no network calls. The source work plan asks for memory
and latency targets but does not state numeric thresholds; the committed
measurements are diagnostics and do not claim a pass/fail target.

Measured on macOS 27.2.1 arm64, Python 3.11.9, SQLite 3.54.1; each row uses
20 mixed exact-match and no-match searches:

| Rows | Ingest | Search p50 | Search p95 | Peak RSS | Database + sidecars |
| ---: | ---: | ---: | ---: | ---: | ---: |
| 100,000 | 4.919 s | 1,113.293 ms | 1,124.355 ms | 184 MiB | 58 MiB |
| 1,000,000 | 52.788 s | 11,488.974 ms | 11,702.829 ms | 1,580 MiB | 580 MiB |

The exact samples, environment, and workload checks are in
[`bench/store-scale/results.json`](https://github.com/KnowGuard-AI/HotMem/blob/4179683/bench/store-scale/results.json). Peak RSS
and latency reflect this machine and this synthetic default-path workload;
they are not production capacity guarantees.
