# hotmem-hermes

[Hermes Agent](https://github.com/NousResearch/hermes-agent) memory provider plugin for the [HotMem](https://github.com/KnowGuard-AI/HotMem) local-first memory sidecar.

HotMem is an additive `memory.provider: hotmem` backend. The tested boundary
is the Hermes memory manager calling the installed plugin, not a model turn.

## Reproduce DEMO-17 (#70)

From this checkout on macOS with Python 3.11, Git and uv, use a fresh shell:

```sh
demo=$(mktemp -d)
git clone -q --depth 1 --branch v1.0.7 https://github.com/NousResearch/hermes-agent.git "$demo/hermes"
git -C "$demo/hermes" rev-parse HEAD  # 364f6582025d4c9c85690e1030924699f175b02d
uv venv --python 3.11 "$demo/env"
uv pip install --python "$demo/env/bin/python" -e '.[dev,mcp,okf]' -e adapters/hermes ruamel.yaml python-dotenv rich requests
HERMES_SOURCE="$demo/hermes" "$demo/env/bin/python" -m pytest -qs adapters/hermes -k manager --basetemp="$demo/run"
```

Running the test approves just its synthetic fixture. It creates isolated
profiles and hash-embedding loopback HTTP servers. Hermes `load_memory_provider`
selects `hotmem` (the `memory: {provider: hotmem}` setting), and its real
`MemoryManager` dispatches store, asynchronous turn sync, the built-in write
notification, heuristic pre-compression extraction and session-end export.
The test supplies ephemeral scoped credentials and namespace through manager
initialization, not persisted config or a HotMem cloud key. It drives the
events directly, not an interactive chat or actual built-in file edits.

Inspect `run/test_hermes_manager_incident0/incident` under `$demo` before
removing the disposable directory with `rm -rf -- "${demo:?}"`. The test
overrides `hotmem.json` swap_path to request Snapshot v2, not the default
legacy JSONL. It verifies the manifest/checksums, restores five permitted
records into a separate daemon, skips all five duplicates and compares the
same decision ID and `hermes:store` on both sides. No profile, private
canary, hidden prompt or action history is replayed. Shared corruption,
omission/redaction and permission cases: `tests/test_platform_contract_113.py`.
Protect both profile and snapshot as local plaintext. A rejected token (403)
or hidden ID (404) is not a reason to bypass policy. On missing provider,
check the entry point is installed in the same interpreter; on connection
failure check HOTMEM_URL. Reject damaged snapshots and re-export from source.
Background writes are best effort; the smoke test waits for completion and
checks actual results. Recheck dispatch and schemas on Hermes upgrades.

## Install

```sh
pip install ./adapters/hermes
```

## Quickstart

Start the HotMem sidecar and configure Hermes to use it:

```sh
export HOTMEM_URL=http://127.0.0.1:8711
hotmem serve  # in a separate terminal; use a dedicated local test store

hermes memory setup        # select "hotmem"
# or manually:
hermes config set memory.provider hotmem
```

HotMem is local-first — no API key required. Configure the sidecar URL in `$HERMES_HOME/hotmem.json` or via the `HOTMEM_URL` env var.

## How it works

HotMem implements the Hermes [Memory Provider Plugin](https://hermes-agent.nousresearch.com/docs/developer-guide/memory-provider-plugin) interface:

| Hermes hook | HotMem action |
| --- | --- |
| `prefetch(query)` | Vector + FTS5 recall injected before each LLM turn |
| `sync_turn(user, assistant)` | Persist turns asynchronously (non-blocking) |
| `on_memory_write(action, target, content)` | Mirror `MEMORY.md`/`USER.md` writes to HotMem (biased importance: user 0.9, memory 0.8) |
| `on_pre_compress(messages)` | Extract durable facts before context compression |
| `on_session_end(messages)` | Flush + snapshot to a profile-scoped swap file |
| `hotmem_search` / `hotmem_store` tools | In-process tool routing to the sidecar |

The built-in `MEMORY.md`/`USER.md` continues to work alongside HotMem — the provider is additive.

## Bundled skill

`hotmem-memory` (agentskills.io standard) teaches the agent when to persist learnings proactively. Install from the repo:

```sh
hermes skills install <this-repo>/adapters/hermes/skill/hotmem-memory
```

## License

MIT
