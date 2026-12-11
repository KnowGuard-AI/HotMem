# HotMem Examples

Copy-paste-runnable examples showing HotMem with each framework and runtime.

## Index

| Example | What it shows | Language | Run |
| --- | --- | --- | --- |
| [langchain_agent](langchain_agent) | HotMem retriever + LLM agent loop | Python | `python agent.py` |
| [crewai_crew](crewai_crew) | Shared HotMem memory across a CrewAI crew | Python | `python crew.py` |
| [autogen_group_chat](autogen_group_chat) | Group chat with HotMem memory plugin | Python | `python chat.py` |
| [pydanticai_agent](pydanticai_agent) | Typed Pydantic AI agent with HotMem deps | Python | `python agent.py` |
| [fastapi_backend](fastapi_backend) | Standalone FastAPI app using HotMem as a library | Python | `uvicorn app:app` |
| [mcp_claude_desktop](mcp_claude_desktop) | `hotmem mcp` wired into Claude Desktop | Config | paste config + restart |
| [typescript](typescript) | TS client add/search against `hotmem serve --db` | TypeScript | `npx tsx agent.ts` |
| [company-brain-restore](company-brain-restore) | Reproducible wiki → JSONL → instance → package → clean-instance clone (#69) | Shell | `./restore.sh` |

## Prerequisites

The common setup for most examples (sidecar-based ones):

```sh
pip install -e ".[dev,mcp]"          # HotMem itself + dev/test deps
hotmem model fetch                   # once: the default embedder's pinned model
hotmem serve --db ./hotmem.sqlite     # http://127.0.0.1:8711
```

Per-example READMEs link here and only list their example-specific framework
deps (adapter package + framework). The FastAPI and MCP examples use different
extras (`[dev]` / `[mcp]`) — noted in their own READMEs.

## Notes

- Examples are illustrative and not exercised by the test suite (they pull
  heavy, optional framework deps and may need API keys). They are linted by
  `ruff check examples/` in CI to catch syntax/import-order errors.
- The [fastapi_backend](fastapi_backend) example uses HotMem **as a library**
  (in-process `MemoryDB`) — no sidecar required.
