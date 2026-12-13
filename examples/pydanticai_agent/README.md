# pydanticai_agent

A typed Pydantic AI agent with `recall_memories` and `remember` tools. Recalled
text stays in a delimited, untrusted tool result, never in the system prompt.
The demo uses Pydantic AI's local test model, so no model API key is required.

## Setup

See [../README.md](../README.md#prerequisites) for the common HotMem install +
`hotmem serve --db ./hotmem.sqlite` steps. Then install this example's framework deps:

```sh
pip install -e adapters/pydanticai
```

## Run

```sh
python examples/pydanticai_agent/agent.py
```
