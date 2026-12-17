"""A privileged tool result must not become an unscoped durable memory."""

import json

import pytest

from plugins.llm_chat.core.model_audit import sanitize_model_request, sanitize_model_response
from plugins.llm_chat.core.tool_trace import ToolTraceRecorder
from plugins.llm_chat.core.tool_trace_policy import DeliverySnapshot


@pytest.mark.parametrize("name", ["search_group_knowledge", "read_message_file", "workspace_submit", "workspace_publish"])
def test_private_tool_bodies_leave_the_model_and_tool_audit(name):
    query = "private-query-4791"
    result = "private-result-3251"
    call = {"id": "call-1", "type": "function", "function": {"name": name, "arguments": json.dumps({"body": query})}}
    request = sanitize_model_request([
        {"role": "assistant", "tool_calls": [call]},
        {"role": "tool", "tool_call_id": "call-1", "content": result},
        {"role": "user", "content": "ordinary request"},
    ])
    response = sanitize_model_response({"choices": [{"message": {"tool_calls": [call]}}]})
    assert "ordinary request" in json.dumps(request)
    assert query not in json.dumps(request) + json.dumps(response)
    assert result not in json.dumps(request)
    assert request["capture_status"] == "redacted"

    trace = ToolTraceRecorder()
    pending = trace.start(name, {"body": query})
    trace.finish_success(pending, {"output": result}, before=DeliverySnapshot(), after=DeliverySnapshot())
    assert query not in repr(trace.events)
    assert result not in repr(trace.events)
