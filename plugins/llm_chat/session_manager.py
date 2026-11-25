"""Persistent chat scopes, context sessions, and turn lifecycle."""

from __future__ import annotations

import json
import asyncio
from datetime import datetime, timedelta
from dataclasses import replace, dataclass

from sqlalchemy import and_, func, or_, select, text, tuple_
from arclet.entari import Session
from entari_plugin_database import get_session

from .models import AgentTurn, ChatScope, AgentEvent, ContextAnchor, ContextSession
from .activity_changes import record_turn_change
from .core.model_audit import ADMIN_ONLY_EVENT_TYPES

_DISPLAY_NAME_CACHE: dict[tuple[str, str, str], str] = {}
_NAME_LOOKUP_BACKOFF: dict[tuple[str, str, str], datetime] = {}
_NAME_LOOKUP_RETRY = timedelta(minutes=30)
_TURN_ORIGIN_MIGRATION_LOCK = asyncio.Lock()
_TURN_TRIGGERS = {"chat": "message", "reminder": "scheduled"}
_TURN_ORIGINS = tuple(_TURN_TRIGGERS.items())


def matches_turn_origin(purpose: str, trigger_kind: str) -> bool:
    expected = _TURN_TRIGGERS.get(purpose)
    return expected is not None and trigger_kind == expected


def model_history_filter():
    return and_(
        tuple_(ContextSession.purpose, AgentTurn.trigger_kind).in_(_TURN_ORIGINS),
        AgentEvent.model_visible.is_(True),
        AgentEvent.event_type.not_in(ADMIN_ONLY_EVENT_TYPES),
    )


@dataclass(frozen=True, slots=True)
class ScopeIdentity:
    platform: str
    account_id: str
    guild_id: str
    channel_id: str
    display_name: str


@dataclass(frozen=True, slots=True)
class BaselineFingerprint:
    model_name: str
    persona_hash: str
    system_version: str
    tool_schema_hash: str
    policy_version: str


@dataclass(frozen=True, slots=True)
class SessionHandle:
    scope: ChatScope
    session: ContextSession


def scope_identity(session: Session) -> ScopeIdentity:
    event = getattr(session, "event", None)
    guild = event.guild if hasattr(event, "guild") else getattr(session, "guild", None)
    channel = session.channel
    platform = str(session.account.platform)
    account_id = str(session.account.self_id)
    channel_id = str(channel.id)
    local_name = clean_channel_name(getattr(channel, "name", None)) or clean_channel_name(getattr(guild, "name", None))
    cached = _DISPLAY_NAME_CACHE.get((platform, account_id, channel_id), "")
    return ScopeIdentity(
        platform=platform,
        account_id=account_id,
        guild_id=str(getattr(guild, "id", "") or ""),
        channel_id=channel_id,
        display_name=local_name or cached,
    )


async def resolve_scope_identity(session: Session, *, now: datetime | None = None) -> ScopeIdentity:
    """Resolve the platform channel or guild name once per process, never the raw ID."""

    identity = scope_identity(session)
    if identity.display_name:
        return identity
    key = (identity.platform, identity.account_id, identity.channel_id)
    current_time = now or datetime.utcnow()
    retry_at = _NAME_LOOKUP_BACKOFF.get(key)
    if retry_at is not None and current_time < retry_at:
        return identity
    resolved = await _lookup_channel_name(session, identity.channel_id)
    if not resolved and identity.guild_id:
        resolved = await _lookup_guild_name(session, identity.guild_id)
    if not resolved:
        _NAME_LOOKUP_BACKOFF[key] = current_time + _NAME_LOOKUP_RETRY
        return identity
    _NAME_LOOKUP_BACKOFF.pop(key, None)
    _DISPLAY_NAME_CACHE[key] = resolved
    return replace(identity, display_name=resolved)


async def _lookup_channel_name(session: Session, channel_id: str) -> str:
    try:
        return clean_channel_name(getattr(await session.channel_get(channel_id), "name", None))
    except Exception:
        return ""


async def _lookup_guild_name(session: Session, guild_id: str) -> str:
    try:
        return clean_channel_name(getattr(await session.guild_get(guild_id), "name", None))
    except Exception:
        return ""


def clean_channel_name(value: object) -> str:
    """Return one display-safe channel name without control characters or padding."""

    if not isinstance(value, str):
        return ""
    separated = "".join(" " if character.isspace() else character for character in value)
    printable = "".join(character for character in separated if character.isprintable())
    return " ".join(printable.split())


def _fingerprint_matches(session: ContextSession, baseline: BaselineFingerprint) -> bool:
    return (
        session.model_name == baseline.model_name
        and session.persona_hash == baseline.persona_hash
        and session.system_version == baseline.system_version
        and session.tool_schema_hash == baseline.tool_schema_hash
        and session.policy_version == baseline.policy_version
    )


async def get_or_create_scope(identity: ScopeIdentity) -> ChatScope:
    async with get_session() as db:
        scope = (
            await db.execute(
                select(ChatScope).where(
                    ChatScope.platform == identity.platform,
                    ChatScope.account_id == identity.account_id,
                    ChatScope.channel_id == identity.channel_id,
                )
            )
        ).scalar_one_or_none()
        now = datetime.utcnow()
        if scope is None:
            scope = ChatScope(
                platform=identity.platform,
                account_id=identity.account_id,
                guild_id=identity.guild_id,
                channel_id=identity.channel_id,
                display_name=identity.display_name,
                created_at=now,
                updated_at=now,
            )
            db.add(scope)
            await db.flush()
        else:
            scope.guild_id = identity.guild_id or scope.guild_id
            scope.display_name = identity.display_name or scope.display_name
            scope.updated_at = now
        await db.commit()
        await db.refresh(scope)
        return scope


async def get_scope_by_ref(scope_ref: str) -> ChatScope | None:
    async with get_session() as db:
        return (await db.execute(select(ChatScope).where(ChatScope.scope_ref == scope_ref))).scalar_one_or_none()


def _session_owner(purpose: str, reminder_task_ref: str) -> tuple[str, str]:
    if purpose not in _TURN_TRIGGERS:
        raise ValueError("Unknown context session purpose")
    if purpose == "reminder" and not reminder_task_ref:
        raise ValueError("Reminder sessions require a task reference")
    if purpose != "reminder" and reminder_task_ref:
        raise ValueError("Only reminder sessions may be bound to a reminder")
    return purpose, reminder_task_ref


async def migrate_turn_origin_columns() -> None:
    """Explicit, repeatable schema cutover for databases created before scheduled turns."""

    async with _TURN_ORIGIN_MIGRATION_LOCK:
        async with get_session() as db, db.begin():
            dialect = db.get_bind().dialect.name
            for table, additions in (
                (
                    "chat_context_sessions",
                    (
                        ("purpose", "VARCHAR NOT NULL DEFAULT 'chat'"),
                        ("reminder_task_ref", "VARCHAR NOT NULL DEFAULT ''"),
                    ),
                ),
                ("chat_agent_turns", (("trigger_kind", "VARCHAR NOT NULL DEFAULT 'message'"),)),
            ):
                if dialect == "sqlite":
                    columns = {row[1] for row in (await db.execute(text(f"PRAGMA table_info({table})"))).all()}
                else:
                    columns = set(
                        (
                            await db.execute(
                                text("SELECT column_name FROM information_schema.columns WHERE table_name = :table"),
                                {"table": table},
                            )
                        ).scalars()
                    )
                for name, definition in additions:
                    if name not in columns:
                        await db.execute(text(f"ALTER TABLE {table} ADD COLUMN {name} {definition}"))
            await db.execute(
                text(
                    "CREATE INDEX IF NOT EXISTS ix_chat_context_sessions_reminder_task_ref "
                    "ON chat_context_sessions (reminder_task_ref)"
                )
            )


async def get_active_session(
    scope_id: int, *, purpose: str = "chat", reminder_task_ref: str = ""
) -> ContextSession | None:
    purpose, reminder_task_ref = _session_owner(purpose, reminder_task_ref)
    async with get_session() as db:
        return (
            await db.execute(
                select(ContextSession)
                .where(
                    ContextSession.scope_id == scope_id,
                    ContextSession.status == "active",
                    ContextSession.purpose == purpose,
                    ContextSession.reminder_task_ref == reminder_task_ref,
                )
                .order_by(ContextSession.sequence.desc())
                .limit(1)
            )
        ).scalar_one_or_none()


async def get_session_by_ref(session_ref: str, *, purpose: str = "chat") -> ContextSession | None:
    """Look up historical sessions without allowing new runs for retired purposes."""
    if purpose not in {"chat", "reminder", "companion", "companion_reflection"}:
        raise ValueError("Unknown context session purpose")
    async with get_session() as db:
        return (
            await db.execute(
                select(ContextSession).where(
                    ContextSession.session_ref == session_ref, ContextSession.purpose == purpose
                )
            )
        ).scalar_one_or_none()


async def _next_session_sequence(db, scope_id: int) -> int:
    current = await db.scalar(select(func.max(ContextSession.sequence)).where(ContextSession.scope_id == scope_id))
    return int(current or 0) + 1


async def create_session(
    scope_id: int,
    baseline: BaselineFingerprint,
    *,
    start_reason: str,
    previous_session_id: int | None = None,
    handoff_json: str = "{}",
    purpose: str = "chat",
    reminder_task_ref: str = "",
) -> ContextSession:
    purpose, reminder_task_ref = _session_owner(purpose, reminder_task_ref)
    async with get_session() as db:
        session = ContextSession(
            scope_id=scope_id,
            previous_session_id=previous_session_id,
            sequence=await _next_session_sequence(db, scope_id),
            status="active",
            purpose=purpose,
            reminder_task_ref=reminder_task_ref,
            start_reason=start_reason,
            model_name=baseline.model_name,
            persona_hash=baseline.persona_hash,
            system_version=baseline.system_version,
            tool_schema_hash=baseline.tool_schema_hash,
            policy_version=baseline.policy_version,
            handoff_json=handoff_json,
        )
        db.add(session)
        await db.commit()
        await db.refresh(session)
        return session


async def ensure_active_session(
    scope: ChatScope,
    baseline: BaselineFingerprint,
    *,
    idle_minutes: int,
    max_turns: int,
    now: datetime | None = None,
    purpose: str = "chat",
    reminder_task_ref: str = "",
) -> tuple[ContextSession, str | None]:
    current = await get_active_session(scope.id, purpose=purpose, reminder_task_ref=reminder_task_ref)
    if current is None:
        return await create_session(
            scope.id, baseline, start_reason="initial", purpose=purpose, reminder_task_ref=reminder_task_ref
        ), None

    current_time = now or datetime.utcnow()
    reason: str | None = None
    if not _fingerprint_matches(current, baseline):
        reason = "runtime_change"
    elif max_turns > 0 and current.turn_count >= max_turns:
        reason = "turn_limit"
    elif (
        idle_minutes > 0
        and current.last_turn_at is not None
        and current_time - current.last_turn_at >= timedelta(minutes=idle_minutes)
    ):
        reason = "idle"
    return current, reason


async def close_session(session_id: int, reason: str, *, handoff_json: str = "{}") -> None:
    async with get_session() as db:
        current = await db.get(ContextSession, session_id)
        if current is None or current.status != "active":
            return
        current.status = "closed"
        current.close_reason = reason
        current.handoff_json = handoff_json
        current.closed_at = datetime.utcnow()
        await db.commit()


async def rollover_session(
    scope: ChatScope,
    current: ContextSession,
    baseline: BaselineFingerprint,
    *,
    reason: str,
    handoff_json: str = "{}",
    carry_handoff: bool = True,
    purpose: str = "chat",
) -> ContextSession:
    if current.purpose != purpose or current.scope_id != scope.id:
        raise ValueError("Session does not belong to the requested scope and purpose")
    await close_session(current.id, reason, handoff_json=handoff_json)
    return await create_session(
        scope.id,
        baseline,
        start_reason=reason,
        previous_session_id=current.id,
        handoff_json=handoff_json if carry_handoff else "{}",
        purpose=purpose,
        reminder_task_ref=current.reminder_task_ref,
    )


async def start_turn(
    context_session: ContextSession,
    *,
    trigger_message_id: str,
    user_id: str,
    user_name: str,
    conversation_user_id: int | None,
    fresh_context: bool,
    trigger_kind: str = "message",
) -> AgentTurn:
    if not matches_turn_origin(context_session.purpose, trigger_kind):
        raise ValueError("Turn trigger must match its session purpose")
    async with get_session() as db:
        sequence = (
            int(
                await db.scalar(select(func.max(AgentTurn.sequence)).where(AgentTurn.session_id == context_session.id))
                or 0
            )
            + 1
        )
        turn = AgentTurn(
            session_id=context_session.id,
            sequence=sequence,
            trigger_message_id=trigger_message_id,
            trigger_kind=trigger_kind,
            conversation_user_id=conversation_user_id,
            user_id=user_id,
            user_name=user_name,
            fresh_context=fresh_context,
        )
        db.add(turn)
        current = await db.get(ContextSession, context_session.id)
        if current is not None:
            current.last_turn_at = datetime.utcnow()
        await db.flush()
        await record_turn_change(db, turn.id)
        await db.commit()
        await db.refresh(turn)
        return turn


async def list_scope_sessions(scope_id: int, *, limit: int = 20, purpose: str = "chat") -> list[ContextSession]:
    async with get_session() as db:
        if purpose not in {"chat", "reminder"}:
            raise ValueError("Unknown context session purpose")
        return list(
            (
                await db.execute(
                    select(ContextSession)
                    .where(ContextSession.scope_id == scope_id, ContextSession.purpose == purpose)
                    .order_by(ContextSession.sequence.desc())
                    .limit(max(1, limit))
                )
            )
            .scalars()
            .all()
        )


async def list_scopes(*, limit: int = 100) -> list[ChatScope]:
    async with get_session() as db:
        return list(
            (await db.execute(select(ChatScope).order_by(ChatScope.updated_at.desc()).limit(max(1, limit))))
            .scalars()
            .all()
        )


async def load_scope_anchors(
    scope_id: int, *, model_visible_only: bool = False
) -> list[tuple[ContextAnchor, AgentEvent]]:
    statement = (
        select(ContextAnchor, AgentEvent)
        .join(AgentEvent, AgentEvent.id == ContextAnchor.event_id)
        .where(ContextAnchor.scope_id == scope_id, ContextAnchor.active.is_(True))
        .order_by(ContextAnchor.created_at.asc())
    )
    if model_visible_only:
        statement = (
            statement.join(AgentTurn, AgentTurn.id == AgentEvent.turn_id)
            .join(ContextSession, ContextSession.id == AgentTurn.session_id)
            .where(ContextSession.scope_id == scope_id, ContextSession.status != "sealed", model_history_filter())
        )
    async with get_session() as db:
        return [(anchor, event) for anchor, event in (await db.execute(statement)).all()]


async def load_model_handoff(context_session: ContextSession, *, session_factory=None) -> dict[str, object]:
    """Do not expose old summaries that cite retired or private archive events."""
    if context_session.purpose not in _TURN_TRIGGERS or context_session.status == "sealed":
        return {}
    try:
        handoff = json.loads(context_session.handoff_json)
    except ValueError:
        return {}
    if not isinstance(handoff, dict) or not handoff:
        return {}

    refs: set[str] = set()
    pending = [handoff]
    while pending:
        item = pending.pop()
        if isinstance(item, list):
            pending.extend(value for value in item if isinstance(value, (dict, list)))
            continue
        for key, value in item.items():
            if key == "event_ref" and isinstance(value, str):
                refs.add(value)
            elif key in {"relevant_event_refs", "source_refs", "confirmed_deliveries"} and isinstance(value, list):
                refs.update(ref.rsplit(":", 1)[-1] for ref in value if isinstance(ref, str))
            elif key == "source_time_index" and isinstance(value, dict):
                refs.update(value)
            elif isinstance(value, (dict, list)):
                pending.append(value)
        if len(refs) > 512:
            return {}

    previous_id = context_session.previous_session_id
    blocked = []
    if previous_id is not None:
        blocked.append(
            select(ContextSession.id).where(
                ContextSession.id == previous_id,
                or_(
                    ContextSession.scope_id != context_session.scope_id,
                    ContextSession.purpose.not_in(_TURN_TRIGGERS),
                    ContextSession.status == "sealed",
                ),
            ).exists()
        )
    if refs:
        blocked.append(
            select(AgentEvent.id)
            .join(AgentTurn, AgentTurn.id == AgentEvent.turn_id)
            .join(ContextSession, ContextSession.id == AgentTurn.session_id)
            .where(
                AgentEvent.event_ref.in_(refs),
                or_(ContextSession.status == "sealed", ~model_history_filter()),
            ).exists()
        )
    if blocked:
        async with (session_factory or get_session)() as db:
            if await db.scalar(select(or_(*blocked))):
                # Prose may already paraphrase a forbidden source; keep it only in the archive.
                return {}
    return handoff


async def pin_event(
    scope_id: int,
    event_id: int,
    *,
    label: str,
    created_by_user_id: str,
) -> ContextAnchor:
    async with get_session() as db:
        existing = (
            await db.execute(
                select(ContextAnchor).where(
                    ContextAnchor.scope_id == scope_id,
                    ContextAnchor.event_id == event_id,
                )
            )
        ).scalar_one_or_none()
        if existing is None:
            existing = ContextAnchor(
                scope_id=scope_id,
                event_id=event_id,
                label=label[:200],
                created_by_user_id=created_by_user_id,
                active=True,
            )
            db.add(existing)
        else:
            existing.label = label[:200]
            existing.created_by_user_id = created_by_user_id
            existing.active = True
        await db.commit()
        await db.refresh(existing)
        return existing


async def unpin_event(scope_id: int, event_id: int) -> bool:
    async with get_session() as db:
        anchor = (
            await db.execute(
                select(ContextAnchor).where(
                    ContextAnchor.scope_id == scope_id,
                    ContextAnchor.event_id == event_id,
                    ContextAnchor.active.is_(True),
                )
            )
        ).scalar_one_or_none()
        if anchor is None:
            return False
        anchor.active = False
        await db.commit()
        return True


async def finish_turn(turn_id: int, *, status: str, final_text: str = "") -> None:
    async with get_session() as db:
        turn = await db.get(AgentTurn, turn_id)
        if turn is None:
            return
        was_running = turn.status == "running"
        turn.status = status
        turn.final_text = final_text
        turn.finished_at = datetime.utcnow()
        if was_running and status in {"completed", "partial", "silent", "declined"}:
            context_session = await db.get(ContextSession, turn.session_id)
            if context_session is not None:
                context_session.turn_count += 1
                context_session.last_turn_at = turn.finished_at
        await record_turn_change(db, turn.id)
        await db.commit()


async def seal_scope_sessions(scope_id: int, *, reason: str = "hard_reset", purpose: str = "chat") -> None:
    if purpose not in {"chat", "reminder"}:
        raise ValueError("Unknown context session purpose")
    async with get_session() as db:
        sessions = list(
            (
                await db.execute(
                    select(ContextSession).where(ContextSession.scope_id == scope_id, ContextSession.purpose == purpose)
                )
            )
            .scalars()
            .all()
        )
        closed_at = datetime.utcnow()
        for context_session in sessions:
            context_session.status = "sealed"
            context_session.close_reason = reason
            context_session.closed_at = context_session.closed_at or closed_at
        await db.commit()
