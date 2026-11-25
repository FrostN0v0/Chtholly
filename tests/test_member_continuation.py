"""Native finish_turn commits member continuation only after terminal validation."""

from __future__ import annotations

import asyncio
import json

import pytest
from arclet.entari.const import ITEM_SESSION
from arclet.letoderea import Contexts

from native_chat_helpers import install_provider, native_tools, response, tool_call
from plugins.llm_chat.agent_context import AgentAccessContext, agent_access_scope
from plugins.llm_chat.core.delivery import DeliveryRejected, DeliveryState, llm_chat_delivery_scope
from plugins.llm_chat.core.media_delivery import MediaIntent, media_intent_scope
from plugins.llm_chat.core.tool_trace import ToolTraceRecorder
from plugins.llm_chat.generation import generate_chat_response
from plugins.llm_chat.member_continuation import current_dialogue_control, dialogue_control_scope
from plugins.llm_chat.steering import SteeringState, steering_scope
from plugins.llm_chat.tool_authorization import tool_is_authorized
from plugins.llm_chat.tools.finish_turn import finish_turn, register_finish_turn
from plugins.llm_chat.tools.send_msg import SendMsgToolContext, register_send_msg
from plugins.llm_chat.web.policy import WebAccessLimits
from utils.turn_resolution_core import TurnResolution, turn_resolution_scope

pytest_plugins = ["native_chat_helpers"]
pytestmark = pytest.mark.asyncio


async def unexpected_mention(_session, _reference):
    raise AssertionError("This text-only case must not resolve a mention")


async def generate(session, state, trace, resolution, *, access=None):
    return await generate_chat_response(
        [{"role": "user", "content": "Complete the current task."}], system="Be concise and truthful.",
        model="test-model", channel_id=session.channel.id, ctx=Contexts({ITEM_SESSION: session}),
        native_session=session, web_limits=WebAccessLimits(0, 0, 0), delivery_state=state,
        tool_trace=trace, resolution=resolution, agent_access=access,
    )


def finish_fields(request):
    declaration = next(item["function"] for item in request["tools"] if item["function"]["name"] == "finish_turn")
    return set(declaration["parameters"]["properties"])


@pytest.mark.parametrize("continuation", [None, "listen", "end"])
async def test_confirmed_send_and_native_finish_commit_continuation(native_transport, monkeypatch, continuation):
    state, trace, resolution = DeliveryState(), ToolTraceRecorder(), TurnResolution()
    arguments = {"outcome": "delivered"}
    if continuation is not None:
        arguments["continuation"] = continuation
    before_commit = []

    def after_rejection(_payload):
        before_commit.append((resolution.explicit, current_dialogue_control().continuation))
        return response(calls=[tool_call("finish_turn", arguments, "finish")])

    requests = install_provider(monkeypatch, [
        response(calls=[
            tool_call("send_msg", {"segments": [{"type": "text", "text": "A real reply."}]}, "send"),
            tool_call(
                "finish_turn", {"outcome": "delivered", "continuation": "end", "reply": "Invalid replacement"},
                "invalid-finish",
            ),
        ]),
        after_rejection,
    ])
    async with native_tools() as dispatcher:
        register_send_msg(dispatcher, SendMsgToolContext(resolve_participant=unexpected_mention))
        register_finish_turn(dispatcher)
        with dialogue_control_scope() as control:
            await generate(native_transport.session(), state, trace, resolution)
            assert control.continuation == (continuation or "listen")
    assert state.delivery_attempts == state.confirmed_deliveries == 1
    assert len(native_transport.network.wire) == len(native_transport.network.receipts) == 1
    assert resolution.outcome == "delivered"
    assert len(requests) == 2
    assert finish_fields(requests[0]) == {"outcome", "reason", "reply", "continuation"}
    assert before_commit == [(False, "listen")]
    messages = requests[1]["messages"]
    calls = next(message["tool_calls"] for message in messages if message.get("tool_calls"))
    rejected_id = next(call["id"] for call in calls if call["function"]["name"] == "finish_turn")
    result = next(message for message in messages if message.get("tool_call_id") == rejected_id)
    assert json.loads(result["content"])["ok"] is False
    assert trace.events[0].effect == "confirmed"
    assert trace.events[1].status in {"failed", "rejected"}
    assert trace.events[1].effect == "none"
    assert trace.events[2].status == "succeeded"


async def test_failed_native_finish_does_not_change_continuation(native_transport, monkeypatch):
    state, trace, resolution = DeliveryState(), ToolTraceRecorder(), TurnResolution()

    def after_failure(_payload):
        assert current_dialogue_control().continuation == "listen"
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
            assert control.continuation == "end"
    assert len(requests) == 2
    assert trace.events[0].status in {"failed", "rejected"}
    assert resolution.outcome == "silent"
    assert not native_transport.network.wire


@pytest.mark.parametrize("trigger_kind", ["message", "scheduled"])
async def test_native_finish_without_member_control(native_transport, monkeypatch, trigger_kind):
    state, trace, resolution = DeliveryState(), ToolTraceRecorder(), TurnResolution()
    access = AgentAccessContext(
        1, 2, 3, "member", trigger_kind=trigger_kind,
        reminder_task_ref="reminder-task" if trigger_kind == "scheduled" else None,
    )
    requests = install_provider(monkeypatch, [response(calls=[
        tool_call("send_msg", {"segments": [{"type": "text", "text": "Done."}]}, "send"),
        tool_call("finish_turn", {"outcome": "delivered"}, "finish"),
    ])])
    async with native_tools() as dispatcher:
        register_send_msg(dispatcher, SendMsgToolContext(resolve_participant=unexpected_mention))
        register_finish_turn(dispatcher)
        await generate(native_transport.session(), state, trace, resolution, access=access)
    assert finish_fields(requests[0]) == {"outcome", "reason", "reply"}
    assert resolution.outcome == "delivered"
    assert state.confirmed_deliveries == 1


@pytest.mark.parametrize("trigger_kind", ["autonomous", "unrecognized"])
async def test_unknown_origin_cannot_borrow_message_or_reminder_tools(trigger_kind):
    access = AgentAccessContext(
        1, 2, 3, "member", trigger_kind=trigger_kind, raw_user_text="actual-looking input",
        capability_names=frozenset({"reminder", "send_msg"}), is_operator=True,
    )
    with agent_access_scope(access):
        assert not any(tool_is_authorized(name) for name in ("reminder", "send_msg", "finish_turn", "ask", "call_plugin"))


@pytest.mark.parametrize("arguments", [
    {"outcome": "delivered", "continuation": "end"},
    {"outcome": "silent", "continuation": "listen"},
    {"outcome": "silent", "continuation": "invalid"},
    {"outcome": "delivered", "reply": "replacement"},
    {"outcome": "declined", "reply": ""},
])
async def test_validation_failure_is_atomic(arguments):
    state, resolution = DeliveryState(), TurnResolution()
    with dialogue_control_scope() as control, llm_chat_delivery_scope(state), turn_resolution_scope(resolution):
        with pytest.raises(DeliveryRejected):
            await finish_turn(**arguments)
        assert control.continuation == "listen"
        assert not resolution.explicit


async def test_closed_control_fences_inherited_child_context():
    release = asyncio.Event()

    async def late(control):
        await release.wait()
        with pytest.raises(ValueError, match="no longer live"):
            control.validate("listen")
        assert current_dialogue_control() is None

    with dialogue_control_scope() as control:
        child = asyncio.create_task(late(control))
    release.set()
    await child


async def test_source_validation_failure_does_not_seal_input_or_commit_continuation(native_transport):
    session = native_transport.session()
    steering = SteeringState(session, Contexts())
    state = DeliveryState(delivery_attempts=1, confirmed_deliveries=1)
    resolution = TurnResolution()
    try:
        with (
            steering_scope(steering), dialogue_control_scope() as control, llm_chat_delivery_scope(state),
            turn_resolution_scope(resolution), media_intent_scope(MediaIntent(requires_source_edit=True)),
        ):
            with pytest.raises(DeliveryRejected, match="provenance"):
                await finish_turn("delivered", continuation="end")
            assert not steering.input_sealed
            assert control.continuation == "listen"
            assert not resolution.explicit
    finally:
        await steering.aclose()
