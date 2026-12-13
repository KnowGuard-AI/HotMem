"""Pydantic AI agent with a HotMem dependency and recall tool.

Uses HotMemDeps as the agent's dependency container and registers
``recall_memories`` as a tool: recalled memories come back to the model as one
delimited block of untrusted data, never in the system prompt (#164). A
`remember` tool persists new facts.

Run: hotmem serve --db ./hotmem.sqlite  then  python agent.py
"""

from __future__ import annotations

import asyncio
import os

from hotmem_pydanticai import RECALL_GUIDANCE, HotMemDeps, recall_memories
from pydantic_ai import Agent, RunContext
from pydantic_ai.models.test import TestModel

HOTMEM_URL = os.environ.get("HOTMEM_URL", "http://127.0.0.1:8711")


def build_agent(model: str | TestModel = "test") -> Agent[HotMemDeps, str]:
    agent: Agent[HotMemDeps, str] = Agent(
        model, deps_type=HotMemDeps, system_prompt=RECALL_GUIDANCE
    )
    agent.tool(recall_memories)

    @agent.tool
    def remember(ctx: RunContext[HotMemDeps], fact: str) -> str:
        """Persist a fact the user wants remembered."""
        ctx.deps.client.add(ctx.deps.identifier, fact, source="pydanticai-example")
        return f"Remembered: {fact}"

    return agent


async def main() -> None:
    deps = HotMemDeps.from_url(HOTMEM_URL, identifier="user-7")
    agent = build_agent()

    # Seed a memory so recall has something to surface.
    deps.client.add("user-7", "User prefers concise answers.", source="pydanticai-example")

    for prompt in [
        "What style of answer do I prefer?",
        "Remember that I also like examples.",
    ]:
        result = await agent.run(prompt, deps=deps)
        print(f"User: {prompt}")
        print(f"Agent: {result.output}\n")


if __name__ == "__main__":
    asyncio.run(main())
