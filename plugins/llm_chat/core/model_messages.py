"""Project public native messages for bounded context capture and recovery."""

from __future__ import annotations

from typing import Any, cast
from collections.abc import Sequence

from agno.models.message import Message
from agno.utils.openai import images_to_message

from .types import ChatMessage


def project_model_messages(messages: Sequence[Message]) -> list[ChatMessage]:
    """Keep real tool-call groups, provider continuation data, and actual pixels."""
    result: list[dict[str, Any]] = []
    for message in messages:
        content = message.content
        if message.images:
            parts = list(content) if isinstance(content, list) else ([{"type": "text", "text": content}] if content else [])
            parts.extend(images_to_message(message.images))
            content = parts
        item: dict[str, Any] = {"role": message.role, "content": content}
        for key in ("name", "tool_name", "tool_calls", "tool_call_id", "reasoning_content", "provider_data"):
            value = getattr(message, key)
            if value is not None:
                item[key] = value
        if message.role == "tool" and not item.get("name") and message.tool_name:
            item["name"] = message.tool_name
        result.append(item)
    return cast(list[ChatMessage], result)
