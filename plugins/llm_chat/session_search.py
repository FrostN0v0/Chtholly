"""SQL-first conversation search over real messages, never quoted identities or audits."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from hashlib import sha256
import json

from sqlalchemy import case, func, literal, select, union_all
from sqlalchemy.orm import aliased
from sqlalchemy.sql.elements import SQLColumnExpression

from .models import AgentEvent, AgentTurn, ContextSession
from .session_inspection import _nested_user_content_expr
from .conversation_journal.models import JournalMessage, JournalMessageVersion, JournalTurnSource
from .conversation_journal.projection import safe_text


@dataclass(frozen=True, slots=True)
class SessionFilters:
    text: str = ""
    member: str = ""
    start: str = ""
    end: str = ""

    def __post_init__(self):
        for name in ("text", "member", "start", "end"):
            object.__setattr__(self, name, getattr(self, name).strip())
        if len(self.text) > 200 or len(self.member) > 200:
            raise ValueError("搜索文本或成员过长")
        try:
            for value in (self.start, self.end):
                if value and date.fromisoformat(value).isoformat() != value:
                    raise ValueError
            if self.start and self.end and self.start > self.end:
                raise ValueError
            if self.end:
                date.fromisoformat(self.end) + timedelta(days=1)
        except (ValueError, OverflowError):
            raise ValueError("日期范围无效，请使用 YYYY-MM-DD") from None

    @property
    def active(self):
        return bool(self.text or self.member or self.start or self.end)

    @property
    def fingerprint(self):
        return sha256(json.dumps([self.text, self.member, self.start, self.end]).encode()).hexdigest()[:24]

    def conditions(self, rows):
        conditions = []
        if self.text:
            conditions.append(rows.c.content.icontains(self.text, autoescape=True))
        if self.member:
            conditions.append((rows.c.speaker_id == self.member) | rows.c.speaker_name.icontains(self.member, autoescape=True))
        if self.start:
            conditions.append(rows.c.at >= datetime.combine(date.fromisoformat(self.start), time.min))
        if self.end:
            conditions.append(rows.c.at < datetime.combine(date.fromisoformat(self.end) + timedelta(days=1), time.min))
        return conditions


def message_candidates(scope_id: int, session_id: SQLColumnExpression[int]):
    """Bind indexed session membership before reading or decoding legacy payloads."""
    columns = (
        JournalMessage.receive_session_id.label("session_id"),
        JournalMessage.message_ref.label("message_ref"),
        literal("").label("turn_ref"),
        literal("").label("event_ref"),
        JournalMessageVersion.content.label("content"),
        JournalMessage.speaker_id.label("speaker_id"),
        JournalMessage.speaker_name.label("speaker_name"),
        JournalMessage.created_at.label("at"),
        JournalMessage.direction.label("direction"),
        (literal("message:") + JournalMessage.message_ref).label("key"),
    )
    journal = select(*columns).join(JournalMessageVersion, (JournalMessageVersion.message_id == JournalMessage.id)
        & (JournalMessageVersion.version == JournalMessage.version)).where(
        JournalMessage.scope_id == scope_id, JournalMessageVersion.content_available.is_(True),
        JournalMessageVersion.deleted.is_(False))
    linked = journal.join(JournalTurnSource, JournalTurnSource.message_id == JournalMessage.id).with_only_columns(
        JournalTurnSource.session_id.label("session_id"), *columns[1:]).where(
        JournalTurnSource.session_id.is_distinct_from(JournalMessage.receive_session_id))
    journal = journal.where(JournalMessage.receive_session_id == session_id).correlate(ContextSession)
    linked = linked.where(JournalTurnSource.session_id == session_id).correlate(ContextSession)
    owner = aliased(ContextSession)
    turn_ids = select(AgentTurn.id).where(AgentTurn.session_id == session_id).correlate(ContextSession)
    payload = case((func.json_valid(AgentEvent.payload_json) == 1, AgentEvent.payload_json), else_="{}")
    content = _nested_user_content_expr(payload, preview_chars=None)
    outer = func.json_extract(payload, "$.content")
    structured = case(((func.json_extract(payload, "$.input_format") == "structured_user_turn")
                       & (func.json_valid(outer) == 1), outer), else_="{}")
    legacy = select(
        AgentTurn.session_id.label("session_id"), literal("").label("message_ref"), AgentTurn.turn_ref.label("turn_ref"),
        AgentEvent.event_ref.label("event_ref"),
        content.label("content"),
        func.coalesce(func.json_extract(structured, "$.speaker_id"), AgentTurn.user_id).label("speaker_id"),
        func.coalesce(func.json_extract(structured, "$.speaker"), AgentTurn.user_name).label("speaker_name"),
        AgentEvent.created_at.label("at"), literal("incoming").label("direction"),
        (literal("turn:") + AgentTurn.turn_ref).label("key"),
    ).join(AgentEvent, AgentEvent.turn_id == AgentTurn.id).join(owner, owner.id == AgentTurn.session_id).where(
        AgentEvent.event_type == "user_input", owner.scope_id == scope_id,
        AgentEvent.turn_id.in_(turn_ids),
    ).correlate(ContextSession)
    outgoing = select(
        AgentTurn.session_id.label("session_id"), literal("").label("message_ref"), AgentTurn.turn_ref.label("turn_ref"),
        AgentEvent.event_ref.label("event_ref"),
        func.coalesce(func.json_extract(payload, "$.message.content"), func.json_extract(payload, "$.content"), "").label("content"),
        literal("").label("speaker_id"), func.coalesce(func.json_extract(payload, "$.message.speaker"), "Bot").label("speaker_name"),
        AgentEvent.created_at.label("at"), literal("outgoing").label("direction"),
        (literal("turn:") + AgentTurn.turn_ref).label("key"),
    ).join(AgentEvent, AgentEvent.turn_id == AgentTurn.id).join(owner, owner.id == AgentTurn.session_id).where(
        owner.scope_id == scope_id, AgentEvent.turn_id.in_(turn_ids),
        AgentEvent.event_type == "message_delivery", AgentEvent.status == "confirmed", AgentEvent.effect == "confirmed",
    ).correlate(ContextSession)
    return union_all(journal, linked, legacy, outgoing).subquery()


def candidate_summary(rows):
    return func.json_object("message_ref", rows.c.message_ref, "turn_ref", rows.c.turn_ref, "event_ref", rows.c.event_ref,
        "content", func.substr(rows.c.content, 1, 240),
        "speaker", rows.c.speaker_name, "speaker_id", rows.c.speaker_id, "created_at", rows.c.at)


def display_summary(value):
    if not value:
        return None
    result = json.loads(value)
    for key in ("content", "speaker", "speaker_id"):
        result[key] = safe_text(result.get(key))
    return result
