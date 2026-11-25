"""Private audit contracts: actual request boundaries, redaction and cancellation."""

from __future__ import annotations

import json
from typing import Any
import asyncio
import base64
from datetime import datetime, timedelta

import httpx
import pytest
from agno.agent import Agent
from agno.models.openai.chat import OpenAIChat

from plugins.llm_chat.core.agent_trace import AgentTurnRecorder
from plugins.llm_chat.core.model_audit import (
    normalize_usage,
    sanitize_audit_value,
    sanitize_model_request,
    sanitize_model_response,
)
from plugins.llm_chat.model_audit_runtime import model_audit_scope
from plugins.llm_chat.provider_boundary import configure_audited_model, configure_product_model


def test_private_snapshot_preserves_text_schemas_and_reports_omissions() -> None:
    schema = {
        "type": "function",
        "function": {
            "name": "lookup",
            "parameters": {
                "type": "object",
                "properties": {"token": {"type": "string", "description": "Search token"}, "key": {"type": "string"}},
            },
        },
    }
    exact = "Keep  whitespace\n\nand Unicode 雪 exactly."
    snapshot = sanitize_model_request(
        [
            {"role": "system", "content": exact},
            {
                "role": "assistant",
                "tool_calls": [
                    {
                        "id": "call_real",
                        "function": {"name": "lookup", "arguments": '{"key":"record-a","api_key":"hidden-secret"}'},
                    }
                ],
            },
            {
                "role": "user",
                "content": [{"type": "image_url", "image_url": {"url": "data:image/png;base64,private-pixels"}}],
            },
        ],
        tools=[schema],
        parameters={
            "api_key": "hidden-secret",
            "headers": {"Authorization": "Bearer hidden-secret"},
            "max_tokens": 1024,
            "persona": {"key": "chtholly"},
        },
    )
    encoded = json.dumps(snapshot)
    assert "hidden-secret" not in encoded
    assert "private-pixels" not in encoded
    assert snapshot["messages"][0]["content"] == exact
    assert snapshot["tools"] == [schema]
    assert snapshot["parameters"]["persona"] == {"key": "chtholly"}
    assert snapshot["parameters"]["max_tokens"] == 1024
    arguments = json.loads(snapshot["messages"][1]["tool_calls"][0]["function"]["arguments"])
    assert arguments["key"] == "record-a"
    assert snapshot["capture_status"] == "redacted"
    assert any(item["path"] == "$.messages[2].content[0]" for item in snapshot["redactions"])
    response = sanitize_model_response(
        {
            "choices": [
                {
                    "message": {"content": "Public answer", "reasoning_content": "private-thought"},
                    "finish_reason": "stop",
                }
            ],
            "usage": {"prompt_tokens": 12, "completion_tokens": 4, "prompt_tokens_details": {"cached_tokens": 3}},
        }
    )
    assert response["content"] == "Public answer"
    assert "private-thought" not in json.dumps(response)
    assert response["usage"] == {
        "input_tokens": 12,
        "output_tokens": 4,
        "total_tokens": 16,
        "cached_input_tokens": 3,
        "reasoning_tokens": None,
    }
    assert normalize_usage(None)["total_tokens"] is None
    overflow = sanitize_audit_value("x" * 2_000_001)
    assert overflow["capture_status"] == "overflow"
    assert overflow["data"] == {"omitted": "size_limit", "size": 2_000_001}


@pytest.mark.asyncio
async def test_real_agno_tool_loop_records_each_http_request_without_sdk_duplicates() -> None:
    recorder = AgentTurnRecorder()
    recorder.next_attempt()
    committed = []

    async def persist(events):
        committed.extend(events)

    recorder.sink = persist
    observed = []
    tool_runs = []

    async def lookup(key: str) -> str:
        """Look up the value for a record key."""
        tool_runs.append(key)
        return "result-for-" + key

    async def provider(request: httpx.Request) -> httpx.Response:
        observed.append(json.loads(request.content))
        # The operator can already see the request while its HTTP call runs.
        assert committed[-1].event_type == "model_request"
        first = len(observed) == 1
        message: dict[str, Any] = {"role": "assistant", "content": None if first else "Found result-for-record-a"}
        if first:
            message["tool_calls"] = [
                {
                    "id": "call_actual_1",
                    "type": "function",
                    "function": {"name": "lookup", "arguments": '{"key":"record-a"}'},
                }
            ]
        return httpx.Response(
            200,
            json={
                "id": f"chatcmpl-{len(observed)}",
                "object": "chat.completion",
                "created": 1,
                "model": "test-model",
                "choices": [{"index": 0, "message": message, "finish_reason": "tool_calls" if first else "stop"}],
                "usage": {
                    "prompt_tokens": 10 * len(observed),
                    "completion_tokens": 2,
                    "total_tokens": 10 * len(observed) + 2,
                },
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(provider)) as http:
        model = OpenAIChat(
            id="test-model", api_key="test-only-key", base_url="https://provider.invalid/v1", max_retries=0
        )
        configure_audited_model(model, http_client=http)
        try:
            with model_audit_scope(recorder):
                result = await Agent(model=model, tools=[lookup]).arun("Look up record-a")
        finally:
            await model.http_client.aclose()
    assert result.content == "Found result-for-record-a"
    assert tool_runs == ["record-a"]
    requests = [event for event in recorder.events if event.event_type == "model_request"]
    responses = [event for event in recorder.events if event.event_type == "model_response"]
    assert len(requests) == len(responses) == 2
    assert len({event.payload["request_id"] for event in requests}) == 2
    assert [event.payload["request_id"] for event in requests] == [event.payload["request_id"] for event in responses]
    assert requests[0].payload["tools"][0]["function"]["name"] == "lookup"
    assert any(
        message["role"] == "tool" and message["tool_call_id"] == "call_actual_1"
        for message in requests[1].payload["messages"]
    )
    assert [event.payload["usage"]["input_tokens"] for event in responses] == [10, 20]
    assert all(event.payload["capture_boundary"] == "http" for event in requests)
    assert all(not event.model_visible for event in recorder.events)
    assert [event.sequence for event in committed] == [1, 2, 3, 4]


@pytest.mark.asyncio
async def test_http_retry_failure_and_cancelled_request_each_remain_paired() -> None:
    recorder = AgentTurnRecorder()
    recorder.next_attempt()
    started = asyncio.Event()
    count = 0

    async def provider(request):
        nonlocal count
        count += 1
        if count == 1:
            return httpx.Response(503, json={"error": {"message": "temporary error; api_key=hidden-secret"}})
        started.set()
        await asyncio.Event().wait()

    async with httpx.AsyncClient(transport=httpx.MockTransport(provider)) as client:
        model = OpenAIChat(
            id="test", api_key="test-only-key", base_url="https://provider.invalid/v1", max_retries=1
        )
        configure_audited_model(model, http_client=client)
        try:
            with model_audit_scope(recorder):
                task = asyncio.create_task(Agent(model=model).arun("hello"))
                await started.wait()
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
        finally:
            await model.http_client.aclose()
    requests = [event for event in recorder.events if event.event_type == "model_request"]
    responses = [event for event in recorder.events if event.event_type == "model_response"]
    assert [event.status for event in responses] == ["failed", "cancelled"]
    assert [event.payload["request_id"] for event in requests] == [event.payload["request_id"] for event in responses]
    assert requests[0].payload["completion_id"] == requests[1].payload["completion_id"]
    assert "hidden-secret" not in json.dumps([event.payload for event in recorder.events])


@pytest.mark.asyncio
async def test_incremental_flush_freezes_sequence_while_tools_finish() -> None:
    recorder = AgentTurnRecorder()
    entered = asyncio.Event()
    release = asyncio.Event()
    committed = []

    async def persist(events):
        entered.set()
        await release.wait()
        committed.extend(events)

    recorder.sink = persist
    now = datetime.utcnow()
    recorder.append("model_request", created_at=now)
    flushing = asyncio.create_task(recorder.flush())
    await entered.wait()
    recorder.append("tool_result", created_at=now - timedelta(seconds=1))
    recorder._resequence_chronologically()
    release.set()
    await flushing
    await recorder.flush()
    assert [(event.sequence, event.event_type) for event in committed] == [(1, "model_request"), (2, "tool_result")]
    assert recorder.pending_events() == ()


@pytest.mark.asyncio
async def test_upstream_litellm_raw_images_are_prepared_without_global_client_changes() -> None:
    import litellm
    from agno.models.litellm import LiteLLM
    from native_chat_helpers import product_tool_scope
    from entari_plugin_llm.response import GenericResponse
    from plugins.llm_chat.core.tool_trace import ToolTraceRecorder
    from plugins.llm_chat.native_image_delivery import (
        capture_native_images_scope,
        native_image_delivery_scope,
    )

    pixels = base64.b64decode(
        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+jZioAAAAASUVORK5CYII="
    )
    data_url = "data:image/png;base64," + base64.b64encode(pixels).decode()
    calls = []
    prepared = []

    class Client:
        async def acompletion(self, **parameters):
            calls.append(parameters)
            return litellm.ModelResponse(
                model="fallback-model",
                choices=[{
                    "index": 0,
                    "message": {
                        "role": "assistant", "content": "Prepared, not sent.",
                        "images": [{"index": 0, "type": "image_url", "image_url": {"url": data_url}}],
                    },
                    "finish_reason": "stop",
                }],
                usage={"prompt_tokens": 3, "completion_tokens": 4, "total_tokens": 7},
            )

    async def prepare(batch):
        prepared.extend(batch.images)
        return True

    client = Client()
    observed = LiteLLM(id="fallback-model", api_key="hidden-fallback-secret", client=client)
    unrelated = LiteLLM(id="fallback-model", api_key="hidden-fallback-secret", client=client)
    configure_product_model(observed)
    recorder = AgentTurnRecorder()
    with (
        model_audit_scope(recorder),
        product_tool_scope(ToolTraceRecorder()),
        native_image_delivery_scope(prepare),
        capture_native_images_scope() as capture,
    ):
        result = await Agent(model=observed).arun("Prepare a picture without sending it.")
        assert result.content == "Prepared, not sent."
        assert prepared == []
        # The same public client used elsewhere is not globally intercepted.
        await Agent(model=unrelated).arun("An unrelated plugin call.")
        await capture.complete(GenericResponse.from_run_output(result))
    assert len(calls) == 2
    assert [image.content for image in prepared] == [pixels]
    requests = [event for event in recorder.events if event.event_type == "model_request"]
    responses = [event for event in recorder.events if event.event_type == "model_response"]
    assert len(requests) == len(responses) == 1
    assert requests[0].payload["capture_boundary"] == "sdk_call"
    assert responses[0].payload["usage"]["total_tokens"] == 7
    assert "http_status" not in responses[0].payload
    encoded = json.dumps([event.payload for event in recorder.events])
    assert "hidden-fallback-secret" not in encoded
    assert data_url not in encoded


@pytest.mark.asyncio
async def test_anthropic_sdk_http_fork_preserves_per_request_audit_and_delegate_ownership() -> None:
    from agno.models.anthropic import Claude
    from agno.utils.models.claude import sdk_http_client_type
    from utils.llm_model_core.provider import provider_clients_scope
    import httpx2

    requests = []

    async def receive(request):
        requests.append(json.loads(await request.aread()))
        return httpx2.Response(200, json={
            "id": "msg-audit", "type": "message", "role": "assistant", "model": "claude-audit",
            "content": [{"type": "text", "text": "Observed native Anthropic response."}],
            "stop_reason": "end_turn", "stop_sequence": None,
            "usage": {"input_tokens": 2, "output_tokens": 3},
        })

    recorder = AgentTurnRecorder()
    async with sdk_http_client_type(is_async=True)(transport=httpx2.MockTransport(receive)) as transport:
        async with provider_clients_scope():
            model = Claude(
                id="claude-audit", api_key="hidden-native-secret",
                client_params={"base_url": "https://anthropic.invalid", "max_retries": 0},
            )
            configure_audited_model(model, http_client=transport)
            with model_audit_scope(recorder):
                result = await Agent(model=model).arun("Give a short answer.")
            assert result.content == "Observed native Anthropic response."
        assert model.http_client.is_closed
        assert not transport.is_closed
    assert len(requests) == 1
    request_event, response_event = recorder.events
    assert request_event.payload["capture_boundary"] == "http"
    assert response_event.payload["http_status"] == 200
    assert response_event.payload["usage"]["total_tokens"] == 5
    assert "hidden-native-secret" not in json.dumps([event.payload for event in recorder.events])


@pytest.mark.asyncio
async def test_google_steering_updates_cached_sdk_timeout_and_disables_request_retry(monkeypatch) -> None:
    from agno.run.base import RunStatus
    from agno.models.google import Gemini
    from plugins.llm_chat import steer_model
    from utils.llm_model_core.provider import provider_clients_scope

    controls = {}
    monkeypatch.setattr(steer_model, "steer_request_parameters", lambda parameters: {**parameters, **controls})
    received = []

    async def receive(request):
        received.append(request)
        if len(received) > 1:
            return httpx.Response(503, json={"error": {"code": 503, "message": "Unavailable", "status": "UNAVAILABLE"}})
        return httpx.Response(200, json={
            "candidates": [{"content": {"role": "model", "parts": [{"text": "First request."}]}, "finishReason": "STOP"}],
            "usageMetadata": {"promptTokenCount": 1, "candidatesTokenCount": 1, "totalTokenCount": 2},
        })

    recorder = AgentTurnRecorder()
    async with httpx.AsyncClient(transport=httpx.MockTransport(receive)) as transport:
        async with provider_clients_scope():
            model = Gemini(
                id="gemini-audit", api_key="hidden-google-secret", timeout=3,
                client_params={"http_options": {
                    "base_url": "https://google.invalid", "timeout": 3000,
                    "retry_options": {"attempts": 5}, "headers": {"X-Observe": "preserved"},
                }},
            )
            configure_product_model(model, http_client=transport)
            try:
                with model_audit_scope(recorder):
                    first = await Agent(model=model).arun("First call creates the cached SDK client.")
                    assert first.content == "First request."
                    controls.update(timeout=17.0, max_retries=0)
                    failed = await Agent(model=model).arun("Do not retry after the media timeout upgrade.")
                    assert failed.status is RunStatus.error
                    assert "Unavailable" in str(failed.content)
            finally:
                if model.client is not None:
                    await model.client.aio.aclose()
                    model.client.close()
        assert not transport.is_closed
    assert len(received) == 2
    assert received[0].extensions["timeout"]["read"] == 3.0
    assert received[1].extensions["timeout"]["read"] == 17.0
    assert received[1].headers["x-observe"] == "preserved"
    assert len([event for event in recorder.events if event.event_type == "model_request"]) == 2
    responses = [event for event in recorder.events if event.event_type == "model_response"]
    assert [event.payload["http_status"] for event in responses] == [200, 503]


def test_raw_moderation_classification_requires_explicit_metadata_and_empty_choices() -> None:
    from pydantic import BaseModel
    from utils.llm_model_core.provider import is_moderation_empty_choices_response

    class Envelope(BaseModel):
        choices: list
        moderation: dict | None = None

    assert is_moderation_empty_choices_response({"choices": [], "moderation": {"blocked": True}})
    assert not is_moderation_empty_choices_response({"choices": []})
    assert not is_moderation_empty_choices_response({"choices": [{}], "moderation": {"blocked": True}})
    assert not is_moderation_empty_choices_response({"moderation": {"blocked": True}})
    assert not is_moderation_empty_choices_response(Envelope(choices=[]))
    assert is_moderation_empty_choices_response(Envelope(choices=[], moderation={"blocked": True}))
