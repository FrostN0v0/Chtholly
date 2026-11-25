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


async def capture_model_call(call: Callable[[], Awaitable[Any]], parameters: Mapping[str, Any]) -> Any:
    """Group SDK retries without inventing HTTP evidence for other transports."""
    recorder = current_model_audit()
    if recorder is None or _ACTIVE_COMPLETION.get() is not None:
        return await call()
    state = _Completion(recorder, dict(parameters), recorder.attempt)
    token = _ACTIVE_COMPLETION.set(state)
    response = None
    failure: BaseException | None = None
    started = time.monotonic()
    try:
        response = await call()
        return response
    except BaseException as exc:
        failure = exc
        raise
    finally:
        _ACTIVE_COMPLETION.reset(token)
        if not state.requests:
            request_id, _ = _request(state, parameters, boundary="sdk_call")
            _response(
                state,
                request_id,
                started,
                response,
                status="cancelled" if isinstance(failure, asyncio.CancelledError) else "failed" if failure else "succeeded",
                error=failure,
            )
        await _flush_terminal(recorder)


async def audit_http_request(parameters: dict[str, Any], call: Callable[[], Awaitable[Any]]) -> Any:
    """Pair each actual public SDK send, including retry failures/cancellation."""
    recorder = current_model_audit()
    if recorder is None:
        return await call()
    state = _ACTIVE_COMPLETION.get() or _Completion(recorder, parameters, recorder.attempt)
    request_id, started = _request(state, parameters, boundary="http")
    try:
        await recorder.flush()
        response = await call()
    except BaseException as exc:
        _response(
            state,
            request_id,
            started,
            status="cancelled" if isinstance(exc, asyncio.CancelledError) else "failed",
            error=exc,
        )
        await _flush_terminal(recorder)
        raise
    try:
        body = response.json()
    except (ValueError, httpx.ResponseNotRead):
        body = None
    _response(
        state,
        request_id,
        started,
        body,
        status="failed" if response.status_code >= 400 else "succeeded",
        http_status=response.status_code,
    )
    await _flush_terminal(recorder)
    return response


async def audit_sdk_request(parameters: dict[str, Any], call: Callable[[], Awaitable[Any]]) -> Any:
    """Audit one public fallback SDK call, never claiming its hidden HTTP retries."""
    recorder = current_model_audit()
    if recorder is None:
        return await call()
    state = _ACTIVE_COMPLETION.get() or _Completion(recorder, parameters, recorder.attempt)
    request_id, started = _request(state, parameters, boundary="sdk_call")
    try:
        await recorder.flush()
        response = await call()
    except BaseException as exc:
        _response(
            state,
            request_id,
            started,
            status="cancelled" if isinstance(exc, asyncio.CancelledError) else "failed",
            error=exc,
        )
        await _flush_terminal(recorder)
        raise
    _response(state, request_id, started, response, status="succeeded")
    await _flush_terminal(recorder)
    return response
