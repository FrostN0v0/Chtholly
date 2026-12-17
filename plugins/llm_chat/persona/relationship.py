"""Recent, source-bound interaction history changes expression, never authority."""

from __future__ import annotations

import json
import unicodedata
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime, timedelta
from hashlib import blake2b
from typing import TYPE_CHECKING

from entari_plugin_database import get_session
from sqlalchemy import String, and_, case, cast, column, delete, func, or_, select, table, text
from sqlalchemy import SQLColumnExpression
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession

from ..conversation_journal.models import JournalMessage, JournalMessageVersion, JournalTurnSource
from ..conversation_journal.projection import safe_text
from ..group_knowledge.store import GroupScope, schema_exists, stamp
from ..memory.models import RelationshipObservation as Observation
from ..memory.relationship_signals import SIGNALS, RelationshipSignal, relationship_inputs
from ..models import AgentEvent, AgentTurn, ChatScope, ContextSession, SessionPersonaSnapshot

if TYPE_CHECKING:
    from ..config import LLMChatConfig

_WINDOW = timedelta(days=45)
_MEMBER = table("llm_knowledge_members", column("scope"), column("author_id"), column("since"), column("stopped"))
_GROUP = table("llm_knowledge_groups", column("scope"), column("enabled"), column("channel_id"))
_SOURCE = table(
    "llm_knowledge_messages", column("id"), column("revision"), column("scope"), column("body"),
    column("deleted"), column("created_at"),
)


def _member_allows(scope: SQLColumnExpression[str] | str, author: SQLColumnExpression[str] | str,
                   after: SQLColumnExpression[str]) -> SQLColumnExpression[bool]:
    return ~select(1).select_from(_MEMBER).where(
        _MEMBER.c.scope == scope, _MEMBER.c.author_id == author,
        or_(_MEMBER.c.stopped == 1, func.substr(after, 1, 26) < func.substr(_MEMBER.c.since, 1, 26)),
    ).exists()


def _fingerprint(value: str, scope_ref: str) -> bytes | None:
    normalized = "".join(c for c in unicodedata.normalize("NFKC", value).casefold() if c.isalnum())
    if len(normalized) < 2:
        return None
    return blake2b(normalized.encode(), key=scope_ref.encode(), digest_size=16).digest()


async def write_relationship_observations(
    db: AsyncSession,
    episodes: Sequence[Mapping[str, object]],
    signals: Sequence[RelationshipSignal],
    *,
    now: datetime,
) -> None:
    cutoff = stamp(now - _WINDOW)
    candidates = {
        (turn, event): (ref, raw, timing)
        for turn, ref, raw, timing in relationship_inputs(episodes)
        if isinstance(event := timing.get("event_ref"), str)
    }
    if not candidates:
        return
    by_ref: dict[str, list[RelationshipSignal]] = {}
    for signal in signals:
        by_ref.setdefault(signal.source_ref, []).append(signal)

    event_refs = {event for _, event in candidates}
    query = (
        select(
            AgentTurn.id, AgentTurn.created_at, AgentEvent.event_ref, ChatScope.id, ChatScope.scope_ref,
            SessionPersonaSnapshot.snapshot_json, JournalMessage.id, JournalMessage.message_ref,
            JournalMessage.speaker_id, JournalMessageVersion.id, JournalMessageVersion.version,
            JournalMessageVersion.content,
        )
        .select_from(AgentEvent)
        .join(AgentTurn, AgentTurn.id == AgentEvent.turn_id)
        .join(ContextSession, ContextSession.id == AgentTurn.session_id)
        .join(ChatScope, ChatScope.id == ContextSession.scope_id)
        .join(SessionPersonaSnapshot, SessionPersonaSnapshot.session_id == ContextSession.id)
        .join(JournalTurnSource, and_(
            JournalTurnSource.event_id == AgentEvent.id, JournalTurnSource.turn_id == AgentTurn.id,
            JournalTurnSource.session_id == ContextSession.id, JournalTurnSource.relation == "input",
        ))
        .join(JournalMessage, and_(
            JournalMessage.id == JournalTurnSource.message_id, JournalMessage.scope_id == ChatScope.id,
        ))
        .join(JournalMessageVersion, and_(
            JournalMessageVersion.id == JournalTurnSource.version_id,
            JournalMessageVersion.message_id == JournalMessage.id, JournalMessageVersion.version == JournalMessage.version,
        ))
        .where(
            AgentEvent.event_ref.in_(event_refs), AgentEvent.event_type == "user_input", AgentEvent.model_visible.is_(True),
            AgentTurn.trigger_kind == "message", AgentTurn.status.in_(("completed", "declined")),
            ContextSession.purpose == "chat",
            JournalMessage.created_at >= (now - _WINDOW).replace(tzinfo=None),
            JournalMessage.direction == "incoming", JournalMessage.speaker_id != "",
            JournalMessage.speaker_id != ChatScope.account_id,
            JournalMessageVersion.content_available.is_(True), JournalMessageVersion.deleted.is_(False),
            JournalMessageVersion.no_save.is_(False),
        )
    )
    if await schema_exists(db):
        native_scope = func.json_array(ChatScope.platform, ChatScope.account_id, ChatScope.channel_id)
        turn_time = func.replace(cast(AgentTurn.created_at, String), " ", "T")
        query = query.where(_member_allows(native_scope, JournalMessage.speaker_id, turn_time))
    pending = []
    for row in (await db.execute(query)).tuples():
        (turn, created, event, scope_id, scope_ref, snapshot, message_id, message_ref,
         author, version_id, version, native) = row
        captured = candidates.get((turn, event))
        if captured is None:
            continue
        ref, raw, timing = captured
        own_text = safe_text(raw).strip()
        at = stamp(created)
        if ref != f"{message_ref}:v{version}" or at < cutoff or not own_text or own_text not in native:
            continue
        persona_key = json.loads(snapshot).get("key")
        if not isinstance(persona_key, str) or not persona_key:
            continue
        binding = timing.get("_group_knowledge")
        knowledge_id, knowledge_revision = (binding[0], binding[1]) if isinstance(binding, list) else (None, None)
        source = {
            "message_id": message_id, "version_id": version_id, "turn_id": turn, "scope_id": scope_id,
            "member_id": author, "persona_key": persona_key, "occurred_at": at,
            "knowledge_id": knowledge_id, "knowledge_revision": knowledge_revision,
        }
        if digest := _fingerprint(own_text, scope_ref):
            pending.append({**source, "axis": "familiarity", "fingerprint": digest, "value": 1})
        evidence: dict[str, dict[int, bytes]] = {}
        for signal in by_ref.get(ref, ()):
            if signal.quote not in raw or signal.quote not in native:
                continue
            axis, value = SIGNALS[signal.kind]
            if digest := _fingerprint(signal.quote, scope_ref):
                evidence.setdefault(axis, {}).setdefault(value, digest)
        for axis, directions in evidence.items():
            if len(directions) == 1:
                value, digest = next(iter(directions.items()))
                pending.append({**source, "axis": axis, "fingerprint": digest, "value": value})
    if not pending:
        return
    await db.execute(delete(Observation).where(Observation.occurred_at < cutoff))
    insert = sqlite_insert if db.get_bind().dialect.name == "sqlite" else pg_insert
    await db.execute(insert(Observation).on_conflict_do_nothing(index_elements=["message_id", "axis"]), pending)


async def load_relationship_style(
    config: LLMChatConfig, scope: ChatScope, persona_key: str, member_id: str, *, now: datetime | None = None,
) -> dict[str, str] | None:
    """Project only currently admissible signals for this member and persona."""
    if not config.memory.enabled:
        return None
    moment = now or datetime.now(UTC)
    native_scope = GroupScope(scope.platform, scope.account_id, scope.channel_id).key
    async with get_session() as db:
        day = func.substr(Observation.occurred_at, 1, 10)
        current = (
            select(Observation.axis, Observation.value, day.label("day"), func.row_number().over(
                partition_by=(Observation.axis, Observation.fingerprint),
                order_by=(Observation.occurred_at, Observation.message_id),
            ).label("occurrence"))
            .join(AgentTurn, AgentTurn.id == Observation.turn_id)
            .join(JournalMessage, and_(JournalMessage.id == Observation.message_id, JournalMessage.scope_id == scope.id))
            .join(JournalMessageVersion, and_(
                JournalMessageVersion.id == Observation.version_id, JournalMessageVersion.message_id == JournalMessage.id,
                JournalMessageVersion.version == JournalMessage.version,
            ))
            .where(
                Observation.scope_id == scope.id, Observation.persona_key == persona_key, Observation.member_id == member_id,
                Observation.occurred_at >= stamp(moment - _WINDOW), Observation.occurred_at <= stamp(moment),
                AgentTurn.status.in_(("completed", "declined")), JournalMessageVersion.deleted.is_(False),
                JournalMessageVersion.no_save.is_(False), JournalMessageVersion.content_available.is_(True),
            )
        )
        if await schema_exists(db):
            unmanaged = and_(Observation.knowledge_id.is_(None), ~select(1).select_from(_GROUP).where(
                _GROUP.c.channel_id == scope.channel_id,
            ).exists())
            linked = select(1).select_from(_SOURCE.join(_GROUP, _SOURCE.c.scope == _GROUP.c.scope)).where(
                _SOURCE.c.scope == native_scope, _SOURCE.c.id == Observation.knowledge_id,
                _SOURCE.c.revision == Observation.knowledge_revision, _SOURCE.c.body.is_not(None),
                _SOURCE.c.deleted == 0, _GROUP.c.enabled == 1,
                _SOURCE.c.created_at >= stamp(moment - timedelta(days=config.group_knowledge.retention_days)),
            ).exists()
            current = current.where(
                _member_allows(native_scope, member_id, Observation.occurred_at),
                or_(unmanaged, linked) if config.group_knowledge.enabled else unmanaged,
            )
        else:
            current = current.where(Observation.knowledge_id.is_(None))
        evidence = current.subquery()
        # A copied phrase counts once. Another hundred messages on its day add no weight,
        # and opposing signals on the same day cancel rather than stamp a trait onto the member.
        daily = select(evidence.c.axis, (
            func.max(case((evidence.c.value > 0, 1), else_=0)) - func.max(case((evidence.c.value < 0, 1), else_=0))
        ).label("value")).where(evidence.c.occurrence == 1).group_by(evidence.c.axis, evidence.c.day).subquery()
        totals = dict((await db.execute(
            select(daily.c.axis, func.sum(daily.c.value)).group_by(daily.c.axis)
        )).tuples().all())
    style = {}
    familiarity = totals.get("familiarity", 0)
    if familiarity >= 3:
        style["familiarity"] = "familiar" if familiarity >= 8 else "recognizes the speaker"
    for axis, warm, cool in (("affection", "warmer", "more reserved"), ("trust", "more at ease", "more cautious")):
        score = totals.get(axis, 0)
        if abs(score) >= 3:
            tone = warm if score > 0 else cool
            style[axis] = f"slightly {tone}" if abs(score) < 7 else tone
    return style or None


async def erase_relationship_observations(
    db: AsyncSession, scope: str, *, author: str | None = None, source_id: int | None = None,
) -> None:
    """Remove dependents inside the group stop/forget/disable/revision transaction."""
    if not await db.scalar(text("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = :name"),
                           {"name": Observation.__tablename__}):
        return
    platform, account, channel = json.loads(scope)
    scope_id = select(ChatScope.id).where(
        ChatScope.platform == platform, ChatScope.account_id == account, ChatScope.channel_id == channel,
    ).scalar_subquery()
    statement = delete(Observation).where(Observation.scope_id == scope_id)
    if author is not None:
        statement = statement.where(Observation.member_id == author)
    if source_id is not None:
        statement = statement.where(Observation.knowledge_id == source_id)
    await db.execute(statement)
