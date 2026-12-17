"""Generation-scoped audit at public Agno and per-instance SDK boundaries."""

from __future__ import annotations

import time
from typing import Any
import asyncio
from secrets import token_hex
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import field, dataclass
from collections.abc import Mapping, Callable, Iterator, Awaitable

import httpx

from utils.llm_model_core.provider import is_moderation_empty_choices_response

from .core.agent_trace import AgentTurnRecorder
from .core.model_audit import sanitize_model_request, sanitize_model_response
from .operations.telemetry import current_invocation, guarded_provider_call, operation_span

_ACTIVE_RECORDER: ContextVar[AgentTurnRecorder | None] = ContextVar("llm_chat_model_audit", default=None)


@dataclass
class _Completion:
    recorder: AgentTurnRecorder
    parameters: dict[str, Any]
    attempt: int
    group_id: str = field(default_factory=lambda: f"completion_{token_hex(10)}")
    requests: int = 0


_ACTIVE_COMPLETION: ContextVar[_Completion | None] = ContextVar("llm_chat_completion_audit", default=None)


def current_model_audit() -> AgentTurnRecorder | None:
    return _ACTIVE_RECORDER.get()


@contextmanager
def model_audit_scope(recorder: AgentTurnRecorder | None) -> Iterator[None]:
    """Limit capture to explicitly opted-in main generation calls."""
    token = _ACTIVE_RECORDER.set(recorder)
    completion_token = _ACTIVE_COMPLETION.set(None)
    try:
        yield
    finally:
        _ACTIVE_COMPLETION.reset(completion_token)
        _ACTIVE_RECORDER.reset(token)


def _append(
    state: _Completion, event_type: str, payload: dict[str, object], *,
    request_id: str, status: str, duration_ms: int = 0,
) -> None:
    try:
        state.recorder.append(
            event_type,
            attempt=state.attempt,
            role="assistant",
            execution_ref=request_id,
            payload=payload,
            status=status,
            duration_ms=duration_ms,
            model_visible=False,
        )
    except Exception as exc:
        if state.recorder.warn is not None:
            state.recorder.warn(f"model audit capture failed: {type(exc).__name__}")


def _request(state: _Completion, parameters: Mapping[str, object], *, boundary: str) -> tuple[str, float]:
    request_id = f"request_{token_hex(12)}"
    state.requests += 1
    try:
        payload = sanitize_model_request(
            parameters.get("messages", parameters.get("input", parameters.get("contents", []))),
            tools=parameters.get("tools", ()),
            parameters={
                key: value
                for key, value in parameters.items()
                if key not in {"messages", "tools", "model", "input", "contents"}
            },
            model=str(parameters.get("model", state.parameters.get("model", ""))),
        )
    except Exception:
        payload = {
            "model": "",
            "messages": [],
            "tools": [],
            "parameters": {},
            "capture_status": "failed",
            "redactions": [{"path": "$", "type": "serialization_failed"}],
        }
    payload.update(request_id=request_id, completion_id=state.group_id, capture_boundary=boundary)
    if (invocation := current_invocation()) is not None:
        payload["invocation_ref"] = invocation.ref
    _append(state, "model_request", payload, request_id=request_id, status="requested")
    return request_id, time.monotonic()


def _response(
    state: _Completion,
    request_id: str,
    started: float,
    response: object = None,
    *,
    status: str,
    error: BaseException | None = None,
    http_status: int | None = None,
) -> None:
    try:
        payload = sanitize_model_response(response, model=str(state.parameters.get("model", "")), error=error)
    except Exception:
        payload = {
            "model": "",
            "content": None,
            "tool_calls": [],
            "finish_reason": None,
            "usage": dict.fromkeys(
                ("input_tokens", "output_tokens", "total_tokens", "cached_input_tokens", "reasoning_tokens")
            ),
            "capture_status": "failed",
            "redactions": [{"path": "$", "type": "serialization_failed"}],
        }
    payload.update(request_id=request_id, completion_id=state.group_id)
    if (invocation := current_invocation()) is not None:
        payload["invocation_ref"] = invocation.ref
    if is_moderation_empty_choices_response(response):
        payload["response_classification"] = "moderation_empty_choices"
    if http_status is not None:
        payload["http_status"] = http_status
    _append(
        state, "model_response", payload, request_id=request_id, status=status,
        duration_ms=round((time.monotonic() - started) * 1000),
    )


async def _flush_terminal(recorder: AgentTurnRecorder) -> None:
    # A cancelled generation must still settle the already-persisted request/tool.
    task = asyncio.create_task(recorder.flush())
    try:
        await asyncio.shield(task)
    except asyncio.CancelledError:
        await task
        raise


def _provider_usage(response: Any) -> object:
    if isinstance(response, Mapping):
        return response.get("usage") or response.get("usageMetadata")
    return (
        getattr(response, "usage", None)
        or getattr(response, "usage_metadata", None)
        or getattr(response, "response_usage", None)
    )


async def capture_model_call(
    call: Callable[[], Awaitable[Any]], parameters: Mapping[str, Any], *, observed_transport: bool = False,
) -> Any:
    """Group SDK retries without inventing HTTP evidence for other transports."""
    recorder = current_model_audit()
    if _ACTIVE_COMPLETION.get() is not None:
        return await call()
    state = _Completion(recorder, dict(parameters), recorder.attempt) if recorder is not None else None
    token = _ACTIVE_COMPLETION.set(state)
    response = None
    failure: BaseException | None = None
    started = time.monotonic()
    try:
        if observed_transport:
            response = await call()
        else:
            response = await audit_sdk_request(state.parameters if state is not None else dict(parameters), call)
        return response
    except BaseException as exc:
        failure = exc
        raise
    finally:
        _ACTIVE_COMPLETION.reset(token)
        if state is not None and not state.requests:
            request_id, _ = _request(state, parameters, boundary="sdk_call")
            _response(
                state, request_id, started, response,
                status="cancelled" if isinstance(failure, asyncio.CancelledError) else "failed" if failure else "succeeded",
                error=failure,
            )
            await _flush_terminal(state.recorder)


async def audit_http_request(parameters: dict[str, Any], call: Callable[[], Awaitable[Any]]) -> Any:
    """Pair each actual public SDK send, including retry failures/cancellation."""
    body = None

    def usage(response: Any) -> object:
        nonlocal body
        if getattr(response, "is_stream_consumed", True):
            try:
                body = response.json()
            except (ValueError, httpx.ResponseNotRead):
                pass
        return _provider_usage(body)

    return await _audit_transport(parameters, call, boundary="http", usage=usage, body=lambda _: body)


async def audit_sdk_request(parameters: dict[str, Any], call: Callable[[], Awaitable[Any]]) -> Any:
    """Audit one public fallback SDK call, never claiming its hidden HTTP retries."""
    return await _audit_transport(parameters, call, boundary="sdk_call", usage=_provider_usage, body=lambda raw: raw)


async def _audit_transport(
    parameters: dict[str, Any], call: Callable[[], Awaitable[Any]], *, boundary: str,
    usage: Callable[[Any], object], body: Callable[[Any], object],
) -> Any:
    recorder = current_model_audit()
    state = _ACTIVE_COMPLETION.get()
    if state is None and recorder is not None:
        state = _Completion(recorder, parameters, recorder.attempt)
    attributes: dict[str, str] = {"boundary": boundary}
    if state is not None:
        request_id, started = _request(state, parameters, boundary=boundary)
        attributes["chtholly.request.ref"] = request_id
    model = str(parameters.get("model", state.parameters.get("model", "") if state else ""))
    with operation_span("model.request", dimension=model, **attributes) as op:
        read_usage = False

        def collect_usage(response: Any) -> object:
            nonlocal read_usage
            actual_usage = usage(response)
            op.usage(actual_usage)
            read_usage = True
            return actual_usage

        try:
            if state is not None:
                await state.recorder.flush()
            response = await guarded_provider_call(call, usage=collect_usage)
        except BaseException as exc:
            if state is not None:
                _response(
                    state, request_id, started, status="cancelled" if isinstance(exc, asyncio.CancelledError) else "failed",
                    error=exc,
                )
                await _flush_terminal(state.recorder)
            raise
        if not read_usage and (state is not None or op.runtime is not None):
            collect_usage(response)
        status_code = response.status_code if boundary == "http" else None
        status = "failed" if status_code is not None and status_code >= 400 else "succeeded"
        if status_code is not None:
            op.span.set_attribute("http.response.status_code", status_code)
        op.finish_as(status)
        if state is not None:
            _response(state, request_id, started, body(response), status=status, http_status=status_code)
            await _flush_terminal(state.recorder)
        return response
