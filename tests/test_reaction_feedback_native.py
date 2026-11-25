"""Native per-message reactions across the Entari protocol boundary."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest
import pytest_asyncio
from arclet.entari import MessageCreatedEvent, Session
from arclet.entari.session import EntariProtocol
from satori.client import Account, ApiInfo

from plugins.llm_chat import protocol_compat, reaction_feedback

pytest_plugins = ["native_chat_helpers"]


@pytest_asyncio.fixture
async def reaction_transport(native_transport, monkeypatch):
    """Replace external API IO only; keep native internal instrumentation intact."""
    monkeypatch.setattr(reaction_feedback, "_LLONEBOT_REACTION_BACKENDS", {})
    restore = protocol_compat.install_entari_internal_bridge()
    account = Account(native_transport.account.self_info, ApiInfo(), [], EntariProtocol)
    account.connected.set()
    wire = []
    active = set()
    applied = asyncio.Event()
    gate = SimpleNamespace(message=None, entered=asyncio.Event(), release=asyncio.Event(), used=False)
    external = native_transport.account.protocol.call_api

    async def call_api(action, params, method="POST"):
        if action == "internal/get_version_info":
            assert method == "POST"
            return {"app_name": "LLOneBot"}
        if action == "internal/set_msg_emoji_like":
            assert method == "POST"
            assert set(params) == {"message_id", "emoji_id", "set"}
            assert isinstance(params["emoji_id"], int)
            if params["set"] and params["message_id"] == gate.message and not gate.used:
                gate.used = True
                gate.entered.set()
                await gate.release.wait()
            wire.append(dict(params))
            key = (params["message_id"], params["emoji_id"])
            if params["set"]:
                active.add(key)
                applied.set()
            else:
                active.discard(key)
            return {}
        return await external(action, params)

    monkeypatch.setattr(account.protocol, "call_api", call_api)

    def session(**kwargs):
        original = native_transport.session(**kwargs)
        return Session(account, MessageCreatedEvent(account, original.event._origin))

    try:
        yield SimpleNamespace(session=session, wire=wire, active=active, gate=gate, applied=applied)
    finally:
        gate.release.set()
        await account.protocol.session.close()
        restore()


def emoji(stage):
    return int(reaction_feedback._REACTION_EMOJIS[stage])


@pytest.mark.asyncio
async def test_late_old_worker_and_cleanup_cannot_erase_replacement(reaction_transport):
    transport = reaction_transport
    transport.gate.message = 501
    session = transport.session(message="501")
    old = reaction_feedback.MessageReactionFeedback(session, pytest.fail)
    replacement = reaction_feedback.MessageReactionFeedback(session, pytest.fail)
    try:
        await old.set_stage("processing")
        await transport.gate.entered.wait()
        await replacement.tool_started("web_search")
        finishing = asyncio.create_task(replacement.finish("success"))
        await asyncio.sleep(0)
        transport.gate.release.set()
        await finishing
        await old.aclose()
        await old.finish("failed")
        assert transport.active == {(501, emoji("success"))}
        assert transport.wire[-1] == {"message_id": 501, "emoji_id": emoji("success"), "set": True}
    finally:
        transport.gate.release.set()
        await old.aclose()
        await replacement.aclose()


@pytest.mark.asyncio
async def test_silent_finish_clears_processing_without_adding_read_state(reaction_transport):
    transport = reaction_transport
    feedback = reaction_feedback.MessageReactionFeedback(transport.session(message="701"), pytest.fail)
    try:
        await feedback.set_stage("processing")
        await asyncio.wait_for(transport.applied.wait(), timeout=1)
        await feedback.finish_silent()
        assert transport.active == set()
        assert transport.wire == [
            {"message_id": 701, "emoji_id": emoji("processing"), "set": state}
            for state in (True, False)
        ]
    finally:
        await feedback.aclose()


@pytest.mark.asyncio
async def test_native_protocol_timeout_fails_open_and_clears_worker(reaction_transport):
    transport = reaction_transport
    transport.gate.message = 801
    timed_out = asyncio.Event()
    warnings = []

    def warn(message):
        warnings.append(message)
        timed_out.set()

    session = transport.session(message="801")
    feedback = reaction_feedback.MessageReactionFeedback(session, warn, timeout_seconds=0.1)
    tasks_before = asyncio.all_tasks()
    try:
        await feedback.set_stage("processing")
        await asyncio.wait_for(transport.gate.entered.wait(), timeout=1)
        assert await asyncio.wait_for(session.send("Reply without waiting for feedback"), timeout=1)
        await asyncio.wait_for(timed_out.wait(), timeout=1)
        await feedback.tool_started("web_search")
        await feedback.finish("failed")
        assert len(warnings) == 1
        assert transport.wire == []
        assert transport.active == set()
    finally:
        transport.gate.release.set()
        await feedback.aclose()
    assert asyncio.all_tasks() <= tasks_before
