"""Observe native acknowledgement in the existing transport, only during ask."""

from __future__ import annotations

import asyncio
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass

from . import store


@dataclass(slots=True)
class QuestionDelivery:
    question_ref: str
    confirmed: bool = False
    receipt_ids: tuple[str, ...] = ()
    closed: bool = False


_ACTIVE: ContextVar[QuestionDelivery | None] = ContextVar("llm_chat_question_delivery", default=None)


def question_is_sending() -> bool:
    """The persisted question and its outgoing labels must remain identical."""
    state = _ACTIVE.get()
    return state is not None and not state.closed


@contextmanager
def question_delivery_scope(question_ref: str):
    state = QuestionDelivery(question_ref)
    token = _ACTIVE.set(state)
    try:
        yield state
    finally:
        state.closed = True
        _ACTIVE.reset(token)


async def settle(operation):
    """Drain a finite transition under repeated cancellation, then propagate it."""
    task = asyncio.ensure_future(operation)
    cancelled = False
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            cancelled = True
    result = task.result()
    if cancelled:
        raise asyncio.CancelledError
    return result


async def observe_question_receipts(receipts: object) -> None:
    state = _ACTIVE.get()
    if state is None or state.closed or state.confirmed or not receipts:
        return
    ids = []
    for receipt in receipts if isinstance(receipts, (list, tuple)) else (receipts,):
        value = receipt.get("id") if isinstance(receipt, dict) else getattr(receipt, "id", None)
        if value is not None and 0 < len(str(value)) <= 300:
            ids.append(str(value))
    if not ids:
        return
    state.receipt_ids = tuple(ids[:16])

    async def persist_receipt():
        opened = await store.transition(state.question_ref, ("sending",), "open", receipts=list(state.receipt_ids))
        state.confirmed = opened

    await settle(persist_receipt())
