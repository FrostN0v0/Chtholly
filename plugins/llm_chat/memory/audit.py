"""Administrator-only extraction audit in the same transaction as memory writes."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from datetime import datetime

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from ..activity_changes import record_turn_change
from ..core.types import JSONType
from ..models import AgentEvent
from .types import MemoryBatch


def utc_text(moment: datetime) -> str:
    return moment.isoformat(timespec="milliseconds") + "Z"


def pending_payload(*, turn_id: int, model: str, queued_at: datetime) -> dict[str, JSONType]:
    return {
        "extraction_ref": "",
        "evidence_turn_ids": [turn_id],
        "model": model,
        "error": None,
        "started_at": None,
        "finished_at": None,
        "queued_at": utc_text(queued_at),
    }


async def create_extraction_event(
    db: AsyncSession,
    *,
    turn_id: int,
    user_id: str,
    subject_user_id: str,
    model: str,
    queued_at: datetime,
) -> AgentEvent:
    sequence = (await db.scalar(
        select(func.max(AgentEvent.sequence)).where(AgentEvent.turn_id == turn_id)
    ) or 0) + 1
    event = AgentEvent(
        turn_id=turn_id,
        sequence=sequence,
        event_type="memory_extraction",
        role="assistant",
        payload_json=json.dumps({
            **pending_payload(turn_id=turn_id, model=model, queued_at=queued_at),
            "subject_user_id": subject_user_id,
            "owner_user_id": user_id,
        }, ensure_ascii=False, separators=(",", ":")),
        status="pending",
        effect="none",
        model_visible=False,
        created_at=queued_at,
    )
    db.add(event)
    await db.flush()
    await record_turn_change(db, turn_id)
    return event


def extraction_payload(
    batch: MemoryBatch,
    *,
    error: str | None = None,
    finished_at: datetime | None = None,
    changes: Mapping[str, JSONType] | None = None,
) -> dict[str, JSONType]:
    return {
        "extraction_ref": batch.extraction_ref,
        "owner_user_id": batch.user_id,
        "owner_revision": batch.revision,
        "evidence_turn_ids": list(batch.turn_ids),
        "model": batch.model,
        "error": error,
        "started_at": utc_text(batch.started_at),
        "finished_at": utc_text(finished_at) if finished_at is not None else None,
        "queued_at": utc_text(batch.queued_at),
        "changes": dict(changes or {}),
    }


async def update_extraction_events(
    db: AsyncSession,
    event_ids: Sequence[int],
    *,
    status: str,
    payload: Mapping[str, JSONType],
    duration_ms: int = 0,
) -> None:
    events = list((await db.scalars(
        select(AgentEvent).where(AgentEvent.id.in_(event_ids), AgentEvent.event_type == "memory_extraction")
    )).all())
    if len(events) != len(set(event_ids)):
        raise ValueError("Memory extraction audit is missing or belongs to a different event type")
    changed_turns = set()
    for event in events:
        previous = json.loads(event.payload_json)
        if not isinstance(previous, dict):
            raise ValueError("Memory extraction audit payload is not an object")
        event.status = status
        event.effect = "state_updated" if status == "succeeded" else "none"
        event.payload_json = json.dumps({**previous, **payload}, ensure_ascii=False, separators=(",", ":"))
        event.duration_ms = max(0, duration_ms)
        event.model_visible = False
        changed_turns.add(event.turn_id)
    for turn_id in sorted(changed_turns):
        await record_turn_change(db, turn_id)
