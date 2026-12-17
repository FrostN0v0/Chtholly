"""Apply admitted inputs only between complete native model/tool steps."""

from __future__ import annotations

from typing import Any
import asyncio
from contextvars import ContextVar
from collections.abc import Callable, Awaitable

from agno.models.message import Message

from utils.llm_model_core.messages import normalize_model_messages

from .steering import SteeringState, current_steering
from .context_builder import estimate_tokens
from .core.tool_trace import current_tool_trace, current_tool_execution_ref
from .core.model_messages import project_model_messages
from .model_audit_runtime import current_model_audit
from .native_image_delivery import discard_pending_native_images

_APPLYING: ContextVar[bool] = ContextVar("llm_chat_applying_steer", default=False)


def _request_steering() -> SteeringState | None:
    if _APPLYING.get() or current_tool_trace() is None or current_tool_execution_ref():
        return None
    return current_steering()


def steer_request_parameters(parameters: dict[str, Any]) -> dict[str, Any]:
    state = _request_steering()
    if state is not None and state.media_requested and state.media_request_timeout is not None:
        parameters.update(timeout=state.media_request_timeout, max_retries=0)
    return parameters


async def apply_model_steering(messages: list[Message]) -> None:
    state = _request_steering()
    if state is None:
        return
    token = _APPLYING.set(True)
    try:
        additions = await state.drain()
        messages.extend(normalize_model_messages(additions))
        if additions:
            recorder = current_model_audit()
            if recorder is not None:
                recorder.append(
                    "steer_checkpoint",
                    model_visible=False,
                    payload={"applied_revision": state.applied_revision, "status": "applied"},
                )
                await recorder.flush()
    finally:
        _APPLYING.reset(token)


async def invoke_with_steering(
    invoke: Callable[..., Awaitable[Any]],
    messages: list[Message],
    *args: Any,
    **kwargs: Any,
) -> Any:
    state = _request_steering()
    if state is None:
        return await invoke(messages, *args, **kwargs)
    while True:
        await apply_model_steering(messages)
        if state.applied_revision > 1 and state.request_input_budget > 0:
            tokens = estimate_tokens(state.request_model_name, project_model_messages(messages))
            if tokens > state.request_input_budget:
                recorder = current_model_audit()
                if recorder is not None:
                    recorder.append(
                        "steer_checkpoint",
                        model_visible=False,
                        status="refused",
                        payload={
                            "applied_revision": state.applied_revision,
                            "reason": "request_input_budget_exceeded",
                            "estimated_tokens": tokens,
                            "input_budget": state.request_input_budget,
                        },
                    )
                    await recorder.flush()
                raise RuntimeError("Steered request exceeds the captured input budget")
        revision = state.applied_revision
        # Only the provider wait lives in the child. Revocation and unload
        # cancel the parent too, and must still propagate through the SDK.
        request = asyncio.create_task(invoke(messages, *args, **kwargs))
        state.model_wait = request
        try:
            response = await request
        except asyncio.CancelledError:
            owner = asyncio.current_task()
            if not state.pending or state.closed or (owner is not None and owner.cancelling()):
                raise
        else:
            if not state.pending:
                return response
        finally:
            state.model_wait = None
        # Nothing from this candidate has crossed the external-tool boundary.
        discard_pending_native_images()
        recorder = current_model_audit()
        if recorder is not None:
            recorder.append(
                "steer_checkpoint",
                model_visible=False,
                payload={"request_revision": revision, "status": "candidate_replaced"},
            )
            await recorder.flush()
