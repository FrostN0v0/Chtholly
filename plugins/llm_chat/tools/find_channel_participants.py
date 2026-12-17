"""find_channel_participants LLM tool implementation."""

from __future__ import annotations

import json

from arclet.entari import Session
from arclet.letoderea import Subscriber
from arclet.entari.plugin.model import PluginDispatcher

from ..core.types import JSONType
from ..perception import PerceptionProvider
from ._registration import register_tool

MAX_PARTICIPANT_OUTPUT_BYTES = 12_000


def register_find_channel_participants(
    dispatcher: PluginDispatcher[JSONType],
    get_perception: PerceptionProvider,
) -> Subscriber[JSONType]:
    """Register the read-only participant search tool."""

    async def find_channel_participants(
        query: str = "",
        limit: int = 5,
        *,
        session: Session,
    ) -> str:
        """Find participants in the current public channel.

        Use this to resolve a display name or earlier nickname into an opaque participant_ref before mentioning that
        person with send_msg, filtering message history, or describing an avatar. A non-empty query checks observed
        identities and, when supported, refreshes matching members from the current protocol roster. An empty query
        lists recently active participants. Never reveal participant_ref values or internal fields.

        Args:
            query (str): Display name, nickname, group card, or participant_ref to match. Defaults to empty.
            limit (int): Maximum matches to request. Defaults to 5.
        Returns:
            str: Compact JSON containing bounded current-channel participant matches.
        """

        normalized_query = query.strip() if isinstance(query, str) else ""
        normalized_limit = limit if type(limit) is int else 5
        rows = await get_perception().find_participants(
            session,
            normalized_query,
            limit=max(1, normalized_limit),
        )
        entries: list[str] = []
        remaining = MAX_PARTICIPANT_OUTPUT_BYTES - len('{"participants":[]}')
        for row in rows:
            entry = json.dumps(row, ensure_ascii=False, separators=(",", ":"))
            remaining -= len(entry.encode("utf-8")) + bool(entries)
            if remaining < 0:
                break
            entries.append(entry)
        return '{"participants":[' + ",".join(entries) + "]}"

    return register_tool(dispatcher, find_channel_participants)
