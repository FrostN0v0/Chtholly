"""Generation-owned tool registrations and scheduling categories."""

from __future__ import annotations

import asyncio
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from collections.abc import Iterator

from entari_plugin_llm.tools import RegisteredTool


READ_ONLY_CONCURRENCY = 4
READ_ONLY_TOOLS = frozenset(
    {
        "get_channel_avatar", "inspect_image", "find_channel_participants", "get_local_time",
        "list_image_resources", "list_tts_voices", "list_prepared_media", "list_web_artifacts",
        "read_web_artifact", "list_workshop_plugins", "read_workshop_plugin", "read_channel_messages",
        "list_capabilities",
        "read_web_page", "web_search", "list_sessions", "read_session_handoff", "list_tool_executions",
        "read_agent_event", "read_tool_execution",
        "search_group_knowledge", "read_message_file", "read_x_post", "search_x_posts", "workspace_status",
    }
)

# Serialize tools that can send messages or commit the turn's final decision.
DELIVERY_SERIAL_TOOLS = frozenset({"send_msg", "ask", "call_plugin", "finish_turn", "qq_group_file_download"})


@dataclass
class ToolExecution:
    tools: dict[str, RegisteredTool] | None = None
    active: bool = True


_EXECUTION: ContextVar[ToolExecution | None] = ContextVar("llm_chat_tool_execution", default=None)
_DELIVERY_LOCK: ContextVar[asyncio.Lock | None] = ContextVar("llm_chat_delivery_tool_lock", default=None)


def current_tool_execution() -> ToolExecution | None:
    return _EXECUTION.get()


def current_delivery_lock() -> asyncio.Lock | None:
    return _DELIVERY_LOCK.get()


@contextmanager
def tool_execution_scope() -> Iterator[None]:
    execution = ToolExecution()
    token = _EXECUTION.set(execution)
    try:
        yield
    finally:
        execution.active = False
        _EXECUTION.reset(token)


@contextmanager
def delivery_tool_scope() -> Iterator[None]:
    token = _DELIVERY_LOCK.set(asyncio.Lock())
    try:
        yield
    finally:
        _DELIVERY_LOCK.reset(token)
