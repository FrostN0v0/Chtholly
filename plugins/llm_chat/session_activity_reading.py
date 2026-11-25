"""Message-first conversation activity. Full audit is a separate, explicit view."""

from __future__ import annotations

import base64
import binascii
import json
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import and_, func, or_, select
from sqlalchemy.orm import load_only

from .activity_changes import ActivityChange, ActivityChangeState, _cursor as change_token, _decode as decode_change
from .companion_admin_projection import CompanionAdminError, utc
from .conversation_journal import reading as journal
from .conversation_journal.models import JournalMessage
from .models import AgentTurn, ChatScope, ContextSession
from .questions.models import PendingQuestion
from .questions.store import question_candidates
from .session_activity_turns import reading_turns

_KINDS = ("turn", "question", "message")
_CHANGE_PREFIX = "conversation."
_Position = tuple[datetime, str]


def _older_token(source: ContextSession, maximum: list[int], at: _Position, change_cursor: str, exhausted: int) -> str:
    value = ["conversation:1", source.scope_id, source.session_ref, maximum, utc(at[0]), at[1], change_cursor, exhausted]
    return base64.urlsafe_b64encode(json.dumps(value, separators=(",", ":")).encode()).decode().rstrip("=")


def _read_older(source: ContextSession, cursor: str) -> tuple[list[int], _Position, str, int]:
    try:
        if len(cursor) > 1500:
            raise ValueError
        data = base64.b64decode(cursor + "=" * (-len(cursor) % 4), altchars=b"-_", validate=True)
        version, scope, session, maximum, at, key, change_cursor, exhausted = json.loads(data)
        if (version, scope, session) != ("conversation:1", source.scope_id, source.session_ref):
            raise ValueError
        if (
            not isinstance(maximum, list) or len(maximum) != len(_KINDS)
            or any(type(item) is not int or not 0 <= item <= 2**63 - 1 for item in maximum)
            or not isinstance(key, str) or not 1 <= len(key) <= 500
            or key.partition(":")[0] not in _KINDS or not key.partition(":")[2]
            or not isinstance(change_cursor, str)
            or type(exhausted) is not int or not 0 <= exhausted < 16
        ):
            raise ValueError
        moment = datetime.fromisoformat(at)
        if moment.tzinfo is None:
            raise ValueError
        return maximum, (moment.astimezone(UTC).replace(tzinfo=None), key), change_cursor, exhausted
    except (ValueError, TypeError, binascii.Error, UnicodeError, RecursionError, OverflowError):
        raise CompanionAdminError("Invalid conversation cursor", code="invalid_cursor") from None


def _change_position(source: ContextSession, cursor: str, state: ActivityChangeState | None) -> tuple[int, bool]:
    if not cursor.startswith(_CHANGE_PREFIX):
        raise CompanionAdminError("Invalid conversation change cursor", code="invalid_cursor")
    position, epoch = decode_change(cursor.removeprefix(_CHANGE_PREFIX), source)
    return position, (
        state is None or epoch != state.epoch or not state.retained_after <= position <= state.last_id
    )


async def _keys(
    db: Any, source: ContextSession, maximum: list[int], position: _Position | None, limit: int, exhausted: int
) -> tuple[list[tuple[datetime, int, str, str]], int]:
    direct = select(AgentTurn.id, AgentTurn.turn_ref, AgentTurn.created_at).where(
        AgentTurn.session_id == source.id, AgentTurn.id <= maximum[0],
    )
    questions = select(PendingQuestion.id, PendingQuestion.question_ref, PendingQuestion.created_at).where(
        PendingQuestion.session_id == source.id, PendingQuestion.scope_id == source.scope_id,
        PendingQuestion.id <= maximum[1],
    )
    received, linked = journal.candidate_queries(source, maximum[2])
    keys = []
    branch_ends: dict[int, tuple[datetime, str]] = {}
    # Each branch contributes at most limit+1 *keys*. No branch can hide a newer
    # winner behind its own limit; version bodies/events are read after the merge.
    for index, (kind, query, model, ref_column) in enumerate((
        ("turn", direct, AgentTurn, AgentTurn.turn_ref),
        ("question", questions, PendingQuestion, PendingQuestion.question_ref),
        ("message", received, JournalMessage, JournalMessage.message_ref),
        ("message", linked, JournalMessage, JournalMessage.message_ref),
    )):
        if exhausted & (1 << index):
            continue
        if position is not None:
            stamp, last_key = position
            last_kind, _, last_ref = last_key.partition(":")
            if kind == last_kind:
                query = query.where(model.created_at <= stamp, or_(
                    model.created_at < stamp, and_(model.created_at == stamp, ref_column < last_ref),
                ))
            else:
                query = query.where(model.created_at <= stamp if kind < last_kind else model.created_at < stamp)
        rows = (await db.execute(query.order_by(model.created_at.desc(), ref_column.desc()).limit(limit + 1))).all()
        keys.extend((at, row_id, kind, ref) for row_id, ref, at in rows)
        if not rows:
            exhausted |= 1 << index
        elif len(rows) <= limit:
            _, ref, at = rows[-1]
            branch_ends[index] = (at, f"{kind}:{ref}")
    keys.sort(key=lambda item: (item[0], item[2], item[3]), reverse=True)
    if len(keys) > limit:
        at, _, kind, ref = keys[limit - 1]
        for index, last in branch_ends.items():
            if last >= (at, f"{kind}:{ref}"):
                exhausted |= 1 << index
    return keys[:limit + 1], exhausted


async def _deltas(db: Any, source: ContextSession, position: int, last_id: int, limit: int) -> list[Any]:
    # Use the bounded scope change stream: linked messages may have been received
    # elsewhere (or have no receive session). Their current membership is checked
    # at hydration, so a scope cursor never broadens what the pane can read.
    return list((await db.execute(
        select(ActivityChange.id, ActivityChange.kind, ActivityChange.ref, ActivityChange.session_id, ActivityChange.deleted)
        .where(ActivityChange.scope_id == source.scope_id, ActivityChange.id > position, ActivityChange.id <= last_id)
        .order_by(ActivityChange.id).limit(limit + 1)
    )).all())


async def conversation_reading_activity(
    session_ref: str, *, limit: int, cursor: str, after: str, session_factory: Any
) -> dict[str, Any]:
    if type(limit) is not int or not 1 <= limit <= 100:
        raise CompanionAdminError("Activity limit must be between 1 and 100")
    if cursor and after:
        raise CompanionAdminError("Older and change cursors cannot be combined", code="invalid_cursor")
    async with session_factory() as db:
        source = await db.scalar(select(ContextSession).options(load_only(
            ContextSession.id, ContextSession.session_ref, ContextSession.scope_id,
            ContextSession.purpose, ContextSession.reminder_task_ref,
        )).where(ContextSession.session_ref == session_ref.strip()))
        if source is None:
            raise CompanionAdminError("Unknown session_ref", code="session_not_found", status=404)
        if source.purpose != "chat" or source.reminder_task_ref:
            raise CompanionAdminError("Activity requires an ordinary conversation", code="invalid_activity_session")
        scope = await db.get(ChatScope, source.scope_id)
        if scope is None:
            raise CompanionAdminError("Unknown scope", code="scope_not_found", status=404)
        state = await db.get(ActivityChangeState, 1)
        last_id = state.last_id if state else 0
        current = _CHANGE_PREFIX + change_token(source, last_id, state.epoch) if state else ""
        page: dict[str, Any] = {
            "items": [], "next_cursor": None, "change_cursor": current, "removed_keys": [],
            "has_more_changes": False, "reset_required": False, "coverage": await journal.coverage(db),
        }
        removed: set[str] = set()
        refs: dict[str, list[str]] = {kind: [] for kind in _KINDS}
        ids: dict[str, list[int]] = {kind: [] for kind in _KINDS}
        if after:
            position, stale = _change_position(source, after, state)
            if stale or state is None:
                return {**page, "reset_required": True}
            rows = await _deltas(db, source, position, last_id, limit)
            more = len(rows) > limit
            if more:
                rows = rows[:limit]
                page["change_cursor"] = _CHANGE_PREFIX + change_token(source, rows[-1].id, state.epoch)
                page["has_more_changes"] = True
            for row in rows:
                if row.kind not in refs or (row.kind != "message" and row.session_id != source.id):
                    continue
                if row.deleted and row.session_id == source.id:
                    removed.add(f"{row.kind}:{row.ref}")
                if row.deleted and row.kind == "message" and row.session_id != source.id:
                    # A physically removed cross-session link cannot be reconstructed.
                    return {**page, "reset_required": True, "has_more_changes": False, "change_cursor": current}
                refs[row.kind].append(row.ref)
        else:
            if cursor:
                maximum, boundary, snapshot_change, exhausted = _read_older(source, cursor)
                if snapshot_change and _change_position(source, snapshot_change, state)[1]:
                    return {**page, "reset_required": True}
                page["change_cursor"] = snapshot_change
            else:
                maximum = list((await db.execute(select(*(
                    select(func.coalesce(func.max(model.id), 0)).scalar_subquery()
                    for model in (AgentTurn, PendingQuestion, JournalMessage)
                )))).one())
                boundary = None
                exhausted = 0
            keys, exhausted = await _keys(db, source, maximum, boundary, limit, exhausted)
            for _, row_id, kind, ref in keys[:limit]:
                ids[kind].append(row_id)
                refs[kind].append(ref)
            if len(keys) > limit:
                at, _, kind, ref = keys[limit - 1]
                page["next_cursor"] = _older_token(
                    source, maximum, (at, f"{kind}:{ref}"), page["change_cursor"], exhausted,
                )
        messages = await journal.messages(db, source, scope, ids=ids["message"], refs=refs["message"])
        turns = await reading_turns(db, source, scope, ids=ids["turn"], refs=refs["turn"])
        questions = await question_candidates(
            source, refs=list(set(refs["question"])), session_factory=session_factory
        ) if refs["question"] else []
        items = [*messages, *turns, *questions]
        by_key = {item["key"]: item for item in items}
        page["items"] = (
            [by_key[f"{kind}:{ref}"] for _, _, kind, ref in reversed(keys[:limit]) if f"{kind}:{ref}" in by_key]
            if not after else sorted(items, key=lambda item: (item["created_at"], item["key"]))
        )
        page["removed_keys"] = sorted(removed - by_key.keys())
        return page
