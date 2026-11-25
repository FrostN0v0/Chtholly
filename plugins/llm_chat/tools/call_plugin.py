"""Execute a declared live command with its original native permission chain."""

from __future__ import annotations

from dataclasses import dataclass
from collections.abc import Callable, Sequence

from arclet.entari import Session
from arclet.letoderea import Subscriber
from arclet.entari.plugin.model import PluginDispatcher

from utils.capability_catalog import allowed_command_capabilities, execute_command, resolve_command

from ..agent_context import current_agent_access, current_agent_access_is_live
from ..core.types import JSONType
from ..tool_policy import current_tool_budget
from ._registration import register_tool


@dataclass
class CommandToolContext:
    allowed_commands: Callable[[], Sequence[str]]
    log_info: Callable[[str], object]


def command_actor_is_authorized() -> bool:
    access = current_agent_access()
    return bool(
        access is not None and current_agent_access_is_live()
        and access.trigger_kind == "message" and access.raw_user_text.strip()
        and "companion.ambient" not in access.capability_names
        and access.reminder_task_ref is None
    )


def register_call_plugin(
    dispatcher: PluginDispatcher[JSONType], runtime: CommandToolContext,
) -> Subscriber[JSONType]:
    async def call_plugin(session: Session, command_line: str) -> str:
        """Execute one catalog-declared command explicitly requested by the actual current member.

        Native parser, Session identity and permission filters remain authoritative. A command
        whitelist does not grant permissions. Do not invent, broaden, probe or retry commands.

        Args:
            command_line (str): Exact command and arguments from the request; one configured prefix is allowed.
        """
        budget = current_tool_budget()
        if not command_actor_is_authorized() or budget is None or not budget.active or budget.commands is None:
            raise PermissionError("Command execution requires an authorized current member generation")
        binding, line = resolve_command(command_line, budget.commands)
        # A policy revocation takes effect immediately; new grants wait for a new turn.
        if not any(current.subscriber is binding.subscriber for current in allowed_command_capabilities(runtime.allowed_commands())):
            raise PermissionError("Command authorization changed before execution")
        runtime.log_info(f"call_plugin executing declared command: {binding.name}")
        result = await execute_command(binding, line, session)
        return str(result) if result is not None else "指令已执行"

    registered = register_tool(dispatcher, call_plugin)
    setattr(registered, "__llm_chat_command_allowlist__", runtime.allowed_commands)
    return registered
