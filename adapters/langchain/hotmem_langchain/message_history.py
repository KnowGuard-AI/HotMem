"""LangChain BaseChatMessageHistory backed by HotMem.

History is rebuilt from the rows stored under the session identifier, in
insertion order, using the role recorded when each message was added. A
recalled row never gains system authority (#164): only stored ``human`` and
``ai`` turns become Human/AI messages; anything else (a stored system turn,
an unknown role, or a row written by another source) is returned as a human
message holding one delimited, untrusted data block.
"""

from __future__ import annotations

import json
from typing import Any

from hotmem.client import HotMemClient, format_untrusted_context
from langchain_core.chat_history import BaseChatMessageHistory
from langchain_core.messages import AIMessage, HumanMessage

_PAGE = 500
_MAX_MESSAGES = 10_000


class HotMemChatMessageHistory(BaseChatMessageHistory):
    """Persist chat messages to HotMem under a shared identifier.

    The session id is used as the HotMem identifier so all messages in a
    conversation are grouped and searchable together.
    """

    def __init__(
        self,
        session_id: str,
        *,
        base_url: str = "http://127.0.0.1:8711",
        client: HotMemClient | None = None,
    ) -> None:
        self.session_id = session_id
        self._client = client or HotMemClient(base_url)

    @property
    def client(self) -> HotMemClient:
        return self._client

    def add_message(self, message: Any) -> None:
        role = getattr(message, "type", None) or "unknown"
        self._client.add(
            identifier=self.session_id,
            fact=message.content,
            source=f"langchain:{role}",
            importance=0.5,
            metadata={"role": role},
        )

    def add_user_message(self, message: str) -> None:
        self.add_message(HumanMessage(content=message))

    def add_ai_message(self, message: str) -> None:
        self.add_message(AIMessage(content=message))

    def _rows(self) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        cursor: str | None = None
        while len(rows) < _MAX_MESSAGES:
            page = self._client.list_with_disclosure(
                self.session_id, order="asc", limit=_PAGE, cursor=cursor
            )
            rows.extend(page.get("memories", []))
            cursor = page.get("next_cursor")
            if not cursor:
                break
        return rows[:_MAX_MESSAGES]

    def messages(self) -> list[Any]:
        """Return this session's messages in insertion order."""
        out: list[Any] = []
        for row in self._rows():
            try:
                meta = json.loads(row.get("metadata_json") or "{}")
            except (json.JSONDecodeError, TypeError):
                meta = {}
            role = meta.get("role") if isinstance(meta, dict) else None
            content = row.get("fact_text") or ""
            if role == "human":
                out.append(HumanMessage(content=content))
            elif role == "ai":
                out.append(AIMessage(content=content))
            else:
                record = {
                    "memory_id": row.get("id"),
                    "identifier": row.get("identifier"),
                    "source": row.get("source"),
                    "content": content,
                }
                out.append(HumanMessage(content=format_untrusted_context([record])))
        return out

    def clear(self) -> None:
        # Clearing is not implemented by this adapter: deleting rows is an
        # explicit HotMem operation (``client.delete``) with a tombstone.
        pass
