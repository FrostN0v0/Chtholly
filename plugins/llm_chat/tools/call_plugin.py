"""Execute a declared live command with its original native permission chain."""

from __future__ import annotations

from collections.abc import Callable

from arclet.entari import Session
from arclet.letoderea import Subscriber
from arclet.entari.plugin.model import PluginDispatcher

from utils.capability_catalog import command_capabilities, execute_command, resolve_command

from ..agent_context import current_agent_access, current_agent_access_is_live
from ..core.types import JSONType
from ._registration import register_tool


def command_actor_is_authorized() -> bool:
    access = current_agent_access()
    return bool(
        access is not None and current_agent_access_is_live()
        and access.trigger_kind in {"message", "question_answer"}
        and access.reminder_task_ref is None
    )


def register_call_plugin(
    dispatcher: PluginDispatcher[JSONType], *, log_info: Callable[[str], object],
) -> Subscriber[JSONType]:
    async def call_plugin(session: Session, command_line: str) -> str:
        """Invoke a live Entari command for the current member's task.

        Use list_capabilities to find command names and usage. The native parser and
        the current Session's permissions govern execution.

        Args:
            command_line (str): Command and arguments, optionally with a configured prefix.
        """
        if not command_actor_is_authorized():
            raise PermissionError("Command execution requires a live member generation")
        binding, line = resolve_command(command_line, command_capabilities())
        log_info(f"call_plugin executing command: {binding.name}")
        result = await execute_command(binding, line, session)
        return str(result) if result is not None else "指令已执行"

    return register_tool(dispatcher, call_plugin)
