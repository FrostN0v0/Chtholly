"""Emit administrative change keys inside the owning reminder transaction."""

from __future__ import annotations

from typing import Any

from sqlalchemy import or_, and_, select

from ..models import AgentTurn, ChatScope, ReminderTask, ContextSession
from ..activity_changes import record_activity_change


async def record_reminder_change(db: Any, task_ref: str, *, sequence: int | None = None) -> None:
    source = (
        await db.execute(
            select(
                ChatScope.id, ReminderTask.source_turn_ref, ReminderTask.unified_user_id, ReminderTask.source_event_ref
            )
            .select_from(ReminderTask)
            .join(
                ChatScope,
                and_(
                    ChatScope.id == ReminderTask.source_scope_id,
                    ChatScope.platform == ReminderTask.platform,
                    ChatScope.account_id == ReminderTask.account_id,
                    or_(ReminderTask.source_channel_id == "", ChatScope.channel_id == ReminderTask.source_channel_id),
                ),
            )
            .where(ReminderTask.task_ref == task_ref)
        )
    ).one_or_none()
    if source is None:
        # Unassigned historical tasks have no authoritative scoped session feed.
        return
    scope_id, source_turn, user_id, source_message = source
    session_id = None
    if isinstance(source_turn, str) and len(source_turn) <= 19 and source_turn.isascii() and source_turn.isdecimal():
        turn_id = int(source_turn)
        if str(turn_id) == source_turn:
            session_id = await db.scalar(
                select(ContextSession.id)
                .join(AgentTurn, AgentTurn.session_id == ContextSession.id)
                .where(
                    ContextSession.scope_id == scope_id,
                    ContextSession.purpose == "chat",
                    AgentTurn.id == turn_id,
                    AgentTurn.user_id == user_id,
                    AgentTurn.trigger_kind != "scheduled",
                    or_(source_message == "", AgentTurn.trigger_message_id == source_message),
                )
            )
    await record_activity_change(db, scope_id=scope_id, session_id=session_id, kind="reminder", ref=task_ref)
    if sequence is not None:
        await record_activity_change(
            db, scope_id=scope_id, session_id=session_id, kind="reminder_occurrence", ref=f"{task_ref}:{sequence}"
        )
