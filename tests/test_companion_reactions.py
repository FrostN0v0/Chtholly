"""Applied-source reactions through native Session, protocol and model boundaries."""

from __future__ import annotations

from types import SimpleNamespace
import asyncio

import pytest
from arclet.entari import Session, MessageCreatedEvent
from satori.client import Account, ApiInfo
import pytest_asyncio
from arclet.letoderea import Contexts
from companion_helpers import NOW, Clock, scope, until, config, response, tool_call, native_tools, install_provider, set_policy
from arclet.entari.session import EntariProtocol
from test_companion_budget_queue import generate, incoming, bind_budget, prepared_dialogue

from plugins.llm_chat import protocol_compat, reaction_feedback
from plugins.llm_chat.companion import store
from utils.companion_core.speech import SpeechScore, SpeechGateResult
from plugins.llm_chat.steer_inputs import SteerInputRejected
from plugins.llm_chat.reaction_feedback import llm_chat_reaction_scope
from plugins.llm_chat.companion.reactions import AppliedInputReactionFeedback
from plugins.llm_chat.companion.dialogue_manager import DialogueManager
from plugins.llm_chat.companion.dialogue_session import host_dialogue_session

pytest_plugins = ["companion_helpers"]


@pytest_asyncio.fixture
async def reaction_transport(native_transport, monkeypatch):
    """Replace external API IO only; keep native internal instrumentation intact."""
    monkeypatch.setattr(reaction_feedback, "_LLONEBOT_REACTION_BACKENDS", {})
    restore = protocol_compat.install_entari_internal_bridge()
    account = Account(native_transport.account.self_info, ApiInfo(), [], EntariProtocol)
    account.connected.set()
    wire = []
    active = set()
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
            else:
                active.discard(key)
            return {}
        return await external(action, params)

    monkeypatch.setattr(account.protocol, "call_api", call_api)

    def session(**kwargs):
        original = native_transport.session(**kwargs)
        return Session(account, MessageCreatedEvent(account, original.event._origin))

    try:
        yield SimpleNamespace(session=session, wire=wire, active=active, gate=gate, account=account)
    finally:
        gate.release.set()
        await account.protocol.session.close()
        restore()


def emoji(stage):
    # Assert the production mapping, never copy a second set of emoji constants.
    return int(reaction_feedback._REACTION_EMOJIS[stage])


@pytest.mark.asyncio
async def test_prepared_batch_and_supplements_only_react_when_sent_to_native_model(
    companion_db, reaction_transport, monkeypatch
):
    transport = reaction_transport
    root = transport.session(message="101", content="Give a short answer")
    accepted = transport.session(user="platform-bob", message="102", content="Include blue")
    deferred = transport.session(user="platform-carol", message="103", content="background " * 20_000)
    supplement = transport.session(user="platform-dave", message="104", content="Please include green too")
    untouched = transport.session(user="platform-erin", message="105", content="Not yet applied")
    feedback = AppliedInputReactionFeedback(pytest.fail)
    returned = []
    async with prepared_dialogue(
        companion_db,
        monkeypatch,
        root,
        initial=(incoming(accepted, sequence=2), incoming(deferred, sequence=3)),
        defer=lambda source: returned.append(source) is None,
        feedback=feedback,
    ) as (state, _registry, prepared, settings):
        bind_budget(state, prepared, settings, root, slack=3000)
        await feedback.set_stage("processing")
        await state.prepare_first_request(prepared)
        assert returned == [deferred]
        assert transport.wire == []  # Prepared and admitted is not yet a model request.
        await feedback.set_stage("thinking")
        tool_sources = []

        async def reaction_probe() -> dict:
            """Read a deterministic value at the native tool boundary."""
            tool_sources.extend(item.session.event.message.id for item in state.inputs if state.input_applied(item))
            return {"result": "native tool completed"}

        def first_candidate(_payload):
            assert state.admit(incoming(supplement, directed=True, sequence=4))
            return response("obsolete candidate")

        payloads = install_provider(
            monkeypatch,
            [
                first_candidate,
                response(calls=[tool_call("reaction_probe", {}, "reaction-probe")]),
                response("Blue and green."),
            ],
        )
        try:
            with llm_chat_reaction_scope(feedback):
                async with native_tools() as dispatcher:
                    reaction_probe.__module__ = dispatcher.plugin.module.__name__
                    dispatcher(reaction_probe)
                    await generate(root, state, prepared)
            assert state.admit(incoming(untouched, directed=True, sequence=5))
            await feedback.finish("success")
            assert len(payloads) == 3
            assert set(tool_sources) == {"101", "102", "104"}
            assert {item["message_id"] for item in transport.wire} == {101, 102, 104}
            assert transport.active == {(message_id, emoji("success")) for message_id in (101, 102, 104)}
        finally:
            await feedback.aclose()


@pytest.mark.asyncio
async def test_oversized_root_never_reacts_without_a_model_request(companion_db, reaction_transport, monkeypatch):
    root = reaction_transport.session(message="201")
    feedback = AppliedInputReactionFeedback(pytest.fail)
    try:
        async with prepared_dialogue(companion_db, monkeypatch, root, feedback=feedback) as (
            state,
            _registry,
            prepared,
            settings,
        ):
            bind_budget(state, prepared, settings, root, slack=-1)
            await feedback.set_stage("processing")
            with pytest.raises(SteerInputRejected, match="input_budget_exceeded"):
                await state.prepare_first_request(prepared)
            await feedback.finish("failed")
        assert reaction_transport.wire == []
    finally:
        await feedback.aclose()


@pytest.mark.asyncio
async def test_low_score_and_observer_input_never_create_feedback(companion_db, reaction_transport):
    native_scope = await scope(companion_db)
    await set_policy(native_scope.id, "ambient", proactive_contact=False, persona_key="alpha", now=NOW)
    clock = Clock()
    scored = []

    async def deny_speech(_scope, _mode, inputs):
        scored.extend(inputs)
        return SpeechGateResult("scored", SpeechScore(0, 1), 75)

    async def unexpected_generation(_batch):
        pytest.fail("Low-score observation must not invoke the model")

    manager = DialogueManager(
        config(), unexpected_generation, clock=clock, session_factory=companion_db.factory, speech_gate=deny_speech
    )
    try:
        source = reaction_transport.session(message="301", content="Unaddressed ambient observation")
        assert await manager.admit(source, Contexts(), directed=False)
        assert reaction_transport.wire == []
        clock.advance(seconds=2)
        manager.wake()
        await until(lambda: len(scored) == 1)
        assert scored[0].session is source
        assert reaction_transport.wire == []
    finally:
        await manager.aclose()


@pytest.mark.asyncio
async def test_slow_target_never_blocks_reply_or_other_applied_sources(reaction_transport):
    transport = reaction_transport
    transport.gate.message = 401
    feedback = AppliedInputReactionFeedback(pytest.fail)
    slow = transport.session(message="401")
    other = transport.session(user="platform-bob", message="402")
    try:
        await asyncio.wait_for(feedback.apply_inputs((slow, other)), timeout=0.2)
        await transport.gate.entered.wait()
        # The native reply does not await the feedback worker's held protocol IO.
        receipts = await asyncio.wait_for(slow.send("First reply"), timeout=0.2)
        assert receipts
        await until(lambda: any(item["message_id"] == 402 for item in transport.wire))
        transport.gate.release.set()
        await feedback.finish("success")
        assert transport.active == {(401, emoji("success")), (402, emoji("success"))}
    finally:
        transport.gate.release.set()
        await feedback.aclose()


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
@pytest.mark.parametrize("stage", ["partial", "failed", "declined", "success"])
async def test_terminal_stages_remain_truthful_for_each_applied_source(reaction_transport, stage):
    transport = reaction_transport
    feedback = AppliedInputReactionFeedback(pytest.fail)
    try:
        await feedback.apply_inputs((transport.session(message="601"), transport.session(message="602")))
        await feedback.tool_started("generate_image")
        await feedback.tool_failed()
        await feedback.finish(stage)
        await feedback.apply_inputs((transport.session(message="603"),))
        assert transport.active == {(601, emoji(stage)), (602, emoji(stage))}
        assert all(item["message_id"] != 603 for item in transport.wire)
    finally:
        await feedback.aclose()


@pytest.mark.asyncio
async def test_silent_and_autonomous_feedback_add_no_received_or_read_state(reaction_transport):
    transport = reaction_transport
    autonomous = AppliedInputReactionFeedback(pytest.fail)
    await autonomous.set_stage("processing")
    await autonomous.tool_started("web_search")
    await autonomous.finish("success")
    await autonomous.aclose()
    assert transport.wire == []
    silent = AppliedInputReactionFeedback(pytest.fail)
    try:
        await silent.apply_inputs((transport.session(message="701"), transport.session(message="702")))
        await silent.finish_silent()
        assert transport.active == set()
        assert {item["message_id"] for item in transport.wire} == {701, 702}
        assert all(item["emoji_id"] == emoji("processing") for item in transport.wire)
    finally:
        await silent.aclose()


@pytest.mark.asyncio
async def test_native_protocol_timeout_fails_open_and_clears_worker(reaction_transport):
    transport = reaction_transport
    transport.gate.message = 801
    warnings = []
    feedback = AppliedInputReactionFeedback(warnings.append, timeout_seconds=0.1)
    tasks_before = asyncio.all_tasks()
    try:
        await feedback.apply_inputs((transport.session(message="801"),))
        await transport.gate.entered.wait()
        await until(lambda: len(warnings) == 1)
        await feedback.tool_started("web_search")
        await feedback.finish("failed")
        assert transport.wire == []
        assert transport.active == set()
    finally:
        transport.gate.release.set()
        await feedback.aclose()
    assert asyncio.all_tasks() <= tasks_before


@pytest.mark.asyncio
async def test_cancelled_fanout_clears_only_its_applied_transients(reaction_transport):
    transport = reaction_transport
    feedback = AppliedInputReactionFeedback(pytest.fail)
    tasks_before = asyncio.all_tasks()
    try:
        await feedback.apply_inputs((transport.session(message="901"), transport.session(message="902")))
        await until(lambda: len(transport.active) == 2)
        await feedback.clear_transient()
        await feedback.tool_started("web_search")
        await feedback.apply_inputs((transport.session(message="903"),))
        assert transport.active == set()
        assert {item["message_id"] for item in transport.wire} == {901, 902}
    finally:
        await feedback.aclose()
    assert asyncio.all_tasks() <= tasks_before


@pytest.mark.asyncio
async def test_native_autonomous_root_has_no_target_but_real_supplement_does(companion_db, reaction_transport):
    transport = reaction_transport
    native_scope = await scope(companion_db)
    source = transport.session(message="1001", content="A real supplemental question")
    host = host_dialogue_session(transport.account, native_scope, source.channel)
    feedback = AppliedInputReactionFeedback(pytest.fail)
    try:
        await feedback.apply_inputs((host, source))
        await feedback.finish("success")
        assert host.event.message is None
        assert transport.active == {(1001, emoji("success"))}
        assert {item["message_id"] for item in transport.wire} == {1001}
    finally:
        await feedback.aclose()
