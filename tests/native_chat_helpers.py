"""Native chat test seams: isolated SQLite and external provider/transport only."""

from __future__ import annotations

import json
from uuid import uuid4
from types import SimpleNamespace
import asyncio
from pathlib import Path
from datetime import UTC, datetime, timedelta
import importlib
from contextlib import contextmanager, asynccontextmanager
from collections import deque

import pytest
from satori import Role, User, Event, Guild, Login, Member, Channel, EventType, ChannelType, MessageObject
import litellm
from sqlalchemy import select
from satori.const import Api
from arclet.entari import Session, MessageCreatedEvent
from satori.client import Account, ApiInfo
import pytest_asyncio
from arclet.letoderea import Scope
from arclet.entari.config import EntariConfig
from arclet.entari.plugin import niche
from arclet.entari.session import EntariProtocol
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from arclet.entari.event.api import SendResponse
from arclet.entari.plugin.model import PluginDispatcher, current_plugin

if not hasattr(EntariConfig, "instance"):
    EntariConfig.instance = EntariConfig.load(Path(__file__).resolve().parents[1] / "entari.full.example.yml")

from entari_plugin_database import Base
from entari_plugin_llm.event import LLMToolEvent
from entari_plugin_llm.config import ScopedModel

from scripts.native_probe_transport import OpenAIWireTransport

from plugins.llm_chat import db as chat_database
from plugins.llm_chat import personality, agent_events, context_builder, session_manager, participation_admission
from plugins.llm_chat.config import LLMChatConfig, PersonaConfig
from plugins.llm_chat.models import ChatScope, ScopePersonaSelection
from plugins.llm_chat.persona import store as persona_store, memory_context
from plugins.llm_chat.memory import evidence
from plugins.llm_chat.scope_policy_store import ensure_scope_policy, update_scope_policy
from plugins.llm_chat.delivery_audit import install_delivery_audit
from plugins.llm_chat.group_delivery import install_group_delivery
from plugins.llm_chat.session_manager import ScopeIdentity
from plugins.llm_chat.product_migration import initialize_product_store

UTC = UTC
NOW = datetime(2026, 10, 10, 2, 0, tzinfo=UTC)
MODEL = ScopedModel(
    name="test-model",
    alias="test-model",
    provider="openai-compatible",
    vision=True,
    prompt="",
    extra={"max_retries": 0},
    base_url="https://provider.invalid/v1",
    api_key="not-a-real-key",
)


class Clock:
    def __init__(self, now=NOW):
        self.now = now
        self.monotonic = 0.0

    def __call__(self):
        return self.now

    def advance(self, **kwargs):
        self.now += timedelta(**kwargs)

    async def sleep(self, seconds):
        self.monotonic += seconds
        await asyncio.sleep(0)


def config(**sections):
    """Construct native grouped settings; callers override groups, never retired keys."""
    values = {
        "chat": {"model": "test-model"},
        "memory": {"enabled": False},
        "persona": {
            "default_persona": "alpha",
            "personas": {
                "alpha": PersonaConfig(name="Alpha", prompt="Alpha is a quiet fictional painter."),
                "beta": PersonaConfig(name="Beta", prompt="Beta is an independent fictional reader."),
            },
        },
    }
    for group, value in sections.items():
        values[group] = {**values.get(group, {}), **value} if isinstance(value, dict) else value
    return LLMChatConfig(**values)


@pytest_asyncio.fixture
async def chat_db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    engine = create_async_engine(
        f"sqlite+aiosqlite:///{tmp_path / 'native-chat.db'}", connect_args={"timeout": 15}
    )
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    for module in (
        chat_database,
        agent_events,
        context_builder,
        personality,
        session_manager,
        persona_store,
        memory_context,
        evidence,
        participation_admission,
    ):
        monkeypatch.setattr(module, "get_session", factory)
    await initialize_product_store("alpha", session_factory=factory, now=NOW)
    try:
        yield SimpleNamespace(engine=engine, factory=factory)
    finally:
        await engine.dispose()


@pytest_asyncio.fixture
async def native_transport(monkeypatch):
    clock = Clock()
    account = Account(
        Login(sn=0, platform="qq-client", adapter="onebot", user=User(id="companion-bot", name="Bot")),
        ApiInfo(),
        [],
        EntariProtocol,
    )
    account.connected.set()
    network = SimpleNamespace(
        wire=[],
        receipts=[],
        lookups=[],
        hold="",
        entered=asyncio.Event(),
        release=asyncio.Event(),
        outcome="success",
    )

    async def call_api(action, params):
        if action == Api.CHANNEL_GET:
            network.lookups.append(params["channel_id"])
            channel_type = ChannelType.DIRECT if params["channel_id"].startswith("private:") else ChannelType.TEXT
            return {"id": params["channel_id"], "name": "Companion test channel", "type": channel_type.value}
        if action == Api.MESSAGE_CREATE:
            network.wire.append(dict(params))
            if network.hold and network.hold in params["content"]:
                network.entered.set()
                await network.release.wait()
            if network.outcome == "unknown":
                raise TimeoutError("The external message result is unknown")
            if network.outcome == "empty":
                return []
            return [{"id": f"native-receipt-{len(network.wire)}", "content": params["content"]}]
        raise AssertionError(f"Unexpected external API action: {action}")

    monkeypatch.setattr(account.protocol, "call_api", call_api)
    group_dispose = install_group_delivery(clock=lambda: clock.monotonic, sleep=clock.sleep)
    audit_dispose = install_delivery_audit()
    receipt_scope = Scope.of()

    async def observe_receipts(event: SendResponse):
        if event.account is account:
            network.receipts.extend(event.result)

    receipt_scope.register(observe_receipts, event=SendResponse)

    def session(
        *,
        channel="companion-group",
        user="platform-alice",
        message="inbound-real",
        content="A real question",
        channel_type=ChannelType.TEXT,
        roles=(),
    ):
        speaker = User(id=user, name="Alice" if user == "platform-alice" else "Bob")
        origin = Event(
            EventType.MESSAGE_CREATED,
            NOW,
            account.self_info,
            channel=Channel(id=channel, type=channel_type, name="Companion test channel"),
            guild=Guild(id=channel, name="Companion test channel") if channel_type == ChannelType.TEXT else None,
            member=Member(user=speaker, roles=[Role(id=role) for role in roles])
            if channel_type == ChannelType.TEXT
            else None,
            user=speaker,
            message=MessageObject(id=message, content=content),
        )
        return Session(account, MessageCreatedEvent(account, origin))

    try:
        yield SimpleNamespace(account=account, network=network, session=session, clock=clock)
    finally:
        network.release.set()
        await audit_dispose()
        await group_dispose()
        pending = receipt_scope.dispose()
        if pending:
            await asyncio.gather(*pending)
        await account.protocol.session.close()


def install_provider(monkeypatch: pytest.MonkeyPatch, responses):
    """Inject public SDK HTTP transport; retain real Agno and SDK serialization."""
    script = deque(responses)

    async def completion(**payload):
        if not script:
            raise AssertionError("Unexpected extra external completion request")
        result = script.popleft()
        if isinstance(result, BaseException):
            raise result
        if callable(result):
            result = result(payload)
            if hasattr(result, "__await__"):
                result = await result
        return result

    wire = OpenAIWireTransport(completion)
    monkeypatch.setattr("agno.models.openai.chat.AsyncOpenAIClient", wire.client)
    for module_name in (
        "entari_plugin_llm.service",
        "utils.llm_model_core.snapshot",
    ):
        monkeypatch.setattr(importlib.import_module(module_name), "get_model_config", lambda *_args, **_kwargs: MODEL)
    return wire.requests


def response(content=None, *, calls=()):
    return litellm.ModelResponse(
        model=MODEL.name,
        choices=[
            {
                "index": 0,
                "finish_reason": "tool_calls" if calls else "stop",
                "message": {"role": "assistant", "content": content, "tool_calls": list(calls) or None},
            }
        ],
        usage={"prompt_tokens": 2, "completion_tokens": 3, "total_tokens": 5},
    )


def tool_call(name, arguments, call_id):
    return {"id": call_id, "type": "function", "function": {"name": name, "arguments": json.dumps(arguments)}}


@contextmanager
def product_tool_scope(recorder):
    """Supply the explicit native run ownership required by policy unit tests."""
    from plugins.llm_chat.core.tool_trace import llm_chat_tool_trace_scope
    from plugins.llm_chat.product_runtime import product_generation_scope
    from plugins.llm_chat.runtime_context import copy_llm_chat_context
    from plugins.llm_chat.tool_policy import tool_call_limit_scope

    context = copy_llm_chat_context()
    with (
        product_generation_scope(MODEL, ctx=context),
        tool_call_limit_scope(64),
        llm_chat_tool_trace_scope(recorder),
    ):
        yield


@asynccontextmanager
async def native_tools():
    """Use Entari's native niche lifecycle, with no import/package aliases."""
    owner = niche(f"native-chat-tests-{uuid4().hex}", config={})(lambda _plugin: None)
    owner.exec_apply()
    token = current_plugin.set(owner)
    try:
        from plugins.llm_chat.tool_authorization import register_product_tool

        dispatcher = PluginDispatcher(owner, LLMToolEvent)
        dispatcher.register_hooks.append(register_product_tool)
        yield dispatcher
    finally:
        current_plugin.reset(token)
        pending = owner.dispose()
        if pending:
            # Disposal must settle native subscribers before the next test.
            await asyncio.gather(*pending)


async def scope(database, *, channel="companion-group", persona="alpha"):
    result = await session_manager.get_or_create_scope(
        ScopeIdentity("qq-client", "companion-bot", channel, channel, "Companion test channel"),
    )
    async with database.factory() as db, db.begin():
        selection = await db.get(ScopePersonaSelection, result.id)
        if selection is None:
            db.add(ScopePersonaSelection(scope_id=result.id, persona_key=persona))
        else:
            selection.persona_key = persona
    return result


async def set_policy(scope_id, participation="followup", *, persona_key="alpha", now=NOW, expected_revision=None):
    async with chat_database.transaction() as db:
        native = await db.get(ChatScope, scope_id)
        assert native is not None
        policy = await ensure_scope_policy(db, native, persona_key, now=now)
    return await update_scope_policy(
        scope_id, expected_revision=policy.revision if expected_revision is None else expected_revision,
        participation=participation, persona_key=persona_key, now=now,
    )


async def native_rows(database, model):
    async with database.factory() as db:
        return list((await db.scalars(select(model))).all())
