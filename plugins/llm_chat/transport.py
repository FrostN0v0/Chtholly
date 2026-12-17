"""Native sends with generation-local durable external-effect fences."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any
from collections.abc import Awaitable, Callable, Sequence

from utils.satori_accounts import is_onebot

from .core.delivery import DeliveryError, DeliveryState, mark_delivery_attempt, mark_delivery_success
from .core.tool_trace import current_tool_execution_ref
from .operations.telemetry import mark_effect_started, operation_span
from .steering import check_steer_boundary

if TYPE_CHECKING:
    from arclet.entari import MessageChain, Session

    from .guardrails.review import ReviewedMessage


def _usable_receipt(receipt: Any, *, onebot: bool) -> bool:
    native_id = getattr(receipt, "id", None)
    if not isinstance(native_id, str) or not (identifier := native_id.strip()):
        return False
    # The installed OneBot encoder stringifies the gateway's message_id.
    return not onebot or identifier.casefold() not in {"none", "null", "0"}


async def send_turn_transport(
    send: Callable[[], Awaitable[Any]],
    *,
    on_confirmed: Callable[[], None] | None = None,
) -> Any:
    from .questions.delivery import observe_question_receipts
    from .reminders.delivery import send_reminder_transport

    async def observed_send() -> Any:
        receipts = await send()
        if receipts and on_confirmed is not None:
            # Observe actual acknowledgement before a cancellable receipt-store
            # commit, so cancellation cannot erase an already delivered prefix.
            on_confirmed()
        await observe_question_receipts(receipts)
        return receipts

    return await send_reminder_transport(observed_send)


async def send_prepared_transport(
    session: Session, payload: str | MessageChain, state: DeliveryState | None, *,
    texts: Sequence[str], media: bool | int, text_message: bool | None,
    before_start: Callable[[], Awaitable[None] | None] | None, timeout: float, review: ReviewedMessage | None,
) -> None:
    """Use the same final approval and receipt boundary for paced and unpaced sends."""
    started = False
    confirmed = False

    def acknowledge() -> None:
        nonlocal confirmed
        confirmed = True
        if review is not None:
            review.confirmed = True
        if state is not None:
            mark_delivery_success(state, review.texts if review is not None else texts,
                                  media=media, text_message=text_message)

    async def native_send():
        nonlocal started
        check_steer_boundary()
        if review is not None:
            await review.claim()
            check_steer_boundary()
        if before_start is not None:
            validated = before_start()
            if validated is not None:
                await validated
                check_steer_boundary()
                if review is not None:
                    review.check_active()
        if review is not None:
            review.begin()
        started = True
        mark_effect_started()
        execution_ref = current_tool_execution_ref()
        correlation = {"chtholly.tool.execution_ref": execution_ref} if execution_ref else {}
        with operation_span("delivery", **correlation) as op:
            try:
                receipts = await session.send(payload)
                onebot = is_onebot(session.account)
                if any(not _usable_receipt(receipt, onebot=onebot) for receipt in receipts or ()):
                    raise DeliveryError("Transport returned no confirmed delivery receipt")
            except BaseException:
                op.finish_as("unknown")
                raise
            op.finish_as("confirmed" if receipts else "unknown")
            return receipts

    try:
        receipts = await asyncio.wait_for(send_turn_transport(native_send, on_confirmed=acknowledge), timeout=timeout)
        if not receipts:
            raise DeliveryError("Transport returned no confirmed delivery receipt")
    except BaseException:
        if started and not confirmed and state is not None:
            mark_delivery_attempt(state)
        raise
