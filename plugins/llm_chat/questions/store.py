"""Short transactions own every suspension, receipt and answer transition."""

from __future__ import annotations

import json
from typing import Any
from datetime import datetime, timedelta
from contextlib import asynccontextmanager

from sqlalchemy import or_, and_, case, func, text, select
from sqlalchemy.orm import defer, aliased
from entari_plugin_database import Base, get_session

from .models import OWNED_TABLES, QuestionTask, QuestionAnswer, PendingQuestion
from ..models import AgentTurn, ChatScope, AgentEvent, ContextSession, ScopePersonaSelection, SessionPersonaSnapshot
from .checkpoint import safe_value, merge_checkpoint
from ..activity_changes import record_activity_change

WAITING = ("intent", "sending", "open", "answered", "resuming")
_INITIALIZED = False


def question_store_initialized() -> bool:
    return _INITIALIZED


@asynccontextmanager
async def transaction(session_factory=None):
    async with (session_factory or get_session)() as db:
        if db.get_bind().dialect.name == "sqlite":
            await db.execute(text("BEGIN IMMEDIATE"))
        try:
            yield db
            await db.commit()
        except BaseException:
            await db.rollback()
            raise


async def changed(db, row: PendingQuestion, *, now: datetime | None = None):
    row.revision += 1
    row.updated_at = now or datetime.utcnow()
    await record_activity_change(
        db, scope_id=row.scope_id, session_id=row.session_id, kind="question", ref=row.question_ref
    )


async def initialize_question_store(*, session_factory=None, now: datetime | None = None) -> None:
    """Waiting receipts survive restart; in-flight sends/generations never replay."""
    global _INITIALIZED
    _INITIALIZED = False
    moment = now or datetime.utcnow()
    async with transaction(session_factory) as db:
        connection = await db.connection()
        await connection.run_sync(
            lambda conn: Base.metadata.create_all(conn, tables=list(OWNED_TABLES), checkfirst=True)
        )
        rows = (await db.scalars(select(PendingQuestion).where(PendingQuestion.status.in_(WAITING)))).all()
        for row in rows:
            task = await db.scalar(select(QuestionTask).where(QuestionTask.task_ref == row.task_ref))
            if row.expires_at <= moment:
                row.status = "expired"
            elif row.status in {"intent", "sending", "resuming"}:
                row.status = "unknown"
            elif not await _current(db, row, task):
                row.status = "cancelled"
            else:
                continue
            if task is not None:
                task.status = row.status
                task.revision += 1
            await changed(db, row, now=moment)
    _INITIALIZED = True


async def _stored_persona_key(db, scope_id: int, session_id: int) -> str | None:
    selected = await db.get(ScopePersonaSelection, scope_id)
    if selected is not None:
        return selected.persona_key
    snapshot = await db.get(SessionPersonaSnapshot, session_id)
    if snapshot is None:
        return None
    value = json.loads(snapshot.snapshot_json)
    key = value.get("key") if isinstance(value, dict) else None
    return key if isinstance(key, str) and key else None


async def _inputs_current(db, scope_id: int, checkpoint: dict[str, Any]) -> bool:
    from ..conversation_journal.runtime import source_is_current

    for source in checkpoint.get("input_sources", []):
        if not await source_is_current(scope_id, source, db=db):
            return False
    return True


async def _current(db, row, task) -> bool:
    session = await db.get(ContextSession, row.session_id)
    persona_key = await _stored_persona_key(db, row.scope_id, row.session_id)
    reset = await db.scalar(
        select(ContextSession.id)
        .where(
            ContextSession.scope_id == row.scope_id,
            ContextSession.id >= row.session_id,
            ContextSession.purpose == "chat",
            ContextSession.status == "sealed",
        )
        .limit(1)
    )
    allowed = session is not None and (
        session.status == "active"
        or (
            session.status == "closed"
            and session.close_reason
            in {"runtime_change", "turn_limit", "idle", "context_budget", "manual_rollover", "webui_rollover"}
        )
    )
    return bool(
        task is not None
        and (task.scope_id, task.user_id, task.platform_user_id) == (row.scope_id, row.user_id, row.platform_user_id)
        and allowed
        and session.purpose == "chat"
        and session.scope_id == row.scope_id
        and reset is None
        and session.persona_hash == task.persona_hash
        and persona_key is not None
        and persona_key == task.persona_key
        and await _inputs_current(db, row.scope_id, json.loads(task.checkpoint_json))
    )


async def create_intent(
    *,
    access,
    platform_user_id: str,
    text_value: str,
    options: list[str],
    allow_free_text: bool,
    checkpoint: dict[str, object],
    expiry_hours: int = 24,
    session_factory=None,
) -> tuple[QuestionTask, PendingQuestion, bool]:
    if not access.raw_user_text.strip() and not access.task_ref:
        raise ValueError("ask requires genuine member-authorized work")
    if not platform_user_id or not access.user_id or access.trigger_kind not in {"message", "question_answer"}:
        raise ValueError("ask requires a real current member, not a scheduled or autonomous principal")
    if type(expiry_hours) is not int:
        raise ValueError("Invalid question expiry")
    async with transaction(session_factory) as db:
        turn = await db.get(AgentTurn, access.turn_id)
        existing = await db.scalar(select(PendingQuestion).where(PendingQuestion.source_turn_id == access.turn_id))
        if existing is None and turn is not None and turn.trigger_message_id:
            existing = await db.scalar(
                select(PendingQuestion).where(
                    PendingQuestion.scope_id == access.scope_id,
                    PendingQuestion.user_id == access.user_id,
                    PendingQuestion.platform_user_id == platform_user_id,
                    PendingQuestion.source_message_id == turn.trigger_message_id,
                )
            )
        if existing is not None:
            task = await db.scalar(select(QuestionTask).where(QuestionTask.task_ref == existing.task_ref))
            if (existing.scope_id, existing.user_id, existing.platform_user_id) != (
                access.scope_id, access.user_id, platform_user_id,
            ):
                raise ValueError("Question belongs to another member or conversation")
            if task is None:
                raise ValueError("Question task is missing")
            return task, existing, False
        session = await db.get(ContextSession, access.session_id)
        persona_key = await _stored_persona_key(db, access.scope_id, access.session_id)
        if (
            turn is None
            or turn.session_id != access.session_id
            or turn.user_id != access.user_id
            or session is None
            or session.scope_id != access.scope_id
            or session.status != "active"
            or persona_key is None
        ):
            raise ValueError("Question identity/session is no longer current")
        input_payloads = await db.scalars(
            select(AgentEvent.payload_json).where(AgentEvent.turn_id == turn.id, AgentEvent.event_type == "user_input")
        )
        sources = [source for payload in input_payloads if (source := json.loads(payload).get("journal_source"))]
        if sources:
            checkpoint = {**checkpoint, "input_sources": sources}
            if not await _inputs_current(db, access.scope_id, checkpoint):
                raise ValueError("Question work includes a withdrawn or edited input")
        if access.task_ref:
            task = await db.scalar(select(QuestionTask).where(QuestionTask.task_ref == access.task_ref))
            if (
                task is None
                or task.scope_id != access.scope_id
                or task.user_id != access.user_id
                or task.platform_user_id != platform_user_id
                or task.status != "running"
                or task.session_id != access.session_id
                or task.persona_key != persona_key
                or task.persona_hash != session.persona_hash
            ):
                raise ValueError("Question task authorization is no longer current")
            bound = await db.scalar(select(PendingQuestion.id).where(
                PendingQuestion.task_ref == task.task_ref,
                PendingQuestion.resume_turn_id == turn.id,
                PendingQuestion.answer_message_id == turn.trigger_message_id,
                PendingQuestion.status == "resuming",
            ))
            if bound is None:
                raise ValueError("Question task belongs to another continuation turn")
            previous = json.loads(task.checkpoint_json)
            if not await _inputs_current(db, access.scope_id, previous):
                raise ValueError("Question work includes a withdrawn or edited input")
            task.checkpoint_json = json.dumps(merge_checkpoint(previous, checkpoint), ensure_ascii=False)
            task.authorized_work = access.authorized_work or task.authorized_work or task.original_work
        else:
            if len(access.authorized_work or access.raw_user_text) > 64000:
                raise ValueError("Original authorized work exceeds checkpoint size")
            task = QuestionTask(
                scope_id=access.scope_id,
                session_id=access.session_id,
                user_id=access.user_id,
                platform_user_id=platform_user_id,
                original_turn_id=access.turn_id,
                original_work=access.authorized_work or access.raw_user_text,
                authorized_work=access.authorized_work or access.raw_user_text,
                persona_key=persona_key,
                persona_hash=session.persona_hash,
                checkpoint_json=json.dumps(checkpoint, ensure_ascii=False),
            )
            db.add(task)
            await db.flush()
        # A single respondent can have multiple unrelated suspended tasks; only an exact
        # reply or an unambiguous explicit answer may choose one, never latest-wins.
        task.status = "waiting_input"
        task.revision += 1
        row = PendingQuestion(
            task_ref=task.task_ref,
            scope_id=access.scope_id,
            session_id=access.session_id,
            user_id=access.user_id,
            platform_user_id=platform_user_id,
            source_turn_id=access.turn_id,
            source_message_id=turn.trigger_message_id or None,
            text=text_value,
            options_json=json.dumps(options, ensure_ascii=False),
            allow_free_text=allow_free_text,
            expires_at=datetime.utcnow() + timedelta(hours=expiry_hours),
        )
        db.add(row)
        await db.flush()
        await record_activity_change(
            db, scope_id=row.scope_id, session_id=row.session_id, kind="question", ref=row.question_ref
        )
        return task, row, True


async def transition(
    question_ref: str,
    expected: tuple[str, ...],
    status: str,
    *,
    receipts: list[str] | None = None,
    checkpoint: dict[str, object] | None = None,
    session_factory=None,
) -> bool:
    async with transaction(session_factory) as db:
        row = await db.scalar(select(PendingQuestion).where(PendingQuestion.question_ref == question_ref))
        if row is None or row.status not in expected:
            return False
        row.status = status
        if receipts is not None:
            row.receipts_json = json.dumps(receipts)
        task = await db.scalar(select(QuestionTask).where(QuestionTask.task_ref == row.task_ref))
        if task is not None:
            task.status = "waiting_input" if status == "open" else status
            if checkpoint is not None:
                task.checkpoint_json = json.dumps(
                    merge_checkpoint(json.loads(task.checkpoint_json), checkpoint), ensure_ascii=False
                )
            task.revision += 1
        await changed(db, row)
        return True


async def pending_for(
    *,
    platform: str,
    account_id: str,
    channel_id: str,
    user_id: str,
    platform_user_id: str,
    session_factory=None,
    now=None,
) -> list[PendingQuestion]:
    moment = now or datetime.utcnow()
    async with transaction(session_factory) as db:
        scope_id = await db.scalar(
            select(ChatScope.id).where(
                ChatScope.platform == platform, ChatScope.account_id == account_id, ChatScope.channel_id == channel_id
            )
        )
        if scope_id is None:
            return []
        rows = (
            await db.scalars(
                select(PendingQuestion)
                .where(
                    PendingQuestion.scope_id == scope_id,
                    PendingQuestion.user_id == user_id,
                    PendingQuestion.platform_user_id == platform_user_id,
                    PendingQuestion.status.in_(("open", "answered")),
                )
                .order_by(PendingQuestion.id.desc())
                .limit(32)
            )
        ).all()
        result = []
        for row in rows:
            task = await db.scalar(select(QuestionTask).where(QuestionTask.task_ref == row.task_ref))
            if row.expires_at <= moment or not await _current(db, row, task):
                row.status = "expired" if row.expires_at <= moment else "cancelled"
                if task is not None:
                    task.status = row.status
                await changed(db, row, now=moment)
            else:
                result.append(row)
        return result


async def accept_answer(
    question_ref: str,
    *,
    user_id: str,
    platform_user_id: str,
    message_id: str,
    answer: str,
    source_revision: str = "",
    selected_option: str = "",
    has_image: bool = False,
    journal_source: dict[str, object] | None = None,
    session_factory=None,
) -> bool:
    if not message_id or (not answer and not has_image) or len(answer) > 32000:
        return False
    async with transaction(session_factory) as db:
        row = await db.scalar(select(PendingQuestion).where(PendingQuestion.question_ref == question_ref))
        if (
            row is None
            or row.status not in {"open", "answered"}
            or row.user_id != user_id
            or row.platform_user_id != platform_user_id
            or row.expires_at <= datetime.utcnow()
        ):
            return False
        task = await db.scalar(select(QuestionTask).where(QuestionTask.task_ref == row.task_ref))
        if not await _current(db, row, task):
            row.status = "cancelled"
            await changed(db, row)
            return False
        if journal_source:
            from ..conversation_journal.runtime import source_is_current

            if not await source_is_current(row.scope_id, journal_source, db=db):
                return False
        duplicate = await db.scalar(
            select(QuestionAnswer.id).where(
                QuestionAnswer.scope_id == row.scope_id,
                QuestionAnswer.platform_user_id == platform_user_id,
                QuestionAnswer.message_id == message_id,
            )
        )
        if duplicate is not None:
            return False
        if row.answer_message_id:
            previous = await db.scalar(
                select(QuestionAnswer).where(
                    QuestionAnswer.question_ref == question_ref,
                    QuestionAnswer.message_id == row.answer_message_id,
                    QuestionAnswer.platform_user_id == platform_user_id,
                )
            )
            if previous is not None:
                previous.status = "superseded"
        db.add(
            QuestionAnswer(
                question_ref=question_ref,
                scope_id=row.scope_id,
                user_id=user_id,
                platform_user_id=platform_user_id,
                message_id=message_id,
                source_revision=source_revision,
                answer_text=answer,
                selected_option=selected_option,
                answer_has_image=has_image,
            )
        )
        row.status, row.answer_text, row.answer_message_id = "answered", answer, message_id
        row.selected_option = selected_option
        row.answer_has_image = has_image
        row.answer_journal_source_json = json.dumps(journal_source or {}, ensure_ascii=False)
        row.answer_source_revision, row.answered_at = source_revision, datetime.utcnow()
        await changed(db, row)
        return True


async def load_resume(question_ref: str, *, message_id: str, session_factory=None):
    async with transaction(session_factory) as db:
        row = await db.scalar(select(PendingQuestion).where(PendingQuestion.question_ref == question_ref))
        if row is None or row.status != "answered" or row.answer_message_id != message_id:
            return None
        task = await db.scalar(select(QuestionTask).where(QuestionTask.task_ref == row.task_ref))
        if row.expires_at <= datetime.utcnow() or not await _current(db, row, task):
            row.status = "expired" if row.expires_at <= datetime.utcnow() else "cancelled"
            await changed(db, row)
            return None
        checkpoint = json.loads(task.checkpoint_json)
        effects = checkpoint.get("effects", [])
        refs = [item["execution_ref"] for item in effects if isinstance(item, dict) and item.get("execution_ref")]
        if refs:
            lineage = (
                await db.execute(
                    select(PendingQuestion.source_turn_id, PendingQuestion.resume_turn_id).where(
                        PendingQuestion.task_ref == task.task_ref
                    )
                )
            ).all()
            turn_ids = {task.original_turn_id, *(value for pair in lineage for value in pair if value is not None)}
            events = (
                await db.scalars(
                    select(AgentEvent)
                    .join(AgentTurn, AgentTurn.id == AgentEvent.turn_id)
                    .join(ContextSession, ContextSession.id == AgentTurn.session_id)
                    .where(
                        ContextSession.scope_id == row.scope_id,
                        AgentTurn.user_id == row.user_id,
                        AgentEvent.turn_id.in_(turn_ids),
                        AgentEvent.event_type == "tool_result",
                        AgentEvent.execution_ref.in_(refs[:256]),
                    )
                )
            ).all()
            updates = {event.execution_ref: event for event in events}
            refreshed = False
            for fact in effects:
                event = updates.get(fact.get("execution_ref")) if isinstance(fact, dict) else None
                if event is None:
                    continue
                payload = json.loads(event.payload_json)
                try:
                    result = safe_value(payload.get("context_result", payload.get("result", {})))
                except ValueError:
                    result = {"result_available": False, "reason": "Stored result exceeds safe checkpoint limits"}
                effect = "unknown" if fact.get("effect") == "unknown" and event.status != "succeeded" else event.effect
                if fact.get("status") != event.status or fact.get("effect") != effect or fact.get("result") != result:
                    fact.update(status=event.status, effect=effect, result=result)
                    refreshed = True
            if refreshed:
                task.checkpoint_json = json.dumps(checkpoint, ensure_ascii=False)
                task.revision += 1
                await changed(db, row)
        return task, row


async def bind_resume(
    question_ref: str,
    *,
    turn_id: int,
    scope_id: int,
    session_id: int,
    user_id: str,
    platform_user_id: str,
    message_id: str,
    source_revision: str,
    session_factory=None,
) -> None:
    async with transaction(session_factory) as db:
        row = await db.scalar(select(PendingQuestion).where(PendingQuestion.question_ref == question_ref))
        task = await db.scalar(select(QuestionTask).where(QuestionTask.task_ref == row.task_ref)) if row else None
        turn = await db.get(AgentTurn, turn_id)
        current = await db.get(ContextSession, session_id)
        if (
            row is None
            or row.status != "answered"
            or row.scope_id != scope_id
            or row.user_id != user_id
            or row.platform_user_id != platform_user_id
            or row.answer_message_id != message_id
            or row.answer_source_revision != source_revision
            or turn is None
            or turn.user_id != user_id
            or turn.session_id != session_id
            or turn.trigger_message_id != message_id
            or current is None
            or current.scope_id != scope_id
            or current.status != "active"
            or task is None
            or current.persona_hash != task.persona_hash
            or row.expires_at <= datetime.utcnow()
            or not await _current(db, row, task)
        ):
            raise ValueError("Question resume is no longer authorized")
        journal_source = json.loads(row.answer_journal_source_json)
        if journal_source:
            from ..conversation_journal.runtime import source_is_current

            if not await source_is_current(row.scope_id, journal_source, db=db):
                raise ValueError("Question answer was edited or deleted before generation")
        row.status, row.resume_turn_id = "resuming", turn_id
        if row.answer_text:
            task.authorized_work = (task.authorized_work or task.original_work) + "\n\n" + row.answer_text
        clarification = {"question": row.text, "answer": row.answer_text, "selected_option": row.selected_option}
        continuation: dict[str, object] = {"previous_clarifications": [clarification]}
        if journal_source:
            continuation["input_sources"] = [journal_source]
        task.checkpoint_json = json.dumps(
            merge_checkpoint(json.loads(task.checkpoint_json), continuation), ensure_ascii=False,
        )
        task.status = "running"
        task.session_id = session_id
        task.revision += 1
        await changed(db, row)


async def finish_resume(question_ref: str, status: str, *, session_factory=None):
    async with transaction(session_factory) as db:
        row = await db.scalar(select(PendingQuestion).where(PendingQuestion.question_ref == question_ref))
        if row is None or row.status != "resuming":
            return
        row.status = "resumed" if status in {"completed", "silent", "declined", "waiting_input"} else "unknown"
        task = await db.scalar(select(QuestionTask).where(QuestionTask.task_ref == row.task_ref))
        if task is not None and task.status == "running":
            task.status = "completed" if status in {"completed", "silent", "declined"} else "unknown"
            task.revision += 1
        await changed(db, row)


async def cancel_questions(
    *, scope_id: int, user_id: str | None = None, reason: str = "cancelled", session_factory=None
) -> int:
    status = (
        reason if reason in {"expired", "cancelled", "reset", "persona_changed", "permission_changed"} else "cancelled"
    )
    async with transaction(session_factory) as db:
        query = select(PendingQuestion).where(PendingQuestion.scope_id == scope_id, PendingQuestion.status.in_(WAITING))
        if user_id is not None:
            query = query.where(PendingQuestion.user_id == user_id)
        rows = (await db.scalars(query)).all()
        for row in rows:
            row.status = status
            task = await db.scalar(select(QuestionTask).where(QuestionTask.task_ref == row.task_ref))
            if task is not None:
                task.status = status
                task.revision += 1
            await changed(db, row)
        return len(rows)


async def expire_questions(*, scope_id: int | None = None, now: datetime | None = None, session_factory=None) -> int:
    """Materialize elapsed deadlines on input/admin reads, without an idle model or waiter."""
    moment = now or datetime.utcnow()
    async with transaction(session_factory) as db:
        query = select(PendingQuestion).where(
            PendingQuestion.status.in_(("intent", "sending", "open", "answered")), PendingQuestion.expires_at <= moment
        )
        if scope_id is not None:
            query = query.where(PendingQuestion.scope_id == scope_id)
        rows = (await db.scalars(query)).all()
        for row in rows:
            row.status = "expired"
            task = await db.scalar(select(QuestionTask).where(QuestionTask.task_ref == row.task_ref))
            if task is not None:
                task.status = "expired"
                task.revision += 1
            await changed(db, row, now=moment)
        return len(rows)


def _membership(source):
    from ..activity_changes import ActivityScope

    if isinstance(source, ActivityScope):
        return (PendingQuestion.scope_id == source.scope_id,)
    return PendingQuestion.scope_id == source.scope_id, PendingQuestion.session_id == source.id


def _project(row, session_ref, source_turn_ref, resume_turn_ref, answer_preview) -> dict[str, Any]:
    return {
        "kind": "question",
        "key": "question:" + row.question_ref,
        "revision": row.revision,
        "created_at": row.created_at.isoformat() + "Z",
        "session_ref": session_ref,
        "question": {
            "question_ref": row.question_ref,
            "task_ref": row.task_ref,
            "status": row.status,
            "text": row.text,
            "options": json.loads(row.options_json),
            "created_at": row.created_at.isoformat() + "Z",
            "expires_at": row.expires_at.isoformat() + "Z",
            "answered_at": row.answered_at.isoformat() + "Z" if row.answered_at else None,
            "answer_preview": answer_preview or "",
            "source_turn_ref": source_turn_ref,
            "resume_turn_ref": resume_turn_ref,
        },
    }


async def question_candidates(source, *, before=None, limit=101, refs=None, max_id=None, session_factory=None):
    async with (session_factory or get_session)() as db:
        origin, resumed = aliased(AgentTurn), aliased(AgentTurn)
        origin_scope, resumed_scope = aliased(ContextSession), aliased(ContextSession)
        query = (
            select(
                PendingQuestion,
                ContextSession.session_ref,
                case((origin_scope.scope_id == source.scope_id, origin.turn_ref)),
                case((resumed_scope.scope_id == source.scope_id, resumed.turn_ref)),
                func.substr(PendingQuestion.answer_text, 1, 500),
            )
            .join(ContextSession, ContextSession.id == PendingQuestion.session_id)
            .outerjoin(origin, origin.id == PendingQuestion.source_turn_id)
            .outerjoin(resumed, resumed.id == PendingQuestion.resume_turn_id)
            .outerjoin(origin_scope, origin_scope.id == origin.session_id)
            .outerjoin(resumed_scope, resumed_scope.id == resumed.session_id)
            .options(defer(PendingQuestion.answer_text), defer(PendingQuestion.receipts_json))
            .where(*_membership(source), ContextSession.scope_id == source.scope_id)
        )
        if refs is not None:
            query = query.where(PendingQuestion.question_ref.in_(list(refs)[:200]))
        else:
            if max_id is not None:
                query = query.where(PendingQuestion.id <= max_id)
            if before is not None:
                moment, key = before
                if moment.tzinfo is not None:
                    moment = moment.replace(tzinfo=None)
                ref = key.removeprefix("question:")
                query = query.where(
                    or_(
                        PendingQuestion.created_at < moment,
                        and_(PendingQuestion.created_at == moment, PendingQuestion.question_ref < ref),
                    )
                )
        rows = (
            await db.execute(
                query.order_by(PendingQuestion.created_at.desc(), PendingQuestion.question_ref.desc()).limit(
                    min(201, max(1, limit))
                )
            )
        ).all()
        return [_project(*row) for row in rows]


async def question_max_id(source, *, session_factory=None) -> int:
    async with (session_factory or get_session)() as db:
        return int(await db.scalar(select(func.max(PendingQuestion.id)).where(*_membership(source))) or 0)


async def question_detail(source, question_ref: str, *, session_factory=None):
    items = await question_candidates(source, refs=[question_ref], session_factory=session_factory)
    return items[0] if items else None
