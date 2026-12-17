"""Consumer-visible validation repair through native Agent execution and receipts."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from satori import Quote
from arclet.entari import MessageChain
from arclet.entari.const import ITEM_SESSION
from arclet.letoderea import Contexts
from native_chat_helpers import install_provider, native_tools, response, tool_call

from scripts.probe_send_msg import run_probe
from plugins.llm_chat.core.delivery import DeliveryState, DeliveryLimits
from plugins.llm_chat.core.tool_trace import ToolTraceRecorder
from plugins.llm_chat.generation import generate_chat_response
from plugins.llm_chat.group_delivery import group_delivery_scope
from plugins.llm_chat.tools.send_msg import SendMsgToolContext, register_send_msg
from plugins.llm_chat.web.policy import WebAccessLimits

pytest_plugins = ["native_chat_helpers"]

_SECRET = "UNTRUSTED_VALUE_OR_KEY_NEVER_REPRODUCED"


def test_native_missing_tag_repair_resumes_without_regenerating_or_replaying(tmp_path: Path) -> None:
    assert run_probe(tmp_path) == {
        "native_send_msg_probe": True,
        "native_tool_pause_resumes": 3,
        "actionable_missing_tag_rejection": True,
        "pre_send_rejection_has_no_reservation": True,
        "prepared_resources": 1,
        "ordered_attributed_native_chain": True,
        "confirmed_native_receipts": 1,
        "media_confirmations": 1,
        "unknown_outcome_not_replayed": True,
    }


async def _rejected_call(native_transport, monkeypatch, segments):
    session = native_transport.session()
    state, trace = DeliveryState(), ToolTraceRecorder()
    requests = install_provider(monkeypatch, [
        response(calls=[tool_call("send_msg", {"segments": segments}, "invalid-native-send")]),
        response("The invalid call was rejected before sending."),
    ])

    async def no_resolution(_session, _reference):
        raise AssertionError("Invalid segments must be rejected before participant resolution")

    async with native_tools() as dispatcher:
        register_send_msg(dispatcher, SendMsgToolContext(no_resolution))
        await generate_chat_response(
            [{"role": "user", "content": "Validate this unsent message."}],
            system="Do not send invalid input.", model="test-model", channel_id=session.channel.id,
            ctx=Contexts({ITEM_SESSION: session}), web_limits=WebAccessLimits(0, 0, 0),
            delivery_state=state, tool_trace=trace,
        )
    assert len(requests) == 2
    result = next(item for item in requests[1]["messages"] if item["role"] == "tool")
    assistant = next(item for item in requests[1]["messages"] if item.get("tool_calls"))
    assert result["tool_call_id"] == assistant["tool_calls"][0]["id"]
    return json.loads(result["content"]), state, trace


@pytest.mark.parametrize(
    ("segments", "diagnostic"),
    [
        ([{"text": _SECRET}], "segments[0].type: missing required type tag"),
        ([{"type": _SECRET, "text": _SECRET}], "segments[0].type: unsupported type tag"),
        ([{"type": "text", "text": "Hello", _SECRET: _SECRET}], "segments[0]: extra fields are not allowed"),
        ([{"type": "text", "text": {_SECRET: _SECRET}}], "segments[0].text: must be a string"),
        ([{"type": "style", "style": _SECRET, "text": _SECRET}], "segments[0].style: unsupported value"),
        ([{"type": "mention", "target": _SECRET}], "segments[0].target: invalid reference or identifier format"),
        ([{"text": _SECRET}] * 20, "segments[0].type: missing required type tag"),
    ],
)
async def test_native_validation_errors_expose_only_bounded_schema_paths(native_transport, monkeypatch, segments, diagnostic):
    result, state, trace = await _rejected_call(native_transport, monkeypatch, segments)
    assert result["ok"] is False
    assert diagnostic in result["error"]
    assert _SECRET not in result["error"]
    assert all(marker not in result["error"] for marker in ("input_value", "input_type", "ctx=", "segments[6]"))
    assert len(result["error"]) < 1000
    assert [(event.status, event.effect) for event in trace.events] == [("rejected", "none")]
    assert native_transport.network.wire == native_transport.network.receipts == []
    assert state.text_messages == state.media_messages == state.text_chars == state.delivery_attempts == 0


async def test_native_send_delivers_multiline_prose_in_separate_messages(native_transport, monkeypatch):
    session = native_transport.session()
    state = DeliveryState(limits=DeliveryLimits(0, 0, 0))

    async def no_resolution(_session, _reference):
        raise AssertionError("A text-only message must not resolve a mention")

    install_provider(monkeypatch, [
        response(calls=[tool_call("send_msg", {"segments": [
            {"type": "text", "text": "A first paragraph."},
            {"type": "break"},
            {"type": "text", "text": "A second paragraph."},
        ]}, "multiline-native-send")]),
        response("[END_OF_RESPONSE]"),
    ])

    async with native_tools() as dispatcher:
        register_send_msg(dispatcher, SendMsgToolContext(no_resolution))
        await generate_chat_response(
            [{"role": "user", "content": "Send these two conversational beats."}],
            system="Use the supplied wording.", model="test-model", channel_id=session.channel.id,
            ctx=Contexts({ITEM_SESSION: session}), web_limits=WebAccessLimits(0, 0, 0), delivery_state=state,
        )

    wire = native_transport.network.wire
    assert len(wire) == len(native_transport.network.receipts) == 2
    assert [MessageChain.of(item["content"]).extract_plain_text() for item in wire] == [
        "A first paragraph.", "A second paragraph.",
    ]
    assert state.delivered_texts == ["A first paragraph.", "A second paragraph."]


@pytest.mark.parametrize("reference", ["message_" + "a" * 32, "raw-platform-id", "", None])
async def test_ordinary_native_send_rejects_explicit_quote_then_accepts_new_call(
    native_transport, monkeypatch, reference,
):
    session = native_transport.session()
    state, trace = DeliveryState(), ToolTraceRecorder()
    segments = [{"type": "text", "text": "One normal reply."}]

    async def no_resolution(_session, _reference):
        raise AssertionError("A text-only send must not resolve a mention")

    before_retry = []

    def after_rejection(_payload):
        before_retry.append((len(native_transport.network.wire), state.delivery_attempts, state.text_messages,
                             state.media_messages, state.text_chars))
        return response(calls=[tool_call("send_msg", {"segments": segments}, "default-attribution")])

    requests = install_provider(monkeypatch, [
        response(calls=[tool_call("send_msg", {"segments": segments, "reply_to_ref": reference}, "unavailable-quote")]),
        after_rejection,
        response("[END_OF_RESPONSE]"),
    ])
    async with native_tools() as dispatcher:
        register_send_msg(dispatcher, SendMsgToolContext(no_resolution))
        with group_delivery_scope(session):
            await generate_chat_response(
                [{"role": "user", "content": "Reply to this message."}],
                system="Use normal delivery attribution.", model="test-model", channel_id=session.channel.id,
                ctx=Contexts({ITEM_SESSION: session}), web_limits=WebAccessLimits(0, 0, 0),
                delivery_state=state, tool_trace=trace,
            )

    assert len(requests) == 3
    assert before_retry == [(0, 0, 0, 0, 0)]
    messages = requests[1]["messages"]
    calls = next(message["tool_calls"] for message in messages if message.get("tool_calls"))
    tool = next(message for message in messages if message.get("tool_call_id") == calls[0]["id"])
    result = json.loads(tool["content"])
    assert result["ok"] is False
    if reference:
        assert reference not in tool["content"]
    assert [(event.status, event.effect) for event in trace.events] == [("rejected", "none"), ("succeeded", "confirmed")]
    assert len(native_transport.network.wire) == len(native_transport.network.receipts) == 1
    assert state.delivery_attempts == state.confirmed_deliveries == state.text_messages == 1
    chain = MessageChain.of(native_transport.network.wire[0]["content"])
    assert [item.id for item in chain.get(Quote)] == [session.event.message.id]
    assert chain.extract_plain_text() == "One normal reply."
