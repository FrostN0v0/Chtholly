"""Consumer-visible validation repair through native external execution and receipts."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from agno.run.agent import RunOutput
from arclet.letoderea import Contexts
from companion_helpers import native_tools
from arclet.entari.const import ITEM_SESSION
from agno.models.response import ToolExecution
from agno.run.requirement import RunRequirement
import entari_plugin_llm.service as llm_service

from scripts.probe_send_msg import run_probe
from plugins.llm_chat.core.delivery import DeliveryState, llm_chat_delivery_scope
from plugins.llm_chat.prepared_media import prepared_media_scope
from plugins.llm_chat.tools.send_msg import SendMsgToolContext, register_send_msg
from plugins.llm_chat.core.tool_trace import ToolTraceRecorder, llm_chat_tool_trace_scope
from plugins.llm_chat.runtime_context import llm_chat_context_scope

pytest_plugins = ["companion_helpers"]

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
async def test_native_validation_errors_expose_only_bounded_schema_paths(native_transport, segments, diagnostic):
    session = native_transport.session()
    state, trace = DeliveryState(), ToolTraceRecorder()
    context = Contexts({ITEM_SESSION: session})

    async def no_resolution(_session, _reference):
        raise AssertionError("Invalid segments must be rejected before participant resolution")

    requirement = RunRequirement(
        ToolExecution(
            tool_name="send_msg",
            tool_args={"segments": segments},
            tool_call_id="invalid-native-send",
            external_execution_required=True,
        )
    )
    async with native_tools() as dispatcher:
        register_send_msg(dispatcher, SendMsgToolContext(no_resolution))
        with (
            llm_chat_delivery_scope(state),
            llm_chat_tool_trace_scope(trace),
            llm_chat_context_scope(context),
        ):
            async with prepared_media_scope():
                await llm_service.run_llm_tools(RunOutput(requirements=[requirement]), session=session, ctx=context)
    result = json.loads(requirement.external_execution_result)
    assert result["ok"] is False
    assert diagnostic in result["error"]
    assert _SECRET not in result["error"]
    assert all(marker not in result["error"] for marker in ("input_value", "input_type", "ctx=", "segments[6]"))
    assert len(result["error"]) < 1000
    assert [(event.status, event.effect) for event in trace.events] == [("rejected", "none")]
    assert native_transport.network.wire == native_transport.network.receipts == []
    assert state.text_messages == state.media_messages == state.text_chars == state.delivery_attempts == 0


async def test_native_explicit_tags_do_not_bypass_packed_prose_validation(native_transport):
    session = native_transport.session()
    state, trace = DeliveryState(), ToolTraceRecorder()
    context = Contexts({ITEM_SESSION: session})

    async def no_resolution(_session, _reference):
        raise AssertionError("Packed prose must be rejected before participant resolution")

    requirement = RunRequirement(
        ToolExecution(
            tool_name="send_msg",
            tool_args={
                "segments": [
                    {"type": "text", "text": "A separate opening reaction."},
                    {"type": "break"},
                    {"type": "text", "text": "An unrelated follow-up paragraph."},
                ]
            },
            tool_call_id="tagged-but-packed",
            external_execution_required=True,
        )
    )
    async with native_tools() as dispatcher:
        register_send_msg(dispatcher, SendMsgToolContext(no_resolution))
        with llm_chat_delivery_scope(state), llm_chat_tool_trace_scope(trace), llm_chat_context_scope(context):
            async with prepared_media_scope():
                await llm_service.run_llm_tools(RunOutput(requirements=[requirement]), session=session, ctx=context)
    result = json.loads(requirement.external_execution_result)
    assert result["ok"] is False
    assert "multiple ordinary prose paragraphs or lines" in result["error"]
    assert native_transport.network.wire == []
    assert state.delivery_attempts == state.text_messages == state.media_messages == 0
