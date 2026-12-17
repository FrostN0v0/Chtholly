"""Capture finalized own-member input without replaying historical consumption."""

from __future__ import annotations

import json
from collections.abc import Mapping
from datetime import datetime

from entari_plugin_database import get_session
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from ..canonical_identity import resolve_canonical_owner
from ..participant_evidence import eligible_member_inputs, member_input_events, member_input_text
from ..core.media import sanitize_assistant_history
from ..core.types import JSONType
from ..group_knowledge.privacy import bind_personal_inputs, managed_turns
from ..models import AgentTurn, ChatScope, ContextSession, RelationshipEvidence
from .audit import create_extraction_event, utc_text
from .models import MemoryEvidence
from .sqlite import begin_sqlite_write, commit_memory_write
from ..temporal import turn_time_evidence

_ELIGIBLE_OUTCOMES = frozenset({"completed", "silent", "declined"})

async def capture_member_inputs(
    db, turn: AgentTurn, events, subject: str, owner: str, *, native_chat: bool = True,
) -> list[dict[str, object]]:
    """Bind each admitted own text to its exact input event, preserving repeated messages."""
    time_index = {item["event_ref"]: item for item in (await turn_time_evidence(db, [turn.id]))[turn.id]}
    candidates = [(json.loads(event.payload_json), event.event_ref) for event in events
                  if event.event_type == "user_input" and event.model_visible]
    captured = []
    for payload, author in eligible_member_inputs(events, turn.user_id if native_chat else ""):
        if author != subject:
            continue
        text = member_input_text(payload)
        if text is None:
            raise ValueError("Completed interaction has no recorded attributable user input")
        match = next((index for index, (stored, _) in enumerate(candidates) if stored == payload), None)
        if match is None:
            raise ValueError("Memory input has no exact host event")
        _, event_ref = candidates.pop(match)
        captured.append({"author_id": owner, "text": text, "time_evidence": time_index.get(event_ref, {
            "author_id": owner, "source_ref": event_ref, "event_ref": event_ref,
            "event_at": None, "observed_at": None, "applied_at": None, "timestamp_source": "unknown",
        })})
    return captured


async def enqueue_memory_evidence(
    *,
    turn_id: int,
    user_id: str,
    channel_id: str,
    persona_prompt: str,
    model: str,
    subject_user_id: str | None = None,
) -> bool:
    async with get_session() as db:
        # A concurrent canonical rebind must not land between attribution and insertion.
        await begin_sqlite_write(db)
        row = (await db.execute(
            select(AgentTurn, ChatScope, ContextSession)
            .join(ContextSession, ContextSession.id == AgentTurn.session_id)
            .join(ChatScope, ChatScope.id == ContextSession.scope_id)
            .where(AgentTurn.id == turn_id)
        )).one_or_none()
        if row is None:
            return False
        turn, scope, context_session = row
        if (
            turn.trigger_kind != "message" or context_session.purpose != "chat"
            or turn.status not in _ELIGIBLE_OUTCOMES
            or turn.finished_at is None
        ):
            return False
        owner = await resolve_canonical_owner(db, user_id, channel_id)
        subject = turn.user_id if subject_user_id is None else subject_user_id
        if not subject:
            return False
        if await resolve_canonical_owner(db, subject, channel_id) != owner or scope.channel_id != channel_id:
            raise ValueError("Memory evidence does not belong to the captured member and channel")
        key = (turn_id, subject)
        if await db.get(MemoryEvidence, key) is not None:
            return False
        # Legacy consumption is immutable, including canonicalized older source keys.
        # Recovery must never turn a processed relationship episode into reinforcement.
        consumed = list((await db.scalars(
            select(RelationshipEvidence).where(
                RelationshipEvidence.turn_id == turn_id,
                RelationshipEvidence.status == "processed",
            )
        )).all())
        for legacy in consumed:
            if legacy.subject_user_id == subject or (
                await resolve_canonical_owner(db, legacy.user_id, channel_id) == owner
                and legacy.subject_user_id == legacy.user_id
            ):
                return False
        events = await member_input_events(db, turn_id)
        host_attributed = any(
            isinstance(payload := json.loads(event.payload_json), Mapping) and "host_author" in payload
            for event in events if event.event_type == "user_input"
        )
        captured_inputs = await capture_member_inputs(db, turn, events, subject, owner)
        managed = (await managed_turns(db, [turn_id])).get(turn_id)
        if managed is not None:
            captured_inputs = await bind_personal_inputs(db, managed, subject, captured_inputs)
            if not captured_inputs:
                return False
        inputs = [str(item["text"]) for item in captured_inputs]
        if not inputs:
            if turn.trigger_kind == "message" and subject_user_id is None and not host_attributed:
                raise ValueError("Completed interaction is missing its user input event")
            return False
        decision_event = next((event for event in reversed(events) if event.event_type == "response_decision"), None)
        if decision_event is None:
            return False
        decision = json.loads(decision_event.payload_json)
        if not isinstance(decision, dict):
            raise ValueError("Recorded response decision is not an object")
        delivery = decision.get("actual_delivery")
        if not isinstance(delivery, dict):
            raise ValueError("Recorded response decision has no actual delivery evidence")
        confirmed, media = delivery.get("confirmed_deliveries"), delivery.get("media_messages")
        if any(type(value) is not int or value < 0 for value in (confirmed, media)):
            raise ValueError("Recorded response decision has invalid delivery counts")
        expected = {"silent": {"silent"}, "declined": {"declined"}, "completed": {"automatic", "delivered"}}
        if decision.get("outcome") not in expected[turn.status] or (turn.status == "silent") != (confirmed == 0):
            raise ValueError("Response decision does not match the finalized delivery outcome")
        if confirmed:
            for item in captured_inputs:
                timing = item["time_evidence"]
                if isinstance(timing, Mapping) and timing.get("source_fingerprint"):
                    item["relationship_eligible"] = True
        episode: dict[str, JSONType] = {
            "turn_id": turn_id,
            "subject_user_id": subject,
            # Pilot evidence hydrates from its checked source at claim time.
            "user": "\n\n".join(inputs) if managed is None else "",
            "assistant": sanitize_assistant_history(turn.final_text) if turn.final_text and managed is None else "",
            "outcome": turn.status,
            "delivered_media": media,
            "turn_created_at": utc_text(turn.created_at),
            "inputs": captured_inputs if managed is None else [{**item, "text": ""} for item in captured_inputs],
        }
        now = datetime.utcnow()
        try:
            event = await create_extraction_event(
                db, turn_id=turn_id, user_id=owner, subject_user_id=subject, model=model, queued_at=now,
            )
            db.add(MemoryEvidence(
                turn_id=turn_id,
                subject_user_id=subject,
                user_id=owner,
                channel_id=channel_id,
                persona_prompt=persona_prompt,
                payload_json=json.dumps(episode, ensure_ascii=False, separators=(",", ":")),
                event_id=event.id,
                queued_at=now,
            ))
            await commit_memory_write(db)
        except IntegrityError:
            await db.rollback()
            if await db.get(MemoryEvidence, key) is not None:
                return False
            raise
        return True


async def enqueue_participant_memory_evidence(*, turn_id: int, persona_prompt: str, model: str) -> int:
    """Capture only attributable real member inputs from a native chat turn."""
    async with get_session() as db:
        turn = await db.get(AgentTurn, turn_id)
        if turn is None or turn.trigger_kind != "message":
            return 0
        events = await member_input_events(db, turn_id)
        channel = await db.scalar(
            select(ChatScope.channel_id)
            .join(ContextSession, ContextSession.scope_id == ChatScope.id)
            .where(ContextSession.id == turn.session_id)
        )
        subjects = {author for _, author in eligible_member_inputs(
            events, turn.user_id,
        )}
    if channel is None:
        return 0
    count = 0
    for subject in sorted(subjects):
        count += await enqueue_memory_evidence(
            turn_id=turn_id, user_id=subject, subject_user_id=subject, channel_id=channel,
            persona_prompt=persona_prompt, model=model,
        )
    return count
