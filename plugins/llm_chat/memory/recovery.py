"""Recover interrupted extraction and the finalization-before-enqueue crash window."""

from __future__ import annotations

import json
from datetime import datetime

from entari_plugin_database import get_session
from sqlalchemy import and_, exists, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from ..models import AgentEvent, AgentTurn, ChatScope, ContextSession, MigrationState
from .audit import update_extraction_events
from .evidence import enqueue_memory_evidence, enqueue_participant_memory_evidence
from .migration import MIGRATION_KEY
from .models import MemoryEvidence, MemoryOwner


async def recover_interrupted_extractions(db: AsyncSession, now: datetime) -> int:
    """Startup-only compensation in the caller's transaction, without commit."""
    rows = list((await db.scalars(select(MemoryEvidence).where(MemoryEvidence.status == "running"))).all())
    for evidence in rows:
        evidence.status = "pending"
        evidence.extraction_ref = ""
        evidence.claimed_at = None
        evidence.finished_at = None
        evidence.error = "Memory extraction interrupted before atomic commit"
        if evidence.event_id is None:
            raise ValueError("Interrupted memory evidence lacks extraction audit")
        await update_extraction_events(db, [evidence.event_id], status="pending", payload={
            "extraction_ref": "", "error": evidence.error, "started_at": None, "finished_at": None,
        })
    await db.execute(update(MemoryOwner).where(MemoryOwner.claim_ref != "").values(
        revision=MemoryOwner.revision + 1, claim_ref="", updated_at=now,
    ))
    return len(rows)


async def recover_unqueued_memory_evidence(model: str) -> int:
    async with get_session() as db:
        marker = await db.get(MigrationState, MIGRATION_KEY)
        if marker is None or marker.status != "completed":
            raise RuntimeError("Memory recovery requires a completed fact-memory migration")
        details = json.loads(marker.details_json)
        boundary = details.get("cutover_turn_id") if isinstance(details, dict) else None
        if type(boundary) is not int or boundary < 0:
            raise ValueError("Fact-memory recovery boundary is invalid")
    recovered = 0
    after_turn = boundary
    while True:
        async with get_session() as db:
            decision_recorded = exists().where(
                AgentEvent.turn_id == AgentTurn.id,
                AgentEvent.event_type == "response_decision",
            )
            rows = (await db.execute(
                select(AgentTurn.id, AgentTurn.user_id, ChatScope.channel_id)
                .join(ContextSession, ContextSession.id == AgentTurn.session_id)
                .join(ChatScope, ChatScope.id == ContextSession.scope_id)
                .where(
                    AgentTurn.id > after_turn,
                    or_(
                        and_(AgentTurn.trigger_kind == "message", ContextSession.purpose == "chat"),
                        and_(AgentTurn.trigger_kind == "autonomous", ContextSession.purpose == "companion"),
                    ),
                    AgentTurn.status.in_(("completed", "silent", "declined")),
                    AgentTurn.finished_at.is_not(None),
                    decision_recorded,
                ).order_by(AgentTurn.id).limit(128)
            )).all()
        if not rows:
            return recovered
        for turn_id, user_id, channel_id in rows:
            after_turn = turn_id
            async with get_session() as db:
                inputs = list((await db.scalars(select(AgentEvent.payload_json).where(
                    AgentEvent.turn_id == turn_id,
                    AgentEvent.event_type == "user_input",
                    AgentEvent.model_visible.is_(True),
                ))).all())
                if not inputs:
                    continue
                attributed = any(isinstance(payload := json.loads(raw), dict) and "host_author" in payload for raw in inputs)
                raw = await db.scalar(select(AgentEvent.payload_json).where(
                    AgentEvent.turn_id == turn_id,
                    AgentEvent.event_type == "context_snapshot",
                ).order_by(AgentEvent.sequence).limit(1))
            if raw is None:
                raise ValueError("Unqueued memory evidence lacks its captured persona")
            payload = json.loads(raw)
            persona = payload.get("persona") if isinstance(payload, dict) else None
            prompt = persona.get("prompt") if isinstance(persona, dict) else None
            if not isinstance(prompt, str):
                raise ValueError("Unqueued memory evidence has no usable captured persona")
            if attributed:
                recovered += await enqueue_participant_memory_evidence(
                    turn_id=turn_id, persona_prompt=prompt, model=model,
                )
            else:
                recovered += await enqueue_memory_evidence(
                    turn_id=turn_id, user_id=user_id, channel_id=channel_id, persona_prompt=prompt, model=model,
                )
