"""HotMem Pydantic AI adapter.

Exposes HotMem as a Pydantic AI dependency and tool provider. Recall arrives
through the ``recall_memories`` tool as untrusted data (#164).
"""

from hotmem_pydanticai.provider import (
    RECALL_GUIDANCE,
    HotMemDeps,
    recall_memories,
    recall_system_prompt,
)

__all__ = ["RECALL_GUIDANCE", "HotMemDeps", "recall_memories", "recall_system_prompt"]
__version__ = "0.1.0"
