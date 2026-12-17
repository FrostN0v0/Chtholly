"""Shared delivery primitives for llm_chat tools."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Sequence

from arclet.entari import Session, MessageChain

from ..core.delivery import DeliveryState, DeliveryRejected, wait_for_delivery
from ..steering import check_steer_boundary
from ..guardrails import review_group_delivery
from ..group_delivery import send_group_delivery
from ..reply_record import resolve_group_reply
from ..reply_payload import quote_request, supports_reply
from ..transport import send_prepared_transport


async def send_with_delivery(
    session: Session,
    payload: str | MessageChain,
    state: DeliveryState | None,
    *,
    delay_seconds: float | None = None,
    texts: Sequence[str] = (),
    media: bool | int = False,
    text_message: bool | None = None,
    before_start: Callable[[], Awaitable[None] | None] | None = None,
    reply_to_ref: str | None = None,
) -> None:
    """Send one payload while recording delivery attempts and confirmations."""

    target = resolve_group_reply(session, reply_to_ref) if reply_to_ref is not None else None
    if target is not None:
        if not supports_reply(payload, session.account):
            raise DeliveryRejected("This platform cannot quote this standalone media")
        original_before_start = before_start

        async def verify_target() -> None:
            await target.verify_current()
            check_steer_boundary()
            if original_before_start is not None:
                validation = original_before_start()
                if validation is not None:
                    await validation

        before_start = verify_target
    reply_to_id = target.native_id if target is not None else None

    if await send_group_delivery(
        session,
        payload,
        state,
        delay_seconds=delay_seconds,
        texts=texts,
        media=media,
        text_message=text_message,
        before_start=before_start,
        reply_to_id=reply_to_id,
    ):
        return
    async with review_group_delivery(session, payload, texts, state, text_message=text_message) as review:
        if state is not None:
            await wait_for_delivery(state, delay_seconds)
        outgoing = review.content if review is not None else payload
        if reply_to_id is not None:
            outgoing = quote_request(outgoing, reply_to_id)
        await send_prepared_transport(
            session, outgoing, state, texts=texts, media=media,
            text_message=text_message, before_start=before_start, timeout=30.0, review=review,
        )
