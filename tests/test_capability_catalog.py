"""Behavioral discovery, native permission and stale-registration regressions."""

from __future__ import annotations

import asyncio
import json
from contextlib import asynccontextmanager
from contextvars import Context
from uuid import uuid4
from types import ModuleType

import pytest
import pytest_asyncio
from arclet.alconna import Alconna, Args, CommandMeta
from arclet.entari import Session, command
from arclet.entari.config import EntariConfig
from arclet.entari.filter import superusers
from arclet.entari.plugin import niche, find_plugin, get_plugins
from arclet.entari.plugin.model import Plugin, current_plugin
from arclet.letoderea import ExitState
from companion_helpers import MODEL, native_tools, response, tool_call
from entari_plugin_llm.service import LLMService
from entari_plugin_llm.runtime import RunOptions
from entari_plugin_llm.tools import available_functions, get_agno_tools

from plugins.llm_chat.agent_context import AgentAccessContext, agent_access_scope
from plugins.llm_chat.core.tool_trace import ToolTraceRecorder, llm_chat_tool_trace_scope
from plugins.llm_chat.product_runtime import create_run_options, product_generation_scope
from plugins.llm_chat.tool_authorization import freeze_authorized_tools
from plugins.llm_chat.tool_policy import tool_call_limit_scope
from plugins.llm_chat.tools.call_plugin import CommandToolContext, register_call_plugin
from plugins.llm_chat.tools.list_capabilities import register_list_capabilities
from plugins.llm_chat.tools._registration import create_tool_dispatcher, register_tool
from scripts.native_probe_transport import openai_wire_transport
from utils.llm_model_core.provider import provider_clients_scope
from utils.capability_catalog import (
    allowed_command_capabilities,
    collect_capabilities,
    command_capabilities,
    command_is_active,
    execute_command,
    resolve_command,
)

pytest_plugins = ["companion_helpers"]


@pytest_asyncio.fixture(autouse=True)
async def command_test_plugins():
    """Keep native command guards; omit optional database-backed user middleware."""
    states = [(item, item.is_available) for item in get_plugins(subplugged=True)]
    user_plugin = find_plugin("entari_plugin_user")
    if user_plugin is not None:
        pending = user_plugin.disable()
        if pending:
            await asyncio.gather(*pending)
    try:
        yield
    finally:
        for item, available in states:
            if available and not item.is_available:
                pending = item.enable()
                if pending:
                    await asyncio.gather(*pending)


@asynccontextmanager
async def command_owner():
    owner = Context().run(lambda: niche(f"catalog-command-{uuid4().hex}", config={})(lambda _plugin: None))
    owner.exec_apply()
    token = current_plugin.set(owner)
    try:
        yield owner
    finally:
        current_plugin.reset(token)
        if owner.available:
            pending = owner.dispose()
            if pending:
                await asyncio.gather(*pending)


def register_command(owner, head, observed, *, description="A native command", operator=False, mounted=False, executable=False, finish=False):
    async def handler(session: Session, value: str) -> str:
        observed.append((session, value))
        result = f"observed:{value}"
        return ExitState.block.finish(result) if finish else result

    handler.__module__ = owner.module.__name__
    token = current_plugin.set(owner)
    try:
        parser = Alconna(head, Args["value", str], meta=CommandMeta(description))
        if mounted:
            dispatcher = command.mount(parser)
            if executable:
                dispatcher.as_execute()
            subscriber = dispatcher(handler)
        else:
            subscriber = command.on(parser)(handler)
        if operator:
            subscriber.propagate(superusers())
        return subscriber
    finally:
        current_plugin.reset(token)


def access(*, trigger="message", ambient=False):
    return AgentAccessContext(
        scope_id=1, session_id=1, turn_id=1, user_id="canonical-real-member",
        raw_user_text="Execute the exact requested command", trigger_kind=trigger,
        capability_names=frozenset({"companion.ambient", "send_msg"}) if ambient else frozenset(),
    )


@pytest.mark.asyncio
async def test_command_whitelist_preserves_actual_session_and_native_superuser_checks(native_transport, monkeypatch):
    head = f"catalog_{uuid4().hex}"
    other = f"unlisted_{uuid4().hex}"
    observed = []
    allowed = [head]
    monkeypatch.setattr(EntariConfig.instance.basic, "prefix", ["/", "."])
    monkeypatch.setattr(EntariConfig.instance.basic, "superusers", {"onebot": ["platform-root"]})
    async with command_owner() as owner, native_tools() as dispatcher:
        register_command(owner, head, observed, operator=True)
        register_command(owner, other, observed)
        command_tool = register_call_plugin(dispatcher, CommandToolContext(lambda: allowed, lambda _text: None))
        catalog_tool = register_list_capabilities(dispatcher)
        member = native_transport.session(user="platform-alice")
        root = native_transport.session(user="platform-root")
        with (
            agent_access_scope(access()), product_generation_scope(MODEL, session=member),
            tool_call_limit_scope(32), llm_chat_tool_trace_scope(ToolTraceRecorder()),
        ):
            create_run_options()
            rows = (await catalog_tool.callable_target(query=head, limit=20))["items"]
            assert any(row["name"] == head and row["model"] and "执行时检查" in row["permission"] for row in rows)
            with pytest.raises(PermissionError, match="native permission"):
                await command_tool.callable_target(member, f"/{head} denied")
            assert observed == []
        with (
            agent_access_scope(access()), product_generation_scope(MODEL, session=root),
            tool_call_limit_scope(32), llm_chat_tool_trace_scope(ToolTraceRecorder()),
        ):
            create_run_options()
            # The actual Session, not display identity or catalog labels, controls permission.
            assert await command_tool.callable_target(root, f".{head} exact-value") == "observed:exact-value"
            assert observed == [(root, "exact-value")]
            with pytest.raises(ValueError, match="not authorized"):
                await command_tool.callable_target(root, f"{other} not-whitelisted")
            allowed.clear()
            rows = (await catalog_tool.callable_target(query=head, limit=20))["items"]
            assert all(not row["model"] for row in rows if row["kind"] == "command")
            with pytest.raises(PermissionError, match="authorization changed"):
                await command_tool.callable_target(root, f"{head} revoked")
            assert observed == [(root, "exact-value")]


@pytest.mark.asyncio
@pytest.mark.parametrize(("trigger", "ambient"), [("scheduled", False), ("autonomous", False), ("message", True)])
async def test_catalog_never_grants_arbitrary_command_authority_to_nonmember_turns(trigger, ambient):
    async with native_tools() as dispatcher:
        register_call_plugin(dispatcher, CommandToolContext(lambda: ["echo"], lambda _text: None))
        register_list_capabilities(dispatcher)
        with agent_access_scope(access(trigger=trigger, ambient=ambient)):
            tools = freeze_authorized_tools()
            assert "call_plugin" not in tools
            assert "list_capabilities" in tools
            rows = collect_capabilities(allowed_commands=(), authorized_tools=tools.values(), skills=())
            assert not any(row.kind == "command" and row.model for row in rows)


@pytest.mark.asyncio
async def test_disabled_and_replaced_command_does_not_rebind_frozen_authorization(native_transport):
    head = f"reload_{uuid4().hex}"
    observed = []
    session = native_transport.session()
    async with command_owner() as old_owner:
        register_command(old_owner, head, observed, description="Original handler")
        old_binding, line = resolve_command(f"{head} original", allowed_command_capabilities([head]))
        assert await execute_command(old_binding, line, session) == "observed:original"
        old_owner.disable()
        assert not command_is_active(old_binding)
        assert not any(row.name == head for row in command_capabilities())
        async with command_owner() as new_owner:
            register_command(new_owner, head, observed, description="Replacement handler")
            with pytest.raises(ValueError, match="registration changed"):
                resolve_command(f"{head} stale", (old_binding,))
            new_binding, line = resolve_command(f"{head} replacement", allowed_command_capabilities([head]))
            pending = old_owner.dispose()
            if pending:
                await asyncio.gather(*pending)
            assert command_is_active(new_binding)
            assert await execute_command(new_binding, line, session) == "observed:replacement"
            assert [value for _session, value in observed] == ["original", "replacement"]
            assert any(row.name == head and row.description == "Replacement handler" for row in collect_capabilities())
        assert not any(row.name == head for row in command_capabilities())


@pytest.mark.asyncio
async def test_mounted_command_discovery_does_not_invent_an_execute_route(native_transport):
    direct = f"direct_{uuid4().hex}"
    executable = f"execute_{uuid4().hex}"
    observed = []
    async with command_owner() as owner:
        register_command(owner, direct, observed, mounted=True)
        register_command(owner, executable, observed, mounted=True, executable=True, finish=True)
        rows = collect_capabilities(allowed_commands=[direct, executable], authorized_tools=(), skills=())
        assert any(row.name == direct and row.direct and not row.model for row in rows)
        assert any(row.name == executable and row.model for row in rows)
        with pytest.raises(ValueError, match="not authorized"):
            resolve_command(f"{direct} unavailable", allowed_command_capabilities([direct]))
        binding, line = resolve_command(f"{executable} mounted-value", allowed_command_capabilities([executable]))
        session = native_transport.session()
        assert await execute_command(binding, line, session) == "observed:mounted-value"
        assert observed == [(session, "mounted-value")]


@pytest.mark.asyncio
async def test_disabled_native_tools_disappear_with_their_document_skills():
    async with native_tools() as dispatcher:
        async def send_msg():
            raise AssertionError("Discovery must not execute a sending tool")

        send_msg.__module__ = dispatcher.plugin.module.__name__
        dispatcher(send_msg)
        rows = collect_capabilities()
        assert any(row.kind == "tool" and row.name == "send_msg" and row.model for row in rows)
        assert any(row.kind == "skill" and row.name == "message-composition" for row in rows)
        assert not any(row.kind == "skill" and row.name == "image-creation" for row in rows)
        dispatcher.plugin.disable()
        rows = collect_capabilities()
        assert not any(row.kind == "tool" and row.name == "send_msg" for row in rows)
        assert not any(row.kind == "skill" and row.name == "message-composition" for row in rows)
        dispatcher.plugin.enable()
        assert any(row.kind == "skill" and row.name == "message-composition" for row in collect_capabilities())


@pytest.mark.asyncio
async def test_native_skill_reads_share_budget_across_real_agent_runs():
    recorder = ToolTraceRecorder()
    replies = [
        response(calls=[tool_call("get_skill_instructions", {"skill_name": "message-composition"}, f"doc-first-{index}") for index in range(7)]),
        response("Seven native document reads completed."),
        response(calls=[
            tool_call("get_skill_instructions", {"skill_name": "message-composition"}, "doc-recovery-allowed"),
            tool_call("get_skill_instructions", {"skill_name": "message-composition"}, "doc-recovery-over-limit"),
        ]),
        response("The shared allowance is exhausted."),
        response(calls=[tool_call("get_skill_instructions", {"skill_name": "message-composition"}, "doc-new-run-over-limit")]),
        response("No additional document read was executed."),
    ]
    async with native_tools() as dispatcher:
        async def send_msg():
            raise AssertionError("The budget fixture must not send messages")

        send_msg.__module__ = dispatcher.plugin.module.__name__
        dispatcher(send_msg)
        with (
            product_generation_scope(MODEL), tool_call_limit_scope(8) as budget,
            llm_chat_tool_trace_scope(recorder),
        ):
            async with provider_clients_scope(), openai_wire_transport(lambda **_body: replies.pop(0)) as wire:
                await LLMService().generate("Read the document.", runtime=create_run_options(), max_retries=0)
                assert budget.used == 7
                assert any(
                    item.get("role") == "tool" and "This document is read-only guidance" in item.get("content", "")
                    for item in wire.requests[1]["messages"]
                )
                await LLMService().generate("Continue within the same allowance.", runtime=create_run_options(), max_retries=0)
                assert budget.used == 8
                await LLMService().generate("The allowance cannot reset.", runtime=create_run_options(), max_retries=0)
                assert budget.used == 8
                assert len(wire.requests) == 6
                assert any(
                    item.get("role") == "tool" and "Tool call limit reached" in item.get("content", "")
                    for request in wire.requests for item in request["messages"]
                )
            assert len(recorder.events) == 8
            assert all(
                event.tool_name == "get_skill_instructions" and event.status == "succeeded" and event.effect == "observed"
                for event in recorder.events
            )


@pytest.mark.asyncio
async def test_native_skill_read_is_cancelled_after_owning_generation_exits():
    entered = asyncio.Event()
    release = asyncio.Event()
    recorder = ToolTraceRecorder()

    async def provider_reply(**_body):
        entered.set()
        await release.wait()
        return response(calls=[tool_call("get_skill_instructions", {"skill_name": "message-composition"}, "late-native-document")])

    async with native_tools() as dispatcher:
        async def send_msg():
            raise AssertionError("The lifetime fixture must not send messages")

        send_msg.__module__ = dispatcher.plugin.module.__name__
        dispatcher(send_msg)
        async with provider_clients_scope(), openai_wire_transport(provider_reply) as wire:
            task = None
            try:
                with (
                    product_generation_scope(MODEL), tool_call_limit_scope(8) as budget,
                    llm_chat_tool_trace_scope(recorder),
                ):
                    task = asyncio.create_task(LLMService().generate("Read only while owned.", runtime=create_run_options(), max_retries=0))
                    await asyncio.wait_for(entered.wait(), timeout=5)
                release.set()
                with pytest.raises(asyncio.CancelledError):
                    await task
                assert budget.used == 0
                assert recorder.events == []
                assert len(wire.requests) == 1
            finally:
                release.set()
                if task is not None:
                    if not task.done():
                        task.cancel()
                    await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
async def test_native_document_cannot_disclose_a_tool_disabled_during_provider_call():
    entered = asyncio.Event()
    release = asyncio.Event()
    recorder = ToolTraceRecorder()

    async def provider_reply(**_body):
        if not entered.is_set():
            entered.set()
            await release.wait()
            return response(calls=[tool_call("get_skill_instructions", {"skill_name": "message-composition"}, "withdrawn-document")])
        return response("The former tool is no longer authorized.")

    async with native_tools() as dispatcher:
        async def send_msg():
            raise AssertionError("The permission fixture must not send messages")

        send_msg.__module__ = dispatcher.plugin.module.__name__
        dispatcher(send_msg)
        async with provider_clients_scope(), openai_wire_transport(provider_reply) as wire:
            with (
                product_generation_scope(MODEL), tool_call_limit_scope(8) as budget,
                llm_chat_tool_trace_scope(recorder),
            ):
                task = asyncio.create_task(LLMService().generate("Read a currently allowed document.", runtime=create_run_options(), max_retries=0))
                try:
                    await asyncio.wait_for(entered.wait(), timeout=5)
                    dispatcher.plugin.disable()
                    release.set()
                    await task
                    assert budget.used == 1
                    assert len(recorder.events) == 1
                    assert recorder.events[0].status != "succeeded"
                    assert recorder.events[0].effect == "none"
                    assert "This document is read-only guidance" not in json.dumps(wire.requests)
                finally:
                    release.set()
                    if not task.done():
                        task.cancel()
                    await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
async def test_staged_native_command_is_never_discovered_or_executable(native_transport):
    live_head = f"live_{uuid4().hex}"
    candidate_head = f"candidate_{uuid4().hex}"
    observed = []
    async with command_owner() as live_owner:
        register_command(live_owner, live_head, observed)
        live_binding, line = resolve_command(f"{live_head} preserved", allowed_command_capabilities([live_head]))
        candidate = Plugin(live_owner.id, ModuleType(live_owner.module.__name__), config={}, staged=True)
        try:
            register_command(candidate, candidate_head, observed)
            assert not any(row.name == candidate_head for row in command_capabilities())
            assert not any(row.name == candidate_head for row in collect_capabilities(allowed_commands=[candidate_head]))
            with pytest.raises(ValueError, match="not authorized"):
                resolve_command(f"{candidate_head} forbidden", allowed_command_capabilities([candidate_head]))
            assert command_is_active(live_binding)
        finally:
            pending = candidate.dispose()
            if pending:
                await asyncio.gather(*pending)
        session = native_transport.session()
        assert await execute_command(live_binding, line, session) == "observed:preserved"
        assert observed == [(session, "preserved")]


@pytest.mark.asyncio
async def test_native_nested_tool_disable_fences_executor_even_with_outer_owner_alive():
    observed = []
    replies = [
        response(calls=[tool_call("catalog_nested_echo", {"value": "must-not-run"}, "disabled-niche-tool")]),
        response("The nested tool is inactive."),
    ]
    async with command_owner():
        dispatcher = create_tool_dispatcher(f"nested-tools-{uuid4().hex}")

        async def catalog_nested_echo(value: str) -> str:
            observed.append(value)
            return value

        subscriber = register_tool(dispatcher, catalog_nested_echo)
        binding = available_functions[subscriber.id]
        tools, executors = get_agno_tools(registered=[binding], include_configured=False)
        dispatcher.plugin.disable()
        with tool_call_limit_scope(8), llm_chat_tool_trace_scope(ToolTraceRecorder()):
            async with provider_clients_scope(), openai_wire_transport(lambda **_body: replies.pop(0)) as wire:
                result = await LLMService().generate(
                    "Use the previously declared tool.",
                    runtime=RunOptions(model_config=MODEL, tools=tools, executors=executors, skills=[]),
                    max_retries=0,
                )
                assert result.content == "The nested tool is inactive."
                assert observed == []
                tool_results = [item for item in wire.requests[1]["messages"] if item.get("role") == "tool"]
                assert len(tool_results) == 1
                assert json.loads(tool_results[0]["content"])["ok"] is False
