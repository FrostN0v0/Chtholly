"""Explicit termination through the native LLM tool bridge."""

from __future__ import annotations

from typing import Literal
from dataclasses import replace

from arclet.letoderea import Subscriber
from arclet.entari.plugin.model import PluginDispatcher

from utils.turn_resolution_core import current_turn_resolution

from ..steering import check_steer_boundary, current_steering, SteerPending
from ..core.types import JSONType
from ..member_continuation import current_dialogue_control
from ._registration import register_tool
from ..core.delivery import (
    DeliveryRejected,
    normalize_delivery_text,
    current_llm_chat_delivery,
    reserve_final_text_messages,
)
from ..core.tool_trace import current_tool_trace
from ..core.media_delivery import current_media_requirements
from ..core.tool_trace_policy import (
    _DELIVERY_TOOLS,
    _OBSERVATION_TOOLS,
    _PREPARATION_TOOLS,
    reminder_action_from_arguments,
)

_MAX_REASON = 240
_MAX_REPLY = 600


def _text(value: object, limit: int) -> str:
    if not isinstance(value, str):
        raise DeliveryRejected("finish_turn fields must be strings")
    value = value.strip()
    if len(value) > limit:
        raise DeliveryRejected("finish_turn field is too long")
    return value


def _check_effects(outcome: str) -> None:
    trace = current_tool_trace()
    if trace is None:
        return
    for event in trace.events:
        if event.tool_name == "finish_turn":
            continue
        reminder_action = reminder_action_from_arguments(event.arguments) if event.tool_name == "reminder" else ""
        if event.status == "pending" or event.effect in {"partial", "unknown"}:
            raise DeliveryRejected("Cannot finish while a tool effect is unresolved")
        if event.status in {"failed", "cancelled"}:
            if event.tool_name == "reminder" and reminder_action in {"list", "resolve"}:
                continue
            if event.tool_name not in _OBSERVATION_TOOLS | _PREPARATION_TOOLS:
                raise DeliveryRejected("Cannot finish after an unsettled write or delivery failure")
        if (
            outcome in {"silent", "declined"}
            and event.effect == "confirmed"
            and event.tool_name not in _DELIVERY_TOOLS
            and event.tool_name not in _OBSERVATION_TOOLS
        ):
            raise DeliveryRejected("Cannot silently discard or decline an already committed change")


async def finish_turn(
    outcome: Literal["silent", "declined", "delivered"],
    reason: str = "",
    reply: str = "",
    continuation: Literal["listen", "end"] | None = None,
) -> dict[str, JSONType]:
    """End this turn deliberately rather than returning an ambiguous empty result.

    Preparation and native image output never send implicitly or count as confirmed delivery.
    Submit prepared resources through send_msg before choosing delivered.

    Args:
        outcome: silent sends nothing; declined sends the supplied refusal; delivered ends after confirmed output.
        reason: A short state or factual cause for private administration, never inner reasoning.
        reply: A short truthful refusal, required only for declined; leave empty for silent or delivered.
        continuation: listen passively accepts this member's later input; end closes the exchange. Neither schedules a wakeup.
    """
    check_steer_boundary()
    resolution = current_turn_resolution()
    state = current_llm_chat_delivery()
    if resolution is None or state is None:
        raise DeliveryRejected("finish_turn requires an active generation and delivery context")
    if resolution.explicit:
        raise DeliveryRejected("This turn has already ended")
    if outcome not in {"silent", "declined", "delivered"}:
        raise DeliveryRejected("outcome must be silent, declined, or delivered")
    _check_effects(outcome)
    reason = _text(reason, _MAX_REASON)
    reply = _text(reply, _MAX_REPLY)
    if state.delivery_attempts > state.confirmed_deliveries:
        raise DeliveryRejected("Cannot finish while a send result is unconfirmed")
    if outcome == "silent":
        if state.delivery_attempts or state.confirmed_deliveries:
            raise DeliveryRejected("Cannot silently finish after delivery has started")
        if reply:
            raise DeliveryRejected("Silent finish cannot include reply text")
    elif outcome == "declined":
        reply = normalize_delivery_text(reply, field="reply")
        if state.confirmed_media_deliveries:
            raise DeliveryRejected("Cannot decline after media delivery")
        reserve_final_text_messages(replace(state), reply)
    else:
        if reply:
            raise DeliveryRejected("Delivered finish does not accept replacement text")
        if state.confirmed_deliveries <= 0:
            raise DeliveryRejected("Delivered finish requires confirmed output")
        requirements = current_media_requirements()
        if requirements is not None and requirements.intent.requires_provenance and not requirements.confirmed:
            raise DeliveryRejected("Delivered finish requires a confirmed image satisfying the requested provenance")
    control = current_dialogue_control()
    if outcome != "delivered" and continuation == "listen":
        raise DeliveryRejected("Only confirmed delivered output can grant continuation")
    if control is None and continuation is not None:
        raise DeliveryRejected("Continuation requires a live dialogue control")
    staged = None
    if control is not None:
        try:
            requested = control.validate(continuation)
            staged = requested if outcome == "delivered" else "end"
        except ValueError as exc:
            raise DeliveryRejected(str(exc)) from exc
    steering = current_steering()
    if steering is not None and not steering.seal_input():
        raise SteerPending("New input arrived before terminal continuation commit")
    # Commit only after all checks and the input fence succeed, with no await.
    if control is not None and staged is not None:
        control.commit(staged)
    resolution.set(outcome, reason=reason, reply=reply, source="model")
    return {"outcome": outcome}


def register_finish_turn(dispatcher: PluginDispatcher[JSONType]) -> Subscriber[JSONType]:
    return register_tool(dispatcher, finish_turn)
