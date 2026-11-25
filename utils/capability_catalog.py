"""Read-only projections of live Entari registrations, never a second registry."""

from __future__ import annotations

import sys
import asyncio
from contextlib import aclosing
from types import AsyncGeneratorType
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from typing import Any

from arclet.entari import Session, command
from arclet.entari.event.command import CommandExecute
from arclet.entari.plugin import get_plugin_subscribers, get_plugins
from arclet.entari.plugin.model import Plugin
from arclet.letoderea import ExitState, Subscriber
from arclet.letoderea.context import generate_contexts
from arclet.letoderea.exceptions import _ExitException


@dataclass(frozen=True, slots=True)
class CommandCapability:
    name: str
    invocations: tuple[str, ...]
    usage: str
    description: str
    plugin_id: str
    subscriber: Subscriber[Any] = field(repr=False, compare=False)
    owner: Plugin | None = field(repr=False, compare=False)
    parser: Any = field(repr=False, compare=False)
    global_command: bool
    executable: bool


@dataclass(frozen=True, slots=True)
class Capability:
    kind: str
    name: str
    plugin_id: str
    description: str
    usage: str
    direct: bool
    model: bool
    permission: str


def active_plugins() -> tuple[Plugin, ...]:
    return tuple(plug for plug in get_plugins(subplugged=True) if plug.available and plug.is_available)


def plugin_root(plug: Plugin, plugins: Sequence[Plugin]) -> Plugin:
    """Aggregate utility/command subplugins under their live product owner."""
    return next((parent for parent in plugins if plug.id in parent.subplugins), plug)


def command_capabilities() -> tuple[CommandCapability, ...]:
    """Read actual subscribers and parsers, not the append-only help extras."""
    all_plugins = tuple(get_plugins(subplugged=True))
    plugins = tuple(plug for plug in all_plugins if plug.available and plug.is_available)
    subscribers = {sub.id: sub for plug in all_plugins for sub in get_plugin_subscribers(plug)}
    subscribers.update(command._commands.subscribers)
    global_subscribers = {id(slot.subscriber) for slot in command._commands.scope.subscribers}
    invocations_by_id: dict[str, list[str]] = {}
    for invocation, subscriber_ids in command._commands.trie.items():
        for subscriber_id in subscriber_ids:
            invocations_by_id.setdefault(subscriber_id, []).append(invocation)
    result = []
    # Entari 0.19.2 has no public command-subscriber enumerator. Keep this
    # version-specific registry read here; execution never redispatches by name.
    for subscriber in subscribers.values():
        owner = getattr(subscriber, "__entari_plugin__", None)
        if owner is None and id(subscriber) not in global_subscribers:
            continue
        if not subscriber.available:
            continue
        if owner is not None and not any(owner is plug for plug in plugins):
            continue
        try:
            parser = command.get_cmd(subscriber)
        except ValueError:
            continue
        name = str(parser.command)
        global_command = command._commands.subscribers.get(subscriber.id) is subscriber
        invocations = tuple(invocations_by_id.get(subscriber.id, ())) if global_command else tuple(
            f"{prefix}{name}" for prefix in parser.prefixes or [""] if isinstance(prefix, str)
        )
        executable = global_command or owner is not None and any(
            slot.subscriber is subscriber and slot.publisher_id == "entari.event/command/execute"
            for slot in owner._scope.subscribers
        )
        if not invocations:
            continue
        root = plugin_root(owner, plugins) if owner is not None else None
        result.append(CommandCapability(
            name=name, invocations=invocations, usage=parser.get_help(),
            description=parser.meta.description or "", plugin_id=root.id if root is not None else "entari.command",
            subscriber=subscriber, owner=owner, parser=parser,
            global_command=global_command, executable=executable,
        ))
    return tuple(sorted(result, key=lambda item: (item.plugin_id, item.name, item.subscriber.id)))


def command_is_active(binding: CommandCapability) -> bool:
    if binding.global_command and command._commands.subscribers.get(binding.subscriber.id) is not binding.subscriber:
        return False
    if not binding.subscriber.available or command.get_cmd(binding.subscriber) is not binding.parser:
        return False
    if binding.owner is None:
        return any(slot.subscriber is binding.subscriber for slot in command._commands.scope.subscribers)
    return any(plug is binding.owner for plug in active_plugins()) and any(
        subscriber is binding.subscriber for subscriber in get_plugin_subscribers(binding.owner)
    )


def normalize_command_line(command_line: str) -> tuple[str, str]:
    """Remove exactly one configured legal Entari prefix, preserving arguments."""
    from arclet.entari.config import EntariConfig

    line = command_line.lstrip()
    prefixes = EntariConfig.instance.basic.prefix
    for prefix in sorted((item for item in prefixes if item), key=len, reverse=True):
        if line.startswith(prefix):
            line = line[len(prefix):]
            break
    head = line.split(maxsplit=1)[0] if line.strip() else ""
    return line, head


def allowed_command_capabilities(allowed: Iterable[str]) -> tuple[CommandCapability, ...]:
    names = frozenset(allowed)
    return tuple(binding for binding in command_capabilities() if binding.name in names and binding.executable)


def resolve_command(command_line: str, bindings: Sequence[CommandCapability]) -> tuple[CommandCapability, str]:
    """Resolve one declared registration; a collision never selects arbitrarily."""
    line = command_line.lstrip()
    matches = [
        (len(invocation), binding) for binding in bindings if binding.executable for invocation in binding.invocations
        if line == invocation or line.startswith(invocation + " ") or line.startswith(invocation + "\t")
    ]
    if not matches:
        line, _head = normalize_command_line(command_line)
        matches = [
            (len(invocation), binding) for binding in bindings if binding.executable for invocation in binding.invocations
            if line == invocation or line.startswith(invocation + " ") or line.startswith(invocation + "\t")
        ]
    longest = max((length for length, _binding in matches), default=-1)
    selected = {binding.subscriber.id: binding for length, binding in matches if length == longest}
    if len(selected) != 1:
        raise ValueError("Command is unavailable, ambiguous, or not authorized for this generation")
    binding = next(iter(selected.values()))
    if not command_is_active(binding):
        raise ValueError("Command registration changed; start a new turn")
    return binding, line


async def execute_command(binding: CommandCapability, line: str, session: Session) -> object:
    """Run only the declared subscriber with real identity and all native filters."""
    event = CommandExecute(line, session)
    context = await generate_contexts(event)
    if not binding.executable or not command_is_active(binding):
        raise ValueError("Command registration changed before execution")
    task = asyncio.current_task()
    tracked = task is not None and task not in binding.subscriber._tasks
    if tracked:
        binding.subscriber._tasks.add(task)
    try:
        result = await binding.subscriber.handle(context)
        if isinstance(result, AsyncGeneratorType):
            async with aclosing(result):
                async for item in result:
                    if item is None or item is ExitState.stop:
                        continue
                    result = item
                    break
                else:
                    result = None
        if result is ExitState.stop or result is ExitState.block:
            raise PermissionError("Command did not execute: its native permission or parser checks declined it")
        result = result.args[0] if isinstance(result, _ExitException) else result
        checked = event.check_result(result)
        return checked.value if checked is not None else None
    finally:
        if tracked:
            binding.subscriber._tasks.discard(task)


def registered_tool_is_active(registered: Any) -> bool:
    from entari_plugin_llm.tools import available_functions

    return bool(
        available_functions.get(registered.subscriber.id) is registered
        and registered.subscriber.available
        and registered.owner is getattr(registered.subscriber, "__entari_plugin__", None)
        and (registered.owner is None or any(plug is registered.owner for plug in active_plugins()))
    )


def collect_capabilities(
    *, allowed_commands: Iterable[str] | None = None, authorized_tools: Iterable[Any] | None = None,
    skills: Iterable[Any] | None = None,
) -> tuple[Capability, ...]:
    """Project discovery labels without importing disabled plugins or granting permissions."""
    native = sys.modules.get("entari_plugin_llm.tools")
    live_tools = [entry for entry in getattr(native, "available_functions", {}).values() if registered_tool_is_active(entry)]
    if authorized_tools is None:
        authorized_tools = [entry for entry in live_tools if getattr(
            entry.subscriber, "__llm_chat_authorize_tool__", lambda _name: False,
        )(entry.function.name)]
    authorized_tools = tuple(authorized_tools)
    authorized = {id(tool) for tool in authorized_tools if registered_tool_is_active(tool)}
    if allowed_commands is None:
        allowed_commands = [name for entry in authorized_tools for name in getattr(
            entry.subscriber, "__llm_chat_command_allowlist__", lambda: (),
        )()]
    allowed = frozenset(allowed_commands)
    if skills is None:
        providers = {getattr(entry.subscriber, "__llm_chat_catalog_skills__", None) for entry in authorized_tools}
        skills = [skill for provider in providers if provider is not None for skill in provider(
            entry.function.name for entry in authorized_tools
        )]
    rows = [Capability(
        kind="command", name=binding.name, plugin_id=binding.plugin_id, description=binding.description,
        usage=binding.usage, direct=True, model=binding.name in allowed and binding.executable,
        permission="执行时检查原生权限；白名单不替代权限" if binding.executable else "仅原生消息入口；不可由模型执行",
    ) for binding in command_capabilities()]
    plugins = active_plugins()
    for registered in live_tools:
        owner = registered.owner
        root = plugin_root(owner, plugins) if owner is not None else None
        rows.append(Capability(
            kind="tool", name=registered.function.name, plugin_id=root.id if root is not None else registered.plugin_id,
            description=registered.function.description or "", usage=registered.function.name,
            direct=False, model=id(registered) in authorized,
            permission="本轮授权" if id(registered) in authorized else "未授权；实际对话重新检查",
        ))
    for skill in skills:
        rows.append(Capability(
            kind="skill", name=skill.name, plugin_id="llm_chat.skills", description=skill.description,
            usage="get_skill_instructions", direct=False, model=True,
            permission="只读操作说明，不授予工具或命令权限",
        ))
    return tuple(sorted(rows, key=lambda row: (row.plugin_id, row.kind, row.name)))
