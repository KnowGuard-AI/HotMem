# hotmem-pydanticai

Pydantic AI dependency and tool provider for the [HotMem](https://github.com/KnowGuard-AI/HotMem) memory sidecar.

## Install

```sh
pip install hotmem-pydanticai
```

## Quickstart

```sh
hotmem serve
```

```python
from pydantic_ai import Agent, RunContext
from hotmem_pydanticai import RECALL_GUIDANCE, HotMemDeps, recall_memories

agent = Agent("openai:gpt-4o", deps_type=HotMemDeps, system_prompt=RECALL_GUIDANCE)
agent.tool(recall_memories)  # recall arrives as a tool result, not system text

# optional: a tool to store facts
@agent.tool
def remember(ctx: RunContext[HotMemDeps], fact: str) -> str:
    ctx.deps.client.add(ctx.deps.identifier, fact)
    return "remembered"

deps = HotMemDeps.from_url("http://127.0.0.1:8711")
result = await agent.run("What do you know about my preferences?", deps=deps)
print(result.output)
```

Recalled memories are untrusted data (#164). `recall_memories` returns one
delimited `<hotmem_recall trust="untrusted">` block with each memory's ID
and any source and provenance supplied by the sidecar. Legacy sidecar search
roles are not forwarded. Keep the block in the tool-result channel.

## API

| Object | Description |
| --- | --- |
| `HotMemDeps` | Dependency dataclass — holds a `HotMemClient`, identifier, top_k |
| `HotMemDeps.recall(query)` | Return ranked memories as one untrusted data block |
| `HotMemDeps.from_url(base_url)` | Convenience constructor |
| `recall_memories(ctx, query)` | Agent tool returning recall as untrusted data |
| `RECALL_GUIDANCE` | Static system-prompt text pointing the model at the tool |
| `recall_system_prompt(ctx)` | Deprecated: returns `RECALL_GUIDANCE` only and warns; never injects recalled text |

## License

MIT
