"""Native finish_turn is the sole atomic continuation/engagement control."""
from __future__ import annotations
import asyncio
import json
import pytest
from arclet.entari.const import ITEM_SESSION
from arclet.letoderea import Contexts
from companion_helpers import config, install_provider, native_tools, response, tool_call
from plugins.llm_chat.companion.dialogue_control import dialogue_control_scope, current_dialogue_control
from plugins.llm_chat.companion.participants import CompanionParticipantRegistry, companion_participants_scope
from plugins.llm_chat.core.agent_trace import AgentTurnRecorder
from plugins.llm_chat.core.delivery import DeliveryRejected, DeliveryState, llm_chat_delivery_scope
from plugins.llm_chat.core.tool_trace import ToolTraceRecorder
from plugins.llm_chat.generation import generate_chat_response
from plugins.llm_chat.identity import ChatIdentity
from plugins.llm_chat.tools.finish_turn import finish_turn, register_finish_turn
from plugins.llm_chat.tools.send_msg import SendMsgToolContext, register_send_msg
from plugins.llm_chat.web.policy import WebAccessLimits
from utils.turn_resolution_core import TurnResolution, turn_resolution_scope
from utils.companion_core.dialogue import DialogueDecision
from plugins.llm_chat.core.user_turns import derive_speaker_id

pytest_plugins = ["companion_helpers"]

async def unexpected_mention(_session, _reference):
    raise AssertionError("This text-only case must not resolve a mention")



async def generate(session, state, trace, resolution):
    return await generate_chat_response(
        [{"role": "user", "content": "Continue the actual conversation."}], system="Be concise and truthful.",
        model="test-model", channel_id=session.channel.id, ctx=Contexts({ITEM_SESSION: session}),
        native_session=session, web_limits=WebAccessLimits(0, 0, 0), delivery_state=state,
        tool_trace=trace, resolution=resolution,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("continuation", ["listen", "end"])
async def test_native_confirmed_send_then_finish_commits_control(native_transport, monkeypatch, continuation):
    state, trace, resolution = DeliveryState(), ToolTraceRecorder(), TurnResolution()

    def after_rejection(payload):
        assistant = next(item for item in payload["messages"] if item.get("tool_calls"))
        call = next(call for call in assistant["tool_calls"] if call["function"]["name"] == "finish_turn")
        result = next(
            item for item in payload["messages"] if item["role"] == "tool" and item["tool_call_id"] == call["id"]
        )
        assert json.loads(result["content"])["ok"] is False
        assert "unissued-speaker" not in result["content"]
        assert not resolution.explicit
        assert current_dialogue_control().decision.action == "listen"
        assert not current_dialogue_control().engaged_speakers
        return response(calls=[tool_call("finish_turn", {"outcome": "delivered", "continuation": continuation}, "finish")])

    requests = install_provider(monkeypatch, [
        response(calls=[
            tool_call("send_msg", {"segments": [{"type": "text", "text": "A real reply."}]}, "send"),
            tool_call(
                "finish_turn",
                {"outcome": "delivered", "continuation": "end", "engaged_speakers": ["unissued-speaker"]},
                "unavailable-engagement",
            ),
        ]),
        after_rejection,
    ])
    async with native_tools() as dispatcher:
        register_send_msg(dispatcher, SendMsgToolContext(resolve_participant=unexpected_mention))
        register_finish_turn(dispatcher)
        with dialogue_control_scope() as control:
            await generate(native_transport.session(), state, trace, resolution)
            assert control.decision == DialogueDecision(continuation)
    assert state.delivery_attempts == state.confirmed_deliveries == 1
    assert len(native_transport.network.wire) == len(native_transport.network.receipts) == 1
    assert resolution.outcome == "delivered"
    assert len(requests) == 2
    declaration = next(item["function"] for item in requests[0]["tools"] if item["function"]["name"] == "finish_turn")
    assert set(declaration["parameters"]["properties"]) == {"outcome", "reason", "reply", "continuation"}
    assert [(event.tool_name, event.status, event.effect) for event in trace.events] == [
        ("send_msg", "succeeded", "confirmed"),
        ("finish_turn", "rejected", "none"),
        ("finish_turn", "succeeded", "none"),
    ]


@pytest.mark.asyncio
async def test_failed_native_finish_does_not_stage_listen_or_end(native_transport, monkeypatch):
    state, trace, resolution = DeliveryState(), ToolTraceRecorder(), TurnResolution()
    def after_failure(_payload):
        assert current_dialogue_control().decision.action == "listen"
        assert current_dialogue_control().engaged_speakers == ()
        assert not resolution.explicit
        return response(calls=[tool_call("finish_turn", {"outcome": "silent"}, "safe-silence")])
    requests = install_provider(monkeypatch, [
        response(calls=[tool_call("finish_turn", {"outcome": "delivered", "continuation": "end"}, "invalid")]),
        after_failure,
    ])
    async with native_tools() as dispatcher:
        register_finish_turn(dispatcher)
        with dialogue_control_scope() as control:
            await generate(native_transport.session(), state, trace, resolution)
            assert control.decision.action == "end"
            assert control.engaged_speakers == ()
    assert len(requests) == 2
    assert trace.events[0].status in {"failed", "rejected"}
    assert resolution.outcome == "silent"
    assert not native_transport.network.wire


@pytest.mark.asyncio
@pytest.mark.parametrize("arguments", [
    {"outcome": "delivered", "continuation": "end"},
    {"outcome": "silent", "continuation": "listen"},
    {"outcome": "silent", "engaged_speakers": ["forged"]},
    {"outcome": "delivered", "reply": "replacement"},
    {"outcome": "declined", "reply": ""},
])
async def test_validation_failure_is_atomic(arguments):
    state, resolution = DeliveryState(), TurnResolution()
    with dialogue_control_scope() as control, llm_chat_delivery_scope(state), turn_resolution_scope(resolution):
        before = control.decision
        with pytest.raises(DeliveryRejected):
            await finish_turn(**arguments)
        assert control.decision == before
        assert control.engaged_speakers == ()
        assert not resolution.explicit


@pytest.mark.asyncio
async def test_engagement_requires_actual_applied_author_and_confirmed_delivery(companion_db, native_transport):
    alice, bob = native_transport.session(), native_transport.session(user="platform-bob", message="bob")
    registry = CompanionParticipantRegistry(config(), alice, ChatIdentity("alice", "Same", "alice-ref"))
    registry.bind_scope("scope-one")
    await registry.register_input(alice, ChatIdentity("alice", "Same", "alice-ref"), own_text="Alice", directed=False)
    await registry.register_input(bob, ChatIdentity("bob", "Same", "bob-ref"), own_text="Bob", directed=False)
    recorder = AgentTurnRecorder()
    registry.record_input(recorder, alice, '{"content":"Alice"}')
    state = DeliveryState(delivery_attempts=1, confirmed_deliveries=1)
    resolution = TurnResolution()
    alice_id = derive_speaker_id("scope-one", "alice")
    bob_id = derive_speaker_id("scope-one", "bob")
    with companion_participants_scope(registry), dialogue_control_scope() as control, \
            llm_chat_delivery_scope(state), turn_resolution_scope(resolution):
        for invalid in ([bob_id], [alice_id, "quoted-only"], [alice_id, alice_id]):
            with pytest.raises(DeliveryRejected):
                await finish_turn("delivered", engaged_speakers=invalid)
            assert registry.engaged_members() == ()
            assert not resolution.explicit
        state.delivery_attempts = 2
        with pytest.raises(DeliveryRejected):
            await finish_turn("delivered", engaged_speakers=[alice_id])
        assert not control.engaged_speakers
        state.delivery_attempts = 1
        await finish_turn("delivered", continuation="listen", engaged_speakers=[alice_id])
        assert registry.engaged_members() == ((alice, registry.root_identity),)
        assert control.engaged_speakers == (alice_id,)
        assert resolution.outcome == "delivered"


@pytest.mark.asyncio
async def test_closed_control_fences_inherited_child_context():
    release = asyncio.Event()
    async def late(control):
        await release.wait()
        with pytest.raises(ValueError, match="no longer live"):
            control.validate("listen", [])
        assert current_dialogue_control() is None
    with dialogue_control_scope() as control:
        child = asyncio.create_task(late(control))
    release.set()
    await child


@pytest.mark.asyncio
async def test_source_validation_failure_does_not_seal_input_or_stage_engagement():
    from plugins.llm_chat.core.media_delivery import MediaIntent, media_intent_scope
    from plugins.llm_chat.steering import SteeringState, steering_scope
    from types import SimpleNamespace
    session = SimpleNamespace(account=SimpleNamespace(platform="test", self_id="bot"),
        channel=SimpleNamespace(id="group"), user=SimpleNamespace(id="alice"), event=SimpleNamespace(message=None))
    steering = SteeringState(session, Contexts())
    state = DeliveryState(delivery_attempts=1, confirmed_deliveries=1)
    resolution = TurnResolution()
    with steering_scope(steering), dialogue_control_scope() as control, llm_chat_delivery_scope(state), \
            turn_resolution_scope(resolution), media_intent_scope(MediaIntent(requires_source_edit=True)):
        with pytest.raises(DeliveryRejected, match="provenance"):
            await finish_turn("delivered", continuation="end")
        assert not steering.input_sealed
        assert control.decision.action == "listen"
        assert control.engaged_speakers == ()
        assert not resolution.explicit
    await steering.aclose()
