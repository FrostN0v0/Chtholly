"""Consumer-visible model fallback, native file audit, and OTLP-ready signals."""

from __future__ import annotations

import json
from types import SimpleNamespace
from pathlib import Path

import httpx
import pytest
from arclet.entari.config import EntariConfig
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import InMemoryMetricReader
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

if not hasattr(EntariConfig, "instance"):
    EntariConfig.load(Path(__file__).resolve().parents[1] / "entari.yml")

from entari_plugin_llm.config import ScopedModel
from plugins.llm_chat import generation
from plugins.llm_chat.core.agent_trace import AgentTurnRecorder
from plugins.llm_chat.core.delivery import DeliveryState
from plugins.llm_chat.model_audit_runtime import audit_http_request
from plugins.llm_chat.operations import OperationSettings
from plugins.llm_chat.operations import telemetry
from plugins.llm_chat.product_runtime import run_inline_tool
from plugins.llm_chat.transport import send_prepared_transport
from plugins.llm_chat.web.policy import DEFAULT_WEB_ACCESS_LIMITS
from utils.webui_config_core import file_set
from utils.webui_config_core.config_audit import config_actor
from utils.webui_config_core.validation import ConfigValidationError, validate_config

pytest_plugins = ["native_chat_helpers"]


@pytest.fixture
def registry(monkeypatch):
    entries = {
        "primary": ScopedModel(name="routed-primary", alias="primary", vision=True),
        "backup": ScopedModel(name="routed-backup", alias="backup", vision=True),
        "text-only": ScopedModel(name="routed-text-only", alias="text-only", vision=False),
    }
    monkeypatch.setattr("entari_plugin_llm.config.get_model_list", lambda: set(entries))
    monkeypatch.setattr("utils.llm_model_core.snapshot.get_model_config", lambda name, _channel: entries[name])


@pytest.mark.parametrize("effect", ["none", "confirmed", "unknown", "tool-started"])
async def test_fallback_does_not_replay_effects_and_keeps_attempt_order(monkeypatch, registry, effect):
    delivery = DeliveryState()
    recorder = AgentTurnRecorder()
    calls = []

    async def run(_messages, **options):
        calls.append(options["runtime"].model_config.name)
        if len(calls) == 1:
            if effect in {"confirmed", "unknown"}:
                delivery.delivery_attempts += 1
                delivery.confirmed_deliveries += int(effect == "confirmed")
            elif effect == "tool-started":
                telemetry.mark_effect_started()
            raise RuntimeError("provider unavailable")
        return SimpleNamespace(content="Backup reply.")

    monkeypatch.setattr(generation.llm, "generate", run)
    options = dict(
        system="system", model="text-only", channel_id="test", ctx=None, web_limits=DEFAULT_WEB_ACCESS_LIMITS,
        delivery_state=delivery, agent_events=recorder,
        operations=OperationSettings(routes={"vision_chat": ["text-only", "primary", "backup"]}),
    )
    messages = [{"role": "user", "content": [{"type": "image_url", "image_url": {"url": "data:image/png;base64,AA=="}}]}]
    if effect == "none":
        response = await generation.generate_chat_response(messages, **options)
        assert response.content == "Backup reply."
        assert calls == ["routed-primary", "routed-backup"]
        assert [(event.attempt, event.status) for event in recorder.events] == [(1, "failed"), (2, "succeeded")]
    else:
        with pytest.raises(RuntimeError, match="provider unavailable"):
            await generation.generate_chat_response(messages, **options)
        assert calls == ["routed-primary"]


@pytest.mark.parametrize("preferred", ["primary", "text-only"])
async def test_current_model_preserves_the_configured_primary_for_the_channel(monkeypatch, registry, preferred):
    calls = []

    async def run(_messages, **options):
        calls.append(options["runtime"].model_config.name)
        if len(calls) == 1:
            raise RuntimeError("provider unavailable")
        return SimpleNamespace(content="Backup reply.")

    monkeypatch.setattr(generation.llm, "generate", run)
    result = await generation.generate_chat_response(
        [{"role": "user", "content": "Hello"}], system="system", model=preferred, channel_id="test", ctx=None,
        web_limits=DEFAULT_WEB_ACCESS_LIMITS, delivery_state=DeliveryState(),
        operations=OperationSettings(routes={"chat": ["$current", "backup"]}),
    )
    assert result.content == "Backup reply."
    assert calls == [f"routed-{preferred}", "routed-backup"]


async def test_native_provider_usage_and_delivery_share_one_exported_invocation(monkeypatch, registry, native_transport):
    spans = InMemorySpanExporter()
    reader = InMemoryMetricReader()
    tracer = TracerProvider()
    tracer.add_span_processor(SimpleSpanProcessor(spans))
    meter = MeterProvider(metric_readers=[reader])
    counts = []

    async def count(call, *, usage):
        response = await call()
        counts.append(usage(response))
        return response

    monkeypatch.setattr(telemetry, "_RUNTIME", telemetry._Telemetry(tracer.get_tracer(__name__), meter.get_meter(__name__), count))
    recorder = AgentTurnRecorder()
    delivery = DeliveryState()

    def serve(_request):
        return httpx.Response(200, json={"usage": {"prompt_tokens": 9, "completion_tokens": 4}})

    async def inspect_document(**_arguments):
        return "document text not exported"

    async def run(_messages, **options):
        async with httpx.AsyncClient(transport=httpx.MockTransport(serve)) as client:
            await audit_http_request(
                {"model": options["runtime"].model_config.name, "messages": [{"content": "not-for-telemetry"}]},
                lambda: client.post("https://synthetic.invalid/v1/chat/completions"),
            )
        await run_inline_tool(
            "get_skill_reference", inspect_document, {"skill_name": "authorized-doc"},
            document_tools={"authorized-doc": frozenset()},
        )
        return SimpleNamespace(content="A final reply.")

    session = native_transport.session()

    async def complete(response):
        await send_prepared_transport(
            session, response.content, delivery,
            texts=[response.content], media=False, text_message=True, before_start=None, timeout=1, review=None,
        )

    monkeypatch.setattr(generation.llm, "generate", run)
    try:
        await generation.generate_chat_response(
            [{"role": "user", "content": "synthetic user text"}],
            system="system", model="primary", channel_id="test", ctx=None, web_limits=DEFAULT_WEB_ACCESS_LIMITS,
            delivery_state=delivery, agent_events=recorder, complete=complete,
        )
        finished = {span.name: span for span in spans.get_finished_spans()}
        request = finished["llm_chat.model.request"]
        tool = finished["llm_chat.tool"]
        confirmed = finished["llm_chat.delivery"]
        assert len({span.attributes["chtholly.invocation.ref"] for span in (request, tool, confirmed)}) == 1
        assert request.context.trace_id == tool.context.trace_id == confirmed.context.trace_id
        assert request.attributes["gen_ai.usage.input_tokens"] == 9
        assert confirmed.attributes["chtholly.outcome"] == "confirmed"
        assert len(native_transport.network.receipts) == 1
        assert "not-for-telemetry" not in repr(request.attributes)
        assert "authorized-doc" not in repr(tool.attributes)
        assert counts == [{"prompt_tokens": 9, "completion_tokens": 4}]
        assert recorder.events[0].payload["invocation_ref"] == request.attributes["chtholly.invocation.ref"]
        data = reader.get_metrics_data()
        exported = {
            metric.name: metric for resource in data.resource_metrics for scope in resource.scope_metrics
            for metric in scope.metrics
        }
        assert sorted(point.sum for point in exported["gen_ai.client.token.usage"].data.data_points) == [4, 9]
        assert any(
            point.attributes["operation"] == "delivery" and point.count == 1
            for point in exported["chtholly.llm_chat.operation.duration"].data.data_points
        )
    finally:
        meter.shutdown()
        tracer.shutdown()


def test_config_audit_is_durable_before_mutation_and_never_records_secret_values(tmp_path, monkeypatch):
    root = tmp_path / "entari.json"
    root.write_text(json.dumps({"basic": {}, "plugins": {"llm": {"api_key": "secret-before"}}}), encoding="utf-8")
    original = file_set.capture_config_set(root)
    candidate = file_set.prepare_config_set(original, {
        root: json.dumps({"basic": {}, "plugins": {"llm": {"api_key": "secret-after", "secret-as-key": 1}}}).encode(),
    })
    audit_root = original.state_dir / "audit"
    write_inplace = file_set._write_inplace

    def observed_write(*args):
        entry_path, = audit_root.glob("*.json")
        audit = json.loads(entry_path.read_text(encoding="utf-8"))
        assert audit["outcome"] == "pending"
        assert "secret-before" in root.read_text(encoding="utf-8")
        return write_inplace(*args)

    monkeypatch.setattr(file_set, "_write_inplace", observed_write)
    with config_actor("webui:session:auditable-ref"):
        committed = file_set.commit_config_set(original, candidate)
    entry_path, = audit_root.glob("*.json")
    raw = entry_path.read_text(encoding="utf-8")
    audit = json.loads(raw)
    assert not any(value in raw for value in ("secret-before", "secret-after", "secret-as-key"))
    assert audit["actor"] == "webui:session:auditable-ref"
    assert audit["before_version"] == original.digest
    assert audit["after_version"] == committed.digest
    assert audit["outcome"] == "committed"
    assert {item["path"] for item in audit["diff"]} == {"$.plugins.llm.api_key", "$.plugins.llm.<field>"}
    with pytest.raises(file_set.ConfigSetConflict):
        file_set.commit_config_set(original, candidate)
    assert list(audit_root.glob("*.json")) == [entry_path]


def test_removed_channel_model_does_not_rebind_to_alias_or_native_session(monkeypatch):
    from entari_plugin_llm.config import _conf

    from plugins.llm_chat.config import LLMChatConfig
    from plugins.llm_chat.chat_models import ChatModels, chat_turn_config
    from plugins.llm_chat.operations.routing import model_route

    config = LLMChatConfig()
    config.media.images.generation.model = "images"
    monkeypatch.setattr(_conf, "models", [
        ScopedModel(name="image-engine", alias="images"),
        ScopedModel(name="first-chat", alias="first"),
        ScopedModel(name="second-chat", alias="removed"),
    ])
    def no_native_state(*_args):
        raise AssertionError("must not read native LLM session defaults")

    monkeypatch.setattr("entari_plugin_llm.config.get_default_model", no_native_state)
    assert ChatModels(config).lookup("1").name == "first-chat"
    assert chat_turn_config(config, "removed").chat.model == "first-chat"
    assert chat_turn_config(config, "second-chat").chat.model == "second-chat"
    assert config.chat.model is None and config.operations.routes == {}
    config.operations.routes = {"chat": ["$current", "first"]}
    config.chat.model = "removed"
    automatic = chat_turn_config(config, "")
    assert automatic.chat.model == "second-chat"
    assert model_route("chat", automatic.chat.model, settings=automatic.operations).model.name == "second-chat"
    fixed = chat_turn_config(config, "first-chat")
    assert model_route("chat", fixed.chat.model, settings=fixed.operations).model.name == "first-chat"


def test_saved_model_routes_require_registered_names_or_aliases():
    routes = {"chat": ["$current", "main", "native-model"]}
    config = {"plugins": {
        "llm": {"models": [{"name": "native-model", "alias": "main"}]},
        "llm_chat": {"operations": {"routes": routes}},
    }}
    validate_config(config, {})
    routes["chat"].append("removed-model")
    with pytest.raises(ConfigValidationError, match=r"operations\.routes\.chat"):
        validate_config(config, {})
