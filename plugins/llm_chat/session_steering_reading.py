"""Attribute applied supplements without widening journal membership."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import and_, case, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from .conversation_journal.models import JournalMessage, JournalMessageVersion, JournalTurnSource
from .models import AgentEvent, AgentTurn, ContextSession
from .temporal import utc_iso


def is_group_contribution() -> Any:
    return and_(
        AgentEvent.event_type == "group_contribution", AgentEvent.role == "user",
        AgentEvent.status == "applied", AgentEvent.model_visible.is_(False),
    )


@dataclass(frozen=True, slots=True)
class SteerReceipt:
    sequence: int
    at: datetime
    in_timeline: bool
    restricted: bool


_Receipts = dict[tuple[int, int, bool], SteerReceipt | None]


async def steer_receipts(db: AsyncSession, turn_ids: Sequence[int]) -> _Receipts:
    """Read receipt keys and native availability only, never the native message itself."""
    if not turn_ids:
        return {}
    event = aliased(AgentEvent)
    payload = case((func.json_valid(event.payload_json) == 1, event.payload_json), else_="{}")
    sequence = func.json_extract(payload, "$.steer_sequence")
    group = func.json_type(payload, "$.group_contribution") == "true"
    native_id = func.json_extract(payload, "$.source_message_id")
    member = or_(JournalMessage.receive_session_id == ContextSession.id, select(JournalTurnSource.id).where(
        JournalTurnSource.session_id == ContextSession.id, JournalTurnSource.message_id == JournalMessage.id,
    ).correlate(ContextSession, JournalMessage).exists())
    rows = await db.execute(select(
        event.turn_id, event.sequence, event.created_at, sequence, group,
        member & JournalMessageVersion.id.is_not(None),
        or_(JournalMessageVersion.deleted, JournalMessageVersion.no_save, JournalMessageVersion.edited),
    ).select_from(event).join(AgentTurn, AgentTurn.id == event.turn_id)
        .join(ContextSession, ContextSession.id == AgentTurn.session_id)
        .outerjoin(JournalMessage, and_(
            JournalMessage.scope_id == ContextSession.scope_id, JournalMessage.direction == "incoming",
            native_id != "", JournalMessage.native_message_id == native_id,
        ))
        .outerjoin(JournalMessageVersion, and_(
            JournalMessageVersion.message_id == JournalMessage.id, JournalMessageVersion.version == JournalMessage.version,
        ))
        .where(
            event.turn_id.in_(turn_ids), event.event_type == "steer_received", event.status == "received",
            event.model_visible.is_(False), func.json_type(payload, "$.steer_sequence") == "integer", sequence >= 2,
        ))
    receipts: _Receipts = {}
    for turn_id, position, at, steer_sequence, is_group, visible, restricted in rows:
        key = (turn_id, steer_sequence, bool(is_group))
        # Ambiguous receipts cannot establish a source or suppress another message.
        receipts[key] = None if key in receipts else SteerReceipt(
            position, at, bool(visible), bool(restricted),
        )
    return receipts


def paired_receipt(
    receipts: _Receipts, turn_id: int, sequence: object, event_sequence: int, *, group: bool,
) -> SteerReceipt | None:
    if type(sequence) is int and sequence >= 2:
        receipt = receipts.get((turn_id, sequence, group))
        if receipt is not None and receipt.sequence < event_sequence:
            return receipt
    return None


def input_source_timestamp(event_at: object, observed_at: object, fallback: object) -> str | None:
    return utc_iso(event_at) or utc_iso(observed_at) or utc_iso(fallback, naive_utc=True)


def project_applied_contribution(
    payload: Mapping[str, object], receipt: SteerReceipt, at: datetime,
) -> dict[str, object]:
    """Attach only reader metadata; native identifiers and references stay private."""
    source = payload.get("source_time")
    source = source if isinstance(source, Mapping) else {}
    return {
        "steer_sequence": payload.get("steer_sequence"), "speaker": payload.get("speaker"),
        "speaker_id": payload.get("speaker_id"), "content": payload.get("content"),
        "received_at": input_source_timestamp(source.get("event_at"), source.get("observed_at"), receipt.at),
        "applied_at": utc_iso(at, naive_utc=True), "reading_received_sequence": receipt.sequence,
        "reading_in_timeline": receipt.in_timeline,
    }
