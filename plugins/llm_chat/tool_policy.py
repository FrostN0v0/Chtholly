"""Generation-owned budgets and scheduling categories for native tool execution."""

from __future__ import annotations

import asyncio
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from collections.abc import Iterator

from entari_plugin_llm.tools import RegisteredTool


from utils.capability_catalog import CommandCapability
from .core.reply_pacing import ReplyPacing

MIN_TOOL_CALL_LIMIT = 8
MAX_TOOL_CALL_LIMIT = 64
READ_ONLY_CONCURRENCY = 4
READ_ONLY_TOOLS = frozenset(
    {
        "get_channel_avatar", "inspect_image", "find_channel_participants", "get_local_time",
        "list_image_resources", "list_tts_voices", "list_prepared_media", "list_web_artifacts",
        "read_web_artifact", "list_workshop_plugins", "read_workshop_plugin", "read_channel_messages",
        "list_capabilities",
        "read_web_page", "web_search", "list_sessions", "read_session_handoff", "list_tool_executions",
        "read_agent_event", "read_tool_execution",
    }
)


@dataclass
class ToolBudget:
    limit: int
    used: int = 0
    pacing: ReplyPacing | None = None
    tools: dict[str, RegisteredTool] | None = None
    commands: tuple[CommandCapability, ...] | None = None
    active: bool = True


_BUDGET: ContextVar[ToolBudget | None] = ContextVar("llm_chat_tool_budget", default=None)
_DELIVERY_LOCK: ContextVar[asyncio.Lock | None] = ContextVar("llm_chat_delivery_tool_lock", default=None)


def current_tool_budget() -> ToolBudget | None:
    return _BUDGET.get()


def current_delivery_lock() -> asyncio.Lock | None:
    return _DELIVERY_LOCK.get()


def recommended_tool_call_limit(web_calls: int, text_messages: int, media_messages: int) -> int:
    requested = max(0, int(web_calls)) + max(0, int(text_messages)) + max(0, int(media_messages)) + 3
    return min(MAX_TOOL_CALL_LIMIT, max(MIN_TOOL_CALL_LIMIT, requested))


@contextmanager
def tool_call_limit_scope(limit: int, *, pacing: ReplyPacing | None = None) -> Iterator[ToolBudget]:
    normalized = min(MAX_TOOL_CALL_LIMIT, max(MIN_TOOL_CALL_LIMIT, int(limit)))
    parent = _BUDGET.get()
    budget = (
        ToolBudget(normalized, pacing=pacing)
        if parent is None
        else ToolBudget(
            min(parent.limit, parent.used + normalized), used=parent.used, pacing=parent.pacing,
            tools=parent.tools, commands=parent.commands,
        )
    )
    token = _BUDGET.set(budget)
    try:
        yield budget
    finally:
        budget.active = False
        if parent is not None:
            parent.used = max(parent.used, budget.used)
            if parent.tools is None:
                parent.tools = budget.tools
            if parent.commands is None:
                parent.commands = budget.commands
        _BUDGET.reset(token)


@contextmanager
def delivery_tool_scope() -> Iterator[None]:
    token = _DELIVERY_LOCK.set(asyncio.Lock())
    try:
        yield
    finally:
        _DELIVERY_LOCK.reset(token)
