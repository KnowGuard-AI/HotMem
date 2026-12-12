# hotmem-autogen

AutoGen memory adapter for the [HotMem](https://github.com/KnowGuard-AI/HotMem) memory sidecar.

## Install

```sh
pip install hotmem-autogen
# with AutoGen itself:
pip install "hotmem-autogen[autogen]"
```

## Quickstart

```sh
hotmem serve
```

```python
from hotmem_autogen import HotMemMemoryPlugin

memory = HotMemMemoryPlugin(identifier="my-agent", top_k=5)
memory.save("Server staging runs on port 2222", importance=0.8)

# Recall arrives as one delimited block of untrusted data (#164).
# Put it in a user message, not a system message.
context = memory.add_context("staging server port")
# '<hotmem_recall trust="untrusted">\n...\n{"memory_id": ..., "content": "Server staging runs on port 2222"}\n</hotmem_recall>'
```

## API

| Method | Description |
| --- | --- |
| `add_context(query)` / `update_context(query)` | Return recalled memories as one untrusted data block |
| `save(content, identifier, importance, metadata)` | Persist a fact |
| `search(query, top_k)` | Hybrid-ranked search |

## License

MIT
