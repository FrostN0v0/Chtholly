"""Trace the operational boundaries, never their prompts, arguments or receipts."""

from __future__ import annotations

import os
import time
import asyncio
from dataclasses import dataclass
from secrets import token_hex
from contextlib import contextmanager
from contextvars import ContextVar
from collections.abc import Iterator

from arclet.entari.logger import log
from opentelemetry import trace
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.trace import StatusCode

from ..core.model_audit import normalize_usage

_LOGGER = log.wrapper("[llm_chat]")


@dataclass(slots=True)
class Invocation:
    ref: str
    task: str
    attempt: int = 0
    effects_started: bool = False
    route_refused: bool = False


_INVOCATION: ContextVar[Invocation | None] = ContextVar("llm_chat_invocation", default=None)


def current_invocation() -> Invocation | None:
    return _INVOCATION.get()


def mark_effect_started() -> None:
    if (active := current_invocation()) is not None:
        active.effects_started = True


class _Telemetry:
    def __init__(self, tracer, meter, model_call=None, config=None) -> None:
        self.tracer = tracer
        self.calls = meter.create_counter("chtholly.llm_chat.operations", unit="{operation}")
        self.duration = meter.create_histogram("chtholly.llm_chat.operation.duration", unit="s")
        self.tokens = meter.create_histogram("gen_ai.client.token.usage", unit="{token}")
        self.model_call = model_call
        self.config = config

    def enabled(self) -> bool:
        return self.config is None or self.config.operations.telemetry.enabled


_RUNTIME: _Telemetry | None = None


def installed_settings():
    if _RUNTIME is not None and _RUNTIME.config is not None:
        return _RUNTIME.config.operations
    return None


def install_telemetry(config, *, model_call=None):
    """Own SDK providers without changing telemetry for native WebUI or other plugins."""
    resource = Resource.create({"service.name": "chtholly", "service.namespace": "llm_chat"})
    tracer = TracerProvider(resource=resource)
    readers = []
    otlp = os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT")
    enabled = config.operations.telemetry.enabled
    if enabled and (otlp or os.environ.get("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT")):
        from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
        from opentelemetry.sdk.trace.export import BatchSpanProcessor

        tracer.add_span_processor(BatchSpanProcessor(OTLPSpanExporter()))
    if enabled and (otlp or os.environ.get("OTEL_EXPORTER_OTLP_METRICS_ENDPOINT")):
        from opentelemetry.exporter.otlp.proto.http.metric_exporter import OTLPMetricExporter
        from opentelemetry.sdk.metrics.export import PeriodicExportingMetricReader

        readers.append(PeriodicExportingMetricReader(OTLPMetricExporter()))
    meter = MeterProvider(resource=resource, metric_readers=readers)
    global _RUNTIME
    runtime = _Telemetry(tracer.get_tracer(__name__), meter.get_meter(__name__), model_call, config)
    _RUNTIME = runtime

    def dispose() -> None:
        global _RUNTIME
        if _RUNTIME is runtime:
            _RUNTIME = None
        meter.shutdown()
        tracer.shutdown()

    return dispose


@contextmanager
def invocation_scope(task: str, *, turn_id: int | None = None) -> Iterator[Invocation]:
    parent = current_invocation()
    active = Invocation(parent.ref if parent is not None else f"invoke_{token_hex(12)}", task)
    token = _INVOCATION.set(active)
    try:
        attributes = {"chtholly.turn.id": turn_id} if turn_id is not None else {}
        with operation_span("invocation", **attributes):
            yield active
    finally:
        _INVOCATION.reset(token)


@dataclass(slots=True)
class _Operation:
    span: trace.Span
    attributes: dict[str, str]
    runtime: _Telemetry | None = None
    status: str = "succeeded"

    def finish_as(self, status: str) -> None:
        self.status = status

    def usage(self, value: object) -> None:
        runtime = self.runtime
        if runtime is None:
            return
        usage = normalize_usage(value)
        for field, count in usage.items():
            if count is None:
                continue
            self.span.set_attribute(f"gen_ai.usage.{field}", count)
            if field in ("input_tokens", "output_tokens") or (
                field == "total_tokens" and usage["input_tokens"] is None and usage["output_tokens"] is None
            ):
                runtime.tokens.record(count, {**self.attributes, "gen_ai.token.type": field.removesuffix("_tokens")})


@contextmanager
def operation_span(kind: str, *, dimension: str = "", **attributes: str | int | bool) -> Iterator[_Operation]:
    active = current_invocation()
    runtime = _RUNTIME
    enabled = runtime is not None and runtime.enabled()
    if not enabled:
        yield _Operation(trace.INVALID_SPAN, {})
        return
    assert runtime is not None
    labels = {"operation": kind}
    if active is not None:
        labels["task"] = active.task
        attributes["chtholly.invocation.ref"] = active.ref
        if active.attempt:
            attributes["chtholly.model.attempt"] = active.attempt
    if dimension:
        labels["name"] = dimension
    attributes.update(labels)
    started = time.monotonic()
    with runtime.tracer.start_as_current_span(
        f"llm_chat.{kind}", attributes=attributes, record_exception=False, set_status_on_exception=False,
    ) as span:
        operation = _Operation(span, labels, runtime)
        try:
            yield operation
        except asyncio.CancelledError:
            if operation.status == "succeeded":
                operation.finish_as("cancelled")
            raise
        except BaseException as exc:
            if operation.status == "succeeded":
                operation.finish_as("failed")
            span.set_attribute("error.type", type(exc).__name__)
            raise
        finally:
            status = operation.status
            span.set_attribute("chtholly.outcome", status)
            if status in {"failed", "rejected", "unknown"}:
                span.set_status(StatusCode.ERROR)
            dimensions = {**labels, "outcome": status}
            runtime.calls.add(1, dimensions)
            runtime.duration.record(time.monotonic() - started, dimensions)
            if active is not None:
                trace_id = span.get_span_context().trace_id
                _LOGGER.debug(
                    f"{kind} {status} invocation_ref={active.ref} attempt={active.attempt} trace_id={trace_id:032x}"
                )


async def guarded_provider_call(call, *, usage):
    runtime = _RUNTIME
    if runtime is None or runtime.model_call is None:
        return await call()
    from ..guardrails import GroupBudgetExceeded

    returned = False

    async def execute():
        nonlocal returned
        response = await call()
        returned = True
        return response

    try:
        return await runtime.model_call(execute, usage=usage)
    except Exception as exc:
        # A quota refusal (or an accounting failure after a real response) is
        # terminal even if the SDK/Agno later wraps the original exception.
        if (returned or isinstance(exc, GroupBudgetExceeded)) and (active := current_invocation()) is not None:
            active.route_refused = True
        raise
