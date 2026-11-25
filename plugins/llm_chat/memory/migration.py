"""One-time legacy evidence transfer, retaining the original crash-recovery boundary."""

from __future__ import annotations

import json
from datetime import datetime

from sqlalchemy import func, select, tuple_
from sqlalchemy.ext.asyncio import AsyncSession

from ..canonical_identity import resolve_canonical_owner
from ..models import AgentEvent, AgentTurn, MigrationState, RelationshipEvidence
from .audit import create_extraction_event, update_extraction_events
from .models import MemoryEvidence
from .store import ensure_memory_owner

MIGRATION_KEY = "fact_memory_v1"


async def migrate_memory_evidence(db: AsyncSession, now: datetime) -> dict[str, int]:
    """Transfer once, without committing or modifying any legacy evidence/audit.

    Processed rows become tombstones, never extraction work. Interrupted claims
    become pending with a new memory-only audit. The caller owns schema setup,
    transaction/marker serialization and the final commit.
    """
    marker = await db.get(MigrationState, MIGRATION_KEY)
    counts = {"pending": 0, "failed": 0, "running": 0, "processed": 0}
    if marker is not None:
        if marker.status != "completed":
            raise ValueError("Fact-memory migration has an incomplete marker")
        return counts
    legacy_marker = await db.get(MigrationState, "relationship_affect_v1")
    if legacy_marker is None:
        boundary = await db.scalar(select(func.max(AgentTurn.id))) or 0
    else:
        details = json.loads(legacy_marker.details_json)
        boundary = details.get("cutover_turn_id") if isinstance(details, dict) else None
        if type(boundary) is not int or boundary < 0:
            raise ValueError("Legacy fact-memory recovery boundary is invalid")
    after: tuple[int, str] | None = None
    while True:
        query = select(RelationshipEvidence).order_by(RelationshipEvidence.turn_id, RelationshipEvidence.subject_user_id).limit(128)
        if after is not None:
            query = query.where(tuple_(RelationshipEvidence.turn_id, RelationshipEvidence.subject_user_id) > after)
        rows = list((await db.scalars(query)).all())
        if not rows:
            break
        for row in rows:
            after = (row.turn_id, row.subject_user_id)
            if row.status not in counts:
                raise ValueError(f"Unsupported legacy memory evidence status: {row.status}")
            if await db.get(MemoryEvidence, after) is not None:
                raise ValueError("Fact-memory evidence exists without its completed migration marker")
            owner = await resolve_canonical_owner(db, row.user_id, row.channel_id)
            await ensure_memory_owner(db, owner, row.channel_id)
            status = "pending" if row.status == "running" else row.status
            error = "Legacy extraction interrupted before fact-memory cutover" if row.status == "running" else row.error
            event_id = None
            if status != "processed":
                legacy_event = await db.get(AgentEvent, row.event_id)
                model = "default"
                if legacy_event is not None:
                    payload = json.loads(legacy_event.payload_json)
                    configured = payload.get("model") if isinstance(payload, dict) else None
                    if isinstance(configured, str) and configured:
                        model = configured
                event = await create_extraction_event(
                    db, turn_id=row.turn_id, user_id=owner, subject_user_id=row.subject_user_id,
                    model=model, queued_at=row.queued_at,
                )
                await update_extraction_events(db, [event.id], status=status, payload={
                    "legacy_event_id": row.event_id, "error": error or None,
                })
                event_id = event.id
            db.add(MemoryEvidence(
                turn_id=row.turn_id,
                subject_user_id=row.subject_user_id,
                user_id=owner,
                channel_id=row.channel_id,
                persona_prompt=row.persona_prompt,
                payload_json=row.payload_json,
                event_id=event_id,
                status=status,
                attempts=row.attempts,
                queued_at=row.queued_at,
                finished_at=row.finished_at if status == "processed" else None,
                error=error,
            ))
            counts[row.status] += 1
        await db.flush()
    db.add(MigrationState(
        key=MIGRATION_KEY,
        status="completed",
        details_json=json.dumps({
            "cutover_turn_id": boundary,
            "processed_replayed": False,
            "transferred": counts,
        }, separators=(",", ":")),
        updated_at=now,
    ))
    await db.flush()
    return counts
