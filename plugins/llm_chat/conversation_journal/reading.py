"""Key selection and bounded, audit-free journal reads for the conversation pane."""

import json
from typing import Any

from sqlalchemy import and_, func, or_, select
from sqlalchemy.orm import aliased, defer

from ..companion_admin_projection import utc
from ..models import AgentEvent, ChatScope, ContextSession
from .models import JournalCollectionState, JournalMessage, JournalMessageVersion, JournalReceiptBinding, JournalTurnSource
from .store import _membership, _project_rows, journal_ready


def candidate_queries(source: ContextSession, maximum: int) -> tuple[Any, Any]:
    """Separate indexed receive-session and exact-link membership before sorting."""
    base = select(JournalMessage.id, JournalMessage.message_ref, JournalMessage.created_at).where(
        # Keep SQLite on the receive-session or exact-link index, not the
        # whole-scope time index. Scope is still checked for every candidate.
        JournalMessage.scope_id + 0 == source.scope_id,
        JournalMessage.id <= maximum,
        select(JournalMessageVersion.id).where(
            JournalMessageVersion.message_id == JournalMessage.id,
            JournalMessageVersion.version == JournalMessage.version,
        ).correlate(JournalMessage).exists(),
    )
    received = base.where(JournalMessage.receive_session_id == source.id)
    linked = base.where(
        JournalMessage.receive_session_id.is_distinct_from(source.id),
        JournalMessage.id.in_(select(JournalTurnSource.message_id).where(JournalTurnSource.session_id == source.id)),
    )
    return received, linked


async def messages(
    db: Any, source: ContextSession, scope: ChatScope, *, ids: list[int] | None = None, refs: list[str] | None = None
) -> list[dict[str, Any]]:
    """Hydrate selected message revisions, never admission histories or batch sources."""
    if not ids and not refs:
        return []
    rows = (await db.execute(
        select(
            JournalMessage, JournalMessageVersion,
            func.substr(JournalMessageVersion.content, 1, 800), func.length(JournalMessageVersion.content),
        )
        .options(defer(JournalMessageVersion.content))
        .join(JournalMessageVersion, and_(
            JournalMessageVersion.message_id == JournalMessage.id,
            JournalMessageVersion.version == JournalMessage.version,
        ))
        .where(
            JournalMessage.scope_id == source.scope_id, _membership(source),
            JournalMessage.id.in_(ids) if ids else JournalMessage.message_ref.in_(refs or []),
        )
    )).all()
    return await _project_rows(
        db, source, scope, [(msg, version) for msg, version, _, _ in rows], reading=True,
        previews={version.id: (preview, int(chars)) for _, version, preview, chars in rows},
    )


async def coverage(db: Any) -> dict[str, object]:
    """Collection facts, without counting or exposing another session's receive gaps."""
    state = await db.get(JournalCollectionState, 1)
    return {
        "collection_started_at": utc(state.started_at) if state else None,
        "archive_complete": False,
        "legacy_complete": False,
        "legacy_scores_available": False,
        "status": "collecting" if state and journal_ready() else "not_ready",
        "gaps": json.loads(state.gaps_json) if state else [],
    }


async def event_coverage(
    db: Any, source: ContextSession, event_ids: list[int]
) -> tuple[set[int], dict[int, int]]:
    """Find authoritative journal copies or restrictions for selected event keys only."""
    if not event_ids:
        return set(), {}
    current = aliased(JournalMessageVersion)
    rows = (await db.execute(
        select(
            AgentEvent.id, JournalMessage.id, JournalMessage.direction,
            current.content_available, current.deleted, current.edited, current.no_save,
        )
        .select_from(AgentEvent)
        .join(JournalTurnSource, and_(
            JournalTurnSource.event_id == AgentEvent.id, JournalTurnSource.turn_id == AgentEvent.turn_id,
        ))
        .join(JournalMessage, JournalMessage.id == JournalTurnSource.message_id)
        .join(JournalMessageVersion, and_(
            JournalMessageVersion.id == JournalTurnSource.version_id,
            JournalMessageVersion.message_id == JournalMessage.id,
        ))
        .join(current, and_(current.message_id == JournalMessage.id, current.version == JournalMessage.version))
        .where(
            AgentEvent.id.in_(event_ids), JournalTurnSource.session_id == source.id,
            JournalMessage.scope_id == source.scope_id,
            or_(
                and_(AgentEvent.event_type == "user_input", JournalMessage.direction == "incoming", JournalTurnSource.relation == "input"),
                and_(
                    AgentEvent.event_type == "message_delivery", JournalMessage.direction == "outgoing",
                    JournalTurnSource.relation == "delivery",
                    select(JournalReceiptBinding.id).where(
                        JournalReceiptBinding.event_id == AgentEvent.id,
                        JournalReceiptBinding.scope_id == source.scope_id,
                        JournalReceiptBinding.turn_id == JournalTurnSource.turn_id,
                        JournalReceiptBinding.session_id == source.id,
                        JournalReceiptBinding.native_message_id == JournalMessage.native_message_id,
                        JournalReceiptBinding.fingerprint == JournalMessageVersion.fingerprint,
                    ).correlate(AgentEvent, JournalTurnSource, JournalMessage, JournalMessageVersion).exists(),
                ),
            ),
        )
    )).all()
    authoritative: set[int] = set()
    receipts: dict[int, set[int]] = {}
    for event_id, message_id, direction, available, deleted, edited, no_save in rows:
        if deleted or edited or no_save or (direction == "incoming" and available):
            authoritative.add(event_id)
        if direction == "outgoing" and available:
            receipts.setdefault(event_id, set()).add(message_id)
    return authoritative, {event_id: len(messages) for event_id, messages in receipts.items()}


async def linked_directions(db: Any, source: ContextSession, turn_ids: list[int]) -> dict[int, set[str]]:
    if not turn_ids:
        return {}
    rows = (await db.execute(
        select(JournalTurnSource.turn_id, JournalMessage.direction).distinct()
        .join(JournalMessage, JournalMessage.id == JournalTurnSource.message_id)
        .where(
            JournalTurnSource.turn_id.in_(turn_ids), JournalTurnSource.session_id == source.id,
            JournalMessage.scope_id == source.scope_id,
        )
    )).all()
    directions: dict[int, set[str]] = {}
    for turn_id, direction in rows:
        directions.setdefault(turn_id, set()).add(direction)
    return directions
