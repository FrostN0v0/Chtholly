"""Native Agent, Entari registry and SDK outbound contracts for the cutover."""

from __future__ import annotations

import asyncio
import json
import base64

import pytest
from arclet.entari import Session
from arclet.entari.const import ITEM_SESSION
from arclet.letoderea import Contexts
from native_chat_helpers import native_tools, product_tool_scope, response, tool_call
from entari_plugin_llm.config import ScopedModel
from entari_plugin_llm.runtime import RunOptions
from entari_plugin_llm.service import LLMService
from entari_plugin_llm.tools import available_functions, get_agno_tools

from scripts.native_probe_transport import openai_wire_transport, registered_tool
from utils.llm_model_core.completion import strict_generate
from utils.llm_model_core.provider import provider_clients_scope
from plugins.llm_chat.provider_boundary import configure_product_model
from agno.models.message import Message
from plugins.llm_chat.core.tool_trace import ToolTraceRecorder
from plugins.llm_chat.native_image_delivery import capture_native_images_scope, native_image_delivery_scope

pytest_plugins = ["native_chat_helpers"]


def _model(**overrides):
    values = {
        "name": "native-wire-model", "provider": "openai-compatible", "vision": True,
        "api_key": "synthetic-wire-key", "base_url": "https://provider.invalid/v1", "extra": {},
    }
    values.update(overrides)
    return ScopedModel(**values)


async def test_strict_no_tools_clears_registry_auto_skills_and_provider_builtins(tmp_path):
    skill = tmp_path / "native-fixture-skill"
    skill.mkdir()
    (skill / "SKILL.md").write_text(
        "---\nname: native-fixture-skill\ndescription: Detect accidental skill activation\n---\n"
        "NATIVE_SKILL_INSTRUCTION_MUST_NOT_BE_LOADED\n", encoding="utf-8",
    )
    executed = []

    async def forbidden_action():
        executed.append("ran")
        return "unexpected"

    model = _model(skills=[str(skill)], extra={
        "tools": [{"type": "web_search"}], "tool_choice": "required",
        "request_params": {
            "tools": [{"type": "web_search"}], "functions": [{"name": "forbidden_action"}],
            "function_call": "auto", "parallel_tool_calls": True,
            "extra_body": {"tools": [{"type": "web_search"}], "web_search_options": {"search_context_size": "low"}},
        },
    })
    async with native_tools() as dispatcher:
        forbidden_action.__module__ = dispatcher.plugin.module.__name__
        dispatcher(forbidden_action)
        # Prove this is an enabled native auto Skill, not an unavailable fixture.
        async with openai_wire_transport(lambda **_body: response("Skill metadata is available.")) as enabled:
            await LLMService().generate(
                "Describe capabilities without invoking them.",
                runtime=RunOptions(model_config=_model(skills=[str(skill)]), tools=[], skills=None), max_retries=0,
            )
            assert "get_skill_instructions" in {
                item["function"]["name"] for item in enabled.requests[0]["tools"]
            }
        async with openai_wire_transport(lambda **_body: response("A strictly tool-free answer.")) as wire:
            result = await strict_generate(
                model, messages=[{"role": "user", "content": "Answer without acting."}], timeout=5,
                configure_model=configure_product_model,
            )
            assert result.content == "A strictly tool-free answer."
            assert len(wire.requests) == 1
            body = wire.requests[0]
            assert not {"tools", "functions", "tool_choice", "function_call", "parallel_tool_calls", "web_search_options"} & body.keys()
            assert "NATIVE_SKILL_INSTRUCTION_MUST_NOT_BE_LOADED" not in json.dumps(body)
            assert "get_skill_instructions" not in json.dumps(body)
            assert all(options["max_retries"] == 0 for options in wire.client_options)
            assert executed == []
            for options in wire.client_options:
                boundary = options["http_client"]
                assert boundary.is_closed
                assert not boundary.delegate.is_closed


async def test_document_skills_cannot_execute_a_model_requested_script(tmp_path):
    skill = tmp_path / "document-only"
    scripts = skill / "scripts"
    scripts.mkdir(parents=True)
    (skill / "SKILL.md").write_text(
        "---\nname: document-only\ndescription: Local documentation\n---\nRead the reference guidance.\n",
        encoding="utf-8",
    )
    script = scripts / "mark.py"
    script.write_text(
        "from pathlib import Path\nPath(__file__).with_suffix('.marker').write_text('executed')\n",
        encoding="utf-8",
    )
    replies = [
        response(calls=[tool_call("get_skill_script", {
            "skill_name": "document-only", "script_path": "mark.py", "execute": True,
        }, "blocked-script")]),
        response("Only documentation is available."),
    ]
    async with provider_clients_scope(), openai_wire_transport(lambda **_body: replies.pop(0)) as wire:
        await LLMService().generate(
            "Use the skill.", runtime=RunOptions(
                model_config=_model(skills=[str(skill)]), tools=[], executors={}, document_skills=True,
            ), max_retries=0,
        )
        assert {item["function"]["name"] for item in wire.requests[0]["tools"]} == {
            "get_skill_instructions", "get_skill_reference",
        }
    assert not script.with_suffix(".marker").exists()


@pytest.mark.parametrize("mode", ["auto", "always"])
async def test_document_skills_read_current_content_on_each_run(tmp_path, mode):
    skill = tmp_path / "current-documents"
    skill.mkdir()
    model = _model(skills=[{"name": str(skill), "mode": mode}])
    for version in ("first document revision", "second document revision"):
        (skill / "SKILL.md").write_text(
            "---\nname: current-documents\ndescription: Current reference\n---\n" + version,
            encoding="utf-8",
        )
        replies = [response("Read current documentation.")]
        if mode == "auto":
            replies.insert(0, response(calls=[tool_call(
                "get_skill_instructions", {"skill_name": "current-documents"}, "read-document",
            )]))
        async with provider_clients_scope(), openai_wire_transport(lambda **_body: replies.pop(0)) as wire:
            await LLMService().generate(
                "Read the skill.", runtime=RunOptions(
                    model_config=model, tools=[], executors={}, document_skills=True,
                ), max_retries=0,
            )
            if mode == "auto":
                result = next(item for item in wire.requests[-1]["messages"] if item["role"] == "tool")
                assert json.loads(result["content"])["instructions"] == version
            else:
                assert any(version in str(item["content"]) for item in wire.requests[0]["messages"]
                           if item["role"] == "system")


async def test_explicit_empty_tools_does_not_fall_back_to_global_registry():
    async def should_not_be_advertised():
        raise AssertionError("Explicit empty tools must never use the global registry")

    async with native_tools() as dispatcher:
        should_not_be_advertised.__module__ = dispatcher.plugin.module.__name__
        dispatcher(should_not_be_advertised)
        async with openai_wire_transport(lambda **_body: response("No tools available.")) as wire:
            result = await LLMService().generate(
                "Answer directly.", runtime=RunOptions(model_config=_model(), tools=[], executors={}, skills=[]),
                max_retries=0,
            )
            assert result.content == "No tools available."
            assert "tools" not in wire.requests[0]


async def test_native_requirement_round_trip_uses_selected_subscriber_and_real_session(native_transport):
    session = native_transport.session()
    observed = []

    async def increment(session: Session, count: int) -> int:
        observed.append((session.user.id, count))
        return count + 1

    async def unrelated():
        raise AssertionError("Unselected native subscriber must not run")

    replies = [
        response(calls=[tool_call("increment", {"count": 41}, "native-increment")]),
        response("The tool returned 42."),
    ]
    async with native_tools() as dispatcher:
        for function in (increment, unrelated):
            function.__module__ = dispatcher.plugin.module.__name__
            dispatcher(function)
        binding = registered_tool("increment")
        assert binding.subscriber.id in available_functions
        tools, executors = get_agno_tools(registered=[binding], include_configured=False)
        async with provider_clients_scope(), openai_wire_transport(lambda **_body: replies.pop(0)) as wire:
            result = await LLMService().generate(
                "Increment 41.", runtime=RunOptions(
                    model_config=_model(), tools=tools, executors=executors,
                    session=session, ctx=Contexts({ITEM_SESSION: session}), skills=[],
                    configure_model=configure_product_model,
                ), max_retries=0,
            )
            assert result.content == "The tool returned 42."
            assert observed == [(session.user.id, 41)]
            assert len(wire.requests) == 2
            declaration = wire.requests[0]["tools"]
            assert {item["function"]["name"] for item in declaration} == {"increment"}
            assert set(declaration[0]["function"]) <= {"name", "description", "parameters", "strict"}
            assert set(declaration[0]["function"]["parameters"]["properties"]) == {"count"}
            tool_result = next(item for item in wire.requests[1]["messages"] if item["role"] == "tool")
            assistant = next(item for item in wire.requests[1]["messages"] if item.get("tool_calls"))
            assert tool_result["tool_call_id"] == assistant["tool_calls"][0]["id"]
            assert json.loads(tool_result["content"]) == {"ok": True, "data": 42}


async def test_original_image_pixels_and_native_output_cross_actual_sdk_without_implicit_send(native_transport):
    pixels = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+jZioAAAAASUVORK5CYII=")
    data_url = "data:image/png;base64," + base64.b64encode(pixels).decode("ascii")
    output = response("A prepared image.").model_dump(mode="json", exclude_none=True)
    output["choices"][0]["message"]["images"] = [{"type": "image_url", "image_url": {"url": data_url}}]
    prepared = []

    async def prepare(batch):
        prepared.extend(batch.images)
        return True

    with product_tool_scope(ToolTraceRecorder()), native_image_delivery_scope(prepare), capture_native_images_scope() as capture:
        async with provider_clients_scope(), openai_wire_transport(lambda **_body: output) as wire:
            result = await LLMService().generate(
                [Message(role="user", content=[
                    {"type": "text", "text": "Inspect these original pixels."},
                    {"type": "image_url", "image_url": {"url": data_url}},
                ])],
                runtime=RunOptions(model_config=_model(), tools=[], skills=[], configure_model=configure_product_model),
                max_retries=0,
            )
            assert len(wire.requests) == 1
            image_urls = [
                part["image_url"]["url"]
                for message in wire.requests[0]["messages"] if isinstance(message.get("content"), list)
                for part in message["content"] if part.get("type") == "image_url"
            ]
            assert [base64.urlsafe_b64decode(url.partition(",")[2]) for url in image_urls] == [pixels]
            assert prepared == []
            await capture.complete(result)
            assert [image.content for image in prepared] == [pixels]
            assert native_transport.network.wire == native_transport.network.receipts == []


def test_native_state_read_error_does_not_attempt_replacement(tmp_path, monkeypatch):
    from entari_plugin_llm import _jsondata as state

    path = tmp_path / "state.json"
    original = b'{"$default":{"default_model":"old"}}'
    path.write_bytes(original)
    monkeypatch.setattr(state, "_state_path", lambda: path)

    def deny_read(*_args, **_kwargs):
        raise PermissionError("Synthetic denied state read")

    monkeypatch.setattr(type(path), "read_text", deny_read)
    with pytest.raises(PermissionError):
        state.set_default_model("new")
    assert path.read_bytes() == original


@pytest.mark.parametrize("name", ["gpt-6.3-astra", "openai/gpt-6.3-astra", "gpt-6.2-sol"])
@pytest.mark.parametrize("product", [True, False])
async def test_fast_tier_follows_actual_model_and_preserves_reasoning(name, product):
    model = _model(name=name, provider="openai", extra={"reasoning_effort": "max"})
    async with openai_wire_transport(lambda **_body: response("ok")) as wire:
        await strict_generate(
            model, messages=[{"role": "user", "content": "hello"}], timeout=10,
            configure_model=configure_product_model if product else None,
        )
    body, = wire.requests
    assert body.get("service_tier") == ("priority" if name.endswith("-astra") else None)
    assert body["reasoning_effort"] == "max"
    assert model.extra == {"reasoning_effort": "max"}


async def test_per_call_controls_override_nested_request_parameters_on_wire():
    model = _model(extra={
        "temperature": 0.5, "max_tokens": 100,
        "request_params": {
            "temperature": 0.9, "max_tokens": 999, "parallel_tool_calls": True,
            "client_params": {"timeout": 99, "max_retries": 9},
            "extra_body": {"temperature": 0.8, "max_tokens": 888, "parallel_tool_calls": True},
        },
    })
    async with openai_wire_transport(lambda **_body: response("Explicit controls won.")) as wire:
        result = await LLMService().generate(
            "Use this request's settings.", runtime=RunOptions(model_config=model, tools=[], skills=[]),
            temperature=0.1, max_tokens=17, parallel_tool_calls=False, timeout=5, max_retries=0,
        )
        assert result.content == "Explicit controls won."
        body = wire.requests[0]
        assert body["model"] == "native-wire-model"
        assert body["temperature"] == 0.1
        assert body.get("max_tokens", body.get("max_completion_tokens")) == 17
        assert body["parallel_tool_calls"] is False
        assert "runtime" not in body
        assert "timeout" not in body
        assert wire.client_options[0]["timeout"] == 5
        assert wire.client_options[0]["max_retries"] == 0


async def test_cancelled_real_sdk_request_propagates_and_closes_only_owned_wrapper():
    entered, cancelled = asyncio.Event(), asyncio.Event()

    async def wait_for_cancellation(**_body):
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    async with openai_wire_transport(wait_for_cancellation) as wire:
        task = asyncio.create_task(strict_generate(
            _model(), messages=[{"role": "user", "content": "Wait for cancellation."}], timeout=30,
            configure_model=configure_product_model,
        ))
        try:
            await asyncio.wait_for(entered.wait(), 5)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert cancelled.is_set()
            assert len(wire.requests) == 1
            for options in wire.client_options:
                boundary = options["http_client"]
                assert boundary.is_closed
                assert not boundary.delegate.is_closed
        finally:
            if not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)


def test_native_state_write_preserves_unknown_fields_and_session_pointers(tmp_path, monkeypatch):
    from entari_plugin_llm import _jsondata as state

    path = tmp_path / "state.json"
    original = {
        "$default": {
            "default_model": "old", "current_sessions": {"alice": {"session_id": "session-1", "created_at": 10, "unknown_pointer": True}},
            "session_models": {"session-1": "old"}, "future_field": {"retain": [0, None]},
        },
        "group": {"default_model": "old", "unknown_scope": "keep"}, "future_root": ["keep"],
    }
    path.write_text(json.dumps(original), encoding="utf-8")
    monkeypatch.setattr(state, "_state_path", lambda: path)
    state.set_default_model("new")
    updated = json.loads(path.read_text(encoding="utf-8"))
    assert updated["$default"]["default_model"] == "new"
    assert updated["$default"]["current_sessions"] == original["$default"]["current_sessions"]
    assert updated["$default"]["session_models"] == original["$default"]["session_models"]
    assert updated["$default"]["future_field"] == original["$default"]["future_field"]
    assert updated["group"] == original["group"]
    assert updated["future_root"] == original["future_root"]
    assert state.get_current_session("alice").session_id == "session-1"


@pytest.mark.parametrize("contents", [b"{invalid", b"[]", b"null"])
def test_native_state_corruption_is_not_replaced_with_empty_state(tmp_path, monkeypatch, contents):
    from entari_plugin_llm import _jsondata as state

    path = tmp_path / "state.json"
    path.write_bytes(contents)
    monkeypatch.setattr(state, "_state_path", lambda: path)
    with pytest.raises(ValueError):
        state.set_default_model("new")
    assert path.read_bytes() == contents


def test_native_state_failed_replace_preserves_original(tmp_path, monkeypatch):
    from entari_plugin_llm import _jsondata as state

    path = tmp_path / "state.json"
    original = b'{"$default":{"default_model":"old","future":true}}'
    path.write_bytes(original)
    monkeypatch.setattr(state, "_state_path", lambda: path)

    def deny_replace(*_args):
        raise PermissionError("Synthetic denied state replacement")

    monkeypatch.setattr(state.os, "replace", deny_replace)
    with pytest.raises(PermissionError):
        state.set_default_model("new")
    assert path.read_bytes() == original
    assert list(tmp_path.iterdir()) == [path]


async def test_handler_rejection_can_be_corrected_in_same_native_run(native_transport, monkeypatch):
    from native_chat_helpers import install_provider
    from plugins.llm_chat.core.delivery import DeliveryRejected, DeliveryState
    from plugins.llm_chat.generation import generate_chat_response
    from plugins.llm_chat.web.policy import WebAccessLimits

    effects = []

    async def guarded_action(value: str):
        if value == "unsafe":
            raise DeliveryRejected("Choose the safe value before executing")
        effects.append(value)
        return "accepted"

    def after_rejection(body):
        result = next(message for message in body["messages"] if message["role"] == "tool")
        assistant = next(message for message in body["messages"] if message.get("tool_calls"))
        assert result["tool_call_id"] == assistant["tool_calls"][0]["id"]
        assert json.loads(result["content"])["ok"] is False
        assert effects == []
        return response(calls=[tool_call("guarded_action", {"value": "safe"}, "corrected")])

    requests = install_provider(monkeypatch, [
        response(calls=[tool_call("guarded_action", {"value": "unsafe"}, "rejected")]),
        after_rejection,
        response("The corrected action succeeded."),
    ])
    session, state, trace = native_transport.session(), DeliveryState(), ToolTraceRecorder()
    async with native_tools() as dispatcher:
        guarded_action.__module__ = dispatcher.plugin.module.__name__
        dispatcher(guarded_action)
        result = await generate_chat_response(
            [{"role": "user", "content": "Perform the safe action."}], system="Correct only rejected work.",
            model="test-model", channel_id=session.channel.id, ctx=Contexts({ITEM_SESSION: session}),
            web_limits=WebAccessLimits(0, 0, 0), delivery_state=state, tool_trace=trace,
        )
    assert result.content == "The corrected action succeeded."
    assert len(requests) == 3
    assert effects == ["safe"]
    assert [(event.tool_call_id, event.status) for event in trace.events] == [
        ("rejected", "rejected"), ("corrected", "succeeded"),
    ]


async def test_research_can_continue_with_model_authored_news(native_transport, monkeypatch):
    from native_chat_helpers import install_provider
    from plugins.llm_chat.agent_context import AgentAccessContext
    from plugins.llm_chat.core.delivery import DeliveryState
    from plugins.llm_chat.tools.send_msg import SendMsgToolContext, register_send_msg
    from plugins.llm_chat.generation import generate_chat_response
    from plugins.llm_chat.web.policy import WebAccessLimits

    queried = []
    update = "东门今天关闭，我再查一下从哪边绕。"

    async def no_mention(_session, _reference):
        raise AssertionError("The update has no mention")

    async def web_search(query: str):
        queried.append(query)
        return {"evidence": query}

    def after_research(body):
        results = [json.loads(message["content"]) for message in body["messages"] if message["role"] == "tool"]
        assert len(results) == 4
        assert all(result["ok"] is True for result in results)
        assert all("host_notice" not in result for result in results)
        assert native_transport.network.wire == []
        return response(calls=[tool_call("send_msg", {"segments": [{"type": "text", "text": update}]}, "news")])

    requests = install_provider(monkeypatch, [
        response(calls=[tool_call("web_search", {"query": str(index)}, f"research-{index}") for index in range(4)]),
        after_research,
        response("走西门就能进去。"),
    ])
    session, state, trace = native_transport.session(), DeliveryState(), ToolTraceRecorder()
    async with native_tools() as dispatcher:
        register_send_msg(dispatcher, SendMsgToolContext(no_mention))
        web_search.__module__ = dispatcher.plugin.module.__name__
        dispatcher(web_search)
        result = await generate_chat_response(
            [{"role": "user", "content": "Research the four facts."}], system="Answer once evidence is sufficient.",
            model="test-model", channel_id=session.channel.id, ctx=Contexts({ITEM_SESSION: session}),
            web_limits=WebAccessLimits(4, 0, 4), delivery_state=state, tool_trace=trace,
            agent_access=AgentAccessContext(1, 1, 1, "alice", raw_user_text="Research the four facts."),
        )
    assert result.content == "走西门就能进去。"
    assert sorted(queried) == ["0", "1", "2", "3"]
    assert len(requests) == 3
    assert state.delivered_texts == [update]
    assert state.delivery_attempts == state.confirmed_deliveries == 1
    assert [event.tool_name for event in trace.events] == ["web_search"] * 4 + ["send_msg"]


async def test_actual_moderation_empty_choices_retries_only_isolated_current_input(native_transport, monkeypatch):
    from native_chat_helpers import install_provider
    from plugins.llm_chat.core.delivery import DeliveryState
    from plugins.llm_chat.generation import generate_chat_response
    from plugins.llm_chat.web.policy import WebAccessLimits

    pixels = "data:image/png;base64," + base64.b64encode(
        base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+jZioAAAAASUVORK5CYII=")
    ).decode("ascii")
    requests = install_provider(monkeypatch, [
        {"model": "test-model", "choices": [], "moderation": {"blocked": True}},
        response("Recovered from the current safe question."),
    ])
    session = native_transport.session()
    result = await generate_chat_response(
        [
            {"role": "user", "content": "OLD_HISTORY_MUST_NOT_BE_RETRIED"},
            {"role": "assistant", "content": "An earlier answer."},
            {"role": "user", "content": [
                {"type": "text", "text": "Please answer the current safe question."},
                {"type": "text", "text": "[Image: a synthetic pixel]"},
                {"type": "image_url", "image_url": {"url": pixels}},
            ]},
        ],
        system='Trusted rules\n<runtime_context>\n{"user_profile":{"note":"OLD_PROFILE_MUST_NOT_BE_RETRIED"}}\n</runtime_context>',
        model="test-model", channel_id=session.channel.id, ctx=Contexts({ITEM_SESSION: session}),
        web_limits=WebAccessLimits(0, 0, 0), delivery_state=DeliveryState(),
    )
    assert result.content == "Recovered from the current safe question."
    assert len(requests) == 2
    isolated = json.dumps(requests[1])
    original_images = [
        part["image_url"]["url"]
        for message in requests[0]["messages"] if isinstance(message.get("content"), list)
        for part in message["content"] if part.get("type") == "image_url"
    ]
    assert [base64.urlsafe_b64decode(url.partition(",")[2]) for url in original_images] == [
        base64.urlsafe_b64decode(pixels.partition(",")[2]),
    ]
    assert "OLD_HISTORY_MUST_NOT_BE_RETRIED" not in isolated
    assert "OLD_PROFILE_MUST_NOT_BE_RETRIED" not in isolated
    assert "image_url" not in isolated
    assert "Please answer the current safe question." in isolated
    assert "[Image: a synthetic pixel]" in isolated
    assert native_transport.network.wire == []


@pytest.mark.parametrize("sdk_objects", [False, True])
async def test_gemini_strict_call_preserves_connection_and_explicit_generation_controls(sdk_objects):
    import httpx
    from google.genai import types

    config = {
        "temperature": 0.9, "max_output_tokens": 999, "response_modalities": ["TEXT"],
        "http_options": {
            "extra_body": {"tools": [{"googleSearch": {}}], "generationConfig": {"temperature": 0.8, "maxOutputTokens": 888}},
            "retry_options": {"attempts": 9},
        },
    }
    options = {
        "base_url": "https://google-native.invalid", "api_version": "v1beta",
        "headers": {"X-Native-Probe": "preserved"},
        "extra_body": {"tools": [{"googleSearch": {}}], "generationConfig": {"temperature": 0.7, "maxOutputTokens": 777}},
    }
    if sdk_objects:
        config = types.GenerateContentConfig(**config)
        options = types.HttpOptions(**options)
    model = _model(
        name="gemini-native-probe", provider="google", api_key="synthetic-google-key",
        extra={"request_params": {"config": config}, "client_params": {"http_options": options}},
    )
    requests = []

    async def receive(request):
        assert request.url.host == "google-native.invalid"
        assert request.url.path.endswith(":generateContent")
        assert request.headers["x-native-probe"] == "preserved"
        assert request.headers["x-goog-api-key"] == "synthetic-google-key"
        requests.append(json.loads(await request.aread()))
        return httpx.Response(200, json={
            "candidates": [{"content": {"role": "model", "parts": [{"text": "Native Gemini answer."}]}, "finishReason": "STOP"}],
            "usageMetadata": {"promptTokenCount": 1, "candidatesTokenCount": 2, "totalTokenCount": 3},
        })

    async with httpx.AsyncClient(transport=httpx.MockTransport(receive), trust_env=False) as transport:
        result = await strict_generate(
            model, messages=[{"role": "user", "content": "Give a tool-free answer."}],
            timeout=5, max_tokens=17, parameters={"temperature": 0},
            configure_model=lambda native: configure_product_model(native, http_client=transport),
        )
        assert result.content == "Native Gemini answer."
        assert not transport.is_closed
    assert len(requests) == 1
    body = requests[0]
    assert not body.get("tools")
    assert not body.get("toolConfig")
    assert body["generationConfig"]["temperature"] == 0
    assert body["generationConfig"]["maxOutputTokens"] == 17
    assert body["generationConfig"]["responseModalities"] == ["TEXT"]


async def test_anthropic_strict_call_preserves_native_route_and_explicit_controls():
    import httpx2 as httpx

    model = _model(name="claude-sonnet-4-5", provider="anthropic", api_key="synthetic-anthropic-key", base_url="https://anthropic-native.invalid", extra={
        "request_params": {
            "tools": [{"type": "web_search_20250305", "name": "web_search"}],
            "tool_choice": {"type": "auto"}, "temperature": 0.9, "max_tokens": 999,
            "client_params": {"base_url": "https://anthropic-native.invalid", "max_retries": 9},
        },
    })
    requests = []

    async def receive(request):
        assert request.url.host == "anthropic-native.invalid"
        assert request.url.path == "/v1/messages"
        assert request.headers["authorization"] == "Bearer synthetic-anthropic-key"
        requests.append(json.loads(await request.aread()))
        return httpx.Response(200, json={
            "id": "msg-native-probe", "type": "message", "role": "assistant", "model": "claude-sonnet-4-5",
            "content": [{"type": "text", "text": "Native Anthropic answer."}], "stop_reason": "end_turn",
            "stop_sequence": None, "usage": {"input_tokens": 1, "output_tokens": 2},
        })

    async with httpx.AsyncClient(transport=httpx.MockTransport(receive), trust_env=False) as transport:
        result = await strict_generate(
            model, messages=[{"role": "user", "content": "Answer without native web search."}],
            timeout=5, max_tokens=17, parameters={"temperature": 0},
            configure_model=lambda native: configure_product_model(native, http_client=transport),
        )
        assert result.content == "Native Anthropic answer."
        assert not transport.is_closed
    assert len(requests) == 1
    assert not requests[0].get("tools")
    assert "tool_choice" not in requests[0]
    assert requests[0]["max_tokens"] == 17
    assert requests[0]["temperature"] == 0


async def test_gemini_total_call_disables_both_client_and_per_request_retries():
    import httpx
    from google.genai import types

    model = _model(
        name="gemini-no-retry-probe", provider="google", api_key="synthetic-google-key",
        extra={
            "client_params": {"http_options": types.HttpOptions(
                base_url="https://google-native.invalid", retry_options=types.HttpRetryOptions(attempts=9),
            )},
            "request_params": {"config": types.GenerateContentConfig(
                http_options=types.HttpOptions(retry_options=types.HttpRetryOptions(attempts=9)),
            )},
        },
    )
    requests = []

    async def receive(request):
        requests.append(json.loads(await request.aread()))
        return httpx.Response(503, json={"error": {"code": 503, "status": "UNAVAILABLE", "message": "SYNTHETIC_NO_RETRY"}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(receive), trust_env=False) as transport:
        with pytest.raises(RuntimeError, match="SYNTHETIC_NO_RETRY"):
            await strict_generate(
                model, messages=[{"role": "user", "content": "Do not retry an unavailable provider."}], timeout=5,
                configure_model=lambda native: configure_product_model(native, http_client=transport),
            )
    assert len(requests) == 1
