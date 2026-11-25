"""Native message/receipt observer, independent of chat admission and model history."""

from __future__ import annotations

import json
from typing import Any
import asyncio
from datetime import datetime
from dataclasses import replace

from sqlalchemy import select
from arclet.letoderea import Scope
from arclet.entari.logger import log
from arclet.entari.event.api import SendResponse
from arclet.entari.event.base import MessageCreatedEvent, MessageDeletedEvent, MessageUpdatedEvent

from .store import journal_ready, existing_scope, observe_message
from .models import JournalMessage, JournalTurnSource, JournalMessageVersion, JournalReceiptBinding
from ..models import AgentTurn, ContextSession
from .projection import project, safe_text, utc_naive, receipt_projection, incoming_message_elements
from ..agent_context import current_agent_access, current_agent_access_is_live
from ..activity_changes import record_turn_change, record_activity_change
from ..companion.persistence import session as database_session, transaction

_LOGGER = log.wrapper("[llm_chat.journal]")


def _native(event: Any) -> str:
    return str(getattr(getattr(event, "message", None), "id", "") or "")


def _event_projection(event: Any) -> Any:
    elements, reply_to = incoming_message_elements(event.message)
    return project(elements, reply_to=reply_to)


def _event_kind(event: Any) -> str:
    return (
        "update"
        if isinstance(event, MessageUpdatedEvent)
        else "delete"
        if isinstance(event, MessageDeletedEvent)
        else "create"
    )


def _event_identity(event: Any) -> tuple[str, str, str, str, str]:
    return (
        str(event.account.platform),
        str(event.account.self_id),
        str(event.channel.id),
        _native(event),
        str(getattr(getattr(event, "user", None), "id", "") or ""),
    )


def _cached_source(event: Any) -> dict[str, object] | None:
    cached = getattr(event, "_chtholly_journal_source", None)
    if cached is None or cached[0] != _event_identity(event):
        return None
    message_ref, revision, native_id = cached[1]
    return {"message_ref": message_ref, "revision": revision, "native_message_id": native_id}


def _cache_source(event: Any, source: dict[str, object]) -> None:
    if _cached_source(event) is None:
        # The native event owns this tiny immutable snapshot and its lifetime;
        # no global event/media cache and no mutable capability are introduced.
        event._chtholly_journal_source = (
            _event_identity(event),
            (source["message_ref"], source["revision"], source["native_message_id"]),
        )


async def _saved_source(db: Any, scope_id: int, event: Any, projection: Any) -> dict[str, object] | None:
    rows = (
        (
            await db.execute(
                select(
                    JournalMessage.message_ref,
                    JournalMessageVersion.version.label("revision"),
                    JournalMessage.native_message_id,
                    JournalMessageVersion.observed_at,
                )
                .select_from(JournalMessage)
                .join(JournalMessageVersion, JournalMessageVersion.message_id == JournalMessage.id)
                .where(
                    JournalMessage.scope_id == scope_id,
                    JournalMessage.native_message_id == _native(event),
                    JournalMessage.direction == "incoming",
                    JournalMessage.speaker_id == str(getattr(getattr(event, "user", None), "id", "") or ""),
                    JournalMessageVersion.fingerprint == projection.fingerprint,
                    JournalMessageVersion.observation_kind == _event_kind(event),
                    JournalMessageVersion.observed_at <= utc_naive(getattr(event, "timestamp", None)),
                    JournalMessageVersion.deleted.is_(False),
                )
                .order_by(JournalMessageVersion.version.desc())
                .limit(2)
            )
        )
        .mappings()
        .all()
    )
    if not rows or (len(rows) > 1 and rows[0]["observed_at"] == rows[1]["observed_at"]):
        return None  # Identical coarse timestamps are an explicit source gap.
    return {key: rows[0][key] for key in ("message_ref", "revision", "native_message_id")}


async def observe_native_event(
    event: Any, *, mutation: str = "create", session_factory: Any = None
) -> dict[str, object] | None:
    if not journal_ready():
        return None
    channel = getattr(event, "channel", None)
    user = getattr(event, "user", None)
    if channel is None or not _native(event):
        return None
    bot = str(getattr(user, "id", "")) == str(event.account.self_id)
    if bot and mutation == "create":
        return None  # An echoed bot message is not a confirmed send receipt.
    projection = None if mutation == "delete" else _event_projection(event)
    if bot and projection is not None and not getattr(event.message, "content", ""):
        projection = receipt_projection("")
    source = None
    async with transaction(session_factory) as db:
        scope = await existing_scope(
            db, platform=str(event.account.platform), account_id=str(event.account.self_id), channel_id=str(channel.id)
        )
        if scope is None:
            return None
        if bot:
            known = await db.scalar(
                select(JournalMessage.id).where(
                    JournalMessage.scope_id == scope.id,
                    JournalMessage.native_message_id == _native(event),
                )
            )
            if known is None:
                return None
        member = getattr(event, "member", None)
        message = await observe_message(
            db,
            scope=scope,
            native_message_id=_native(event),
            direction="outgoing" if bot else "incoming",
            speaker_id=str(getattr(user, "id", "") or ""),
            speaker_name=safe_text(getattr(member, "nick", "") or getattr(user, "name", "") or "member"),
            projection=projection,
            observed_at=utc_naive(getattr(event, "timestamp", None)),
            mutation=mutation,
        )
        if message is None:
            return None
        result = {
            "message_ref": message.message_ref,
            "revision": message.version,
            "native_message_id": message.native_message_id,
        }
        if (
            not bot
            and projection is not None
            and message.direction == "incoming"
            and message.speaker_id == str(getattr(user, "id", "") or "")
        ):
            exact = await db.scalar(
                select(JournalMessageVersion.id).where(
                    JournalMessageVersion.message_id == message.id,
                    JournalMessageVersion.version == message.version,
                    JournalMessageVersion.observation_kind == mutation,
                    JournalMessageVersion.fingerprint == projection.fingerprint,
                    JournalMessageVersion.observed_at == utc_naive(getattr(event, "timestamp", None)),
                    JournalMessageVersion.deleted.is_(False),
                )
            )
            source = (
                result
                if exact is not None and _event_kind(event) == mutation
                else await _saved_source(db, scope.id, event, projection)
            )
    if source is not None:
        _cache_source(event, source)
    return result


async def capture_source(session: Any, *, session_factory: Any = None) -> dict[str, object] | None:
    """Capture the exact native event version, not the latest edited approximation."""
    if not journal_ready():
        return None
    event = session.event
    channel = getattr(event, "channel", None)
    if channel is None or not _native(event):
        return None
    cached = _cached_source(event)
    if cached is not None:
        return cached
    projection = _event_projection(event)
    async with database_session(session_factory) as db:
        scope = await existing_scope(
            db,
            platform=str(session.account.platform),
            account_id=str(session.account.self_id),
            channel_id=str(channel.id),
        )
        if scope is None:
            return None
        source = await _saved_source(db, scope.id, event, projection)
        if source is not None:
            _cache_source(event, source)
            return source
    # The first handled message can establish a real scope after the prefilter
    # observer ran. Capturing that actual event now does not fabricate a scope.
    await observe_native_event(event, session_factory=session_factory)
    cached = _cached_source(event)
    if cached is not None:
        return cached
    async with database_session(session_factory) as db:
        return await _saved_source(db, scope.id, event, projection)


async def stamp_user_input_sources(recorder: Any, session: Any, *, session_factory: Any = None) -> None:
    """Stamp the just-emitted native input; observers never append input events."""
    if not recorder.events or recorder.events[-1].event_type != "user_input":
        return
    source = await capture_source(session, session_factory=session_factory)
    if source is None:
        return
    draft = recorder.events[-1]
    recorder.events[-1] = replace(draft, payload={**draft.payload, "journal_source": source})


async def admission_sources(scope: Any, inputs: Any, *, session_factory: Any = None) -> list[dict[str, object]]:
    sources = []
    for item in inputs:
        source = await capture_source(item.session, session_factory=session_factory)
        captured: dict[str, object] = {"native_message_id": _native(item.session.event)}
        if source is not None:
            async with database_session(session_factory) as db:
                row = (
                    await db.execute(
                        select(JournalMessage.id, JournalMessageVersion.id)
                        .join(
                            JournalMessageVersion,
                            JournalMessageVersion.message_id == JournalMessage.id,
                        )
                        .where(
                            JournalMessage.scope_id == scope.id,
                            JournalMessage.message_ref == source["message_ref"],
                            JournalMessageVersion.version == source["revision"],
                        )
                    )
                ).one_or_none()
                if row:
                    captured.update(message_id=row[0], version_id=row[1])
        sources.append(captured)
    return sources


async def link_persisted_sources(db: Any, turn_id: int, events: Any) -> None:
    relevant = [event for event in events if event.event_type in {"user_input", "message_delivery"}]
    if not relevant:
        return
    turn = (
        await db.execute(
            select(
                AgentTurn.id.label("id"),
                AgentTurn.session_id.label("session_id"),
                ContextSession.scope_id.label("scope_id"),
            )
            .select_from(AgentTurn)
            .join(ContextSession, ContextSession.id == AgentTurn.session_id)
            .where(AgentTurn.id == turn_id)
        )
    ).one_or_none()
    if turn is None:
        return
    for event in relevant:
        payload = json.loads(event.payload_json)
        if not isinstance(payload, dict):
            continue
        if event.event_type == "message_delivery":
            if event.model_visible or event.status != "confirmed" or event.effect != "confirmed":
                continue
            ids, fingerprints = payload.get("native_message_ids"), payload.get("native_message_fingerprints")
            if not isinstance(ids, list) or not isinstance(fingerprints, dict):
                continue
            for native_id in ids:
                fingerprint = fingerprints.get(native_id) if isinstance(native_id, str) else None
                if not native_id or not isinstance(fingerprint, str) or len(fingerprint) != 64:
                    continue
                binding = await db.scalar(
                    select(JournalReceiptBinding).where(
                        JournalReceiptBinding.event_id == event.id, JournalReceiptBinding.native_message_id == native_id
                    )
                )
                if binding is None:
                    binding = JournalReceiptBinding(
                        scope_id=turn.scope_id,
                        turn_id=turn.id,
                        session_id=turn.session_id,
                        event_id=event.id,
                        native_message_id=native_id,
                        fingerprint=fingerprint,
                    )
                    db.add(binding)
                await _bind_receipt(db, binding)
            continue
        source = payload.get("journal_source")
        if not isinstance(source, dict) or type(source.get("revision")) is not int:
            continue
        row = (
            await db.execute(
                select(JournalMessage, JournalMessageVersion.id)
                .join(
                    JournalMessageVersion,
                    JournalMessageVersion.message_id == JournalMessage.id,
                )
                .where(
                    JournalMessage.scope_id == turn.scope_id,
                    JournalMessage.direction == "incoming",
                    JournalMessage.message_ref == source.get("message_ref"),
                    JournalMessage.native_message_id == source.get("native_message_id"),
                    JournalMessageVersion.version == source["revision"],
                    JournalMessageVersion.deleted.is_(False),
                )
            )
        ).one_or_none()
        if row is not None:
            message, version_id = row
            await _link(
                db,
                turn_id=turn.id,
                session_id=turn.session_id,
                message=message,
                version_id=version_id,
                event_id=event.id,
                relation="input",
            )


async def _bind_receipt(db: Any, binding: JournalReceiptBinding) -> None:
    row = (
        await db.execute(
            select(JournalMessage, JournalMessageVersion.id)
            .join(
                JournalMessageVersion,
                JournalMessageVersion.message_id == JournalMessage.id,
            )
            .where(
                JournalMessage.scope_id == binding.scope_id,
                JournalMessage.direction == "outgoing",
                JournalMessage.native_message_id == binding.native_message_id,
                JournalMessageVersion.fingerprint == binding.fingerprint,
                JournalMessageVersion.deleted.is_(False),
            )
            .order_by(JournalMessageVersion.version)
            .limit(1)
        )
    ).one_or_none()
    if row is not None:
        message, version_id = row
        await _link(
            db,
            turn_id=binding.turn_id,
            session_id=binding.session_id,
            message=message,
            version_id=version_id,
            event_id=binding.event_id,
            relation="delivery",
        )


async def _link(
    db: Any, *, turn_id: int, session_id: int, message: Any, version_id: int, event_id: int | None = None, relation: str
) -> None:
    base = select(JournalTurnSource).where(
        JournalTurnSource.turn_id == turn_id,
        JournalTurnSource.message_id == message.id,
        JournalTurnSource.version_id == version_id,
    )
    existing = (
        await db.scalar(base.where(JournalTurnSource.event_id == event_id))
        if event_id is not None
        else await db.scalar(base)
    )
    if existing is not None:
        return
    placeholder = await db.scalar(base.where(JournalTurnSource.event_id.is_(None))) if event_id is not None else None
    if placeholder is not None:
        placeholder.event_id = event_id
        placeholder.relation = relation
    else:
        db.add(
            JournalTurnSource(
                turn_id=turn_id,
                session_id=session_id,
                message_id=message.id,
                version_id=version_id,
                event_id=event_id,
                relation=relation,
            )
        )
    message.revision = await record_activity_change(
        db, scope_id=message.scope_id, session_id=message.receive_session_id, kind="message", ref=message.message_ref
    )
    await record_turn_change(db, turn_id)


async def observe_receipts(event: SendResponse, *, turn_id: int | None = None, session_factory: Any = None) -> None:
    if not journal_ready() or not event.result:
        return
    async with transaction(session_factory) as db:
        scope = await existing_scope(
            db,
            platform=str(event.account.platform),
            account_id=str(event.account.self_id),
            channel_id=str(event.channel),
        )
        if scope is None:
            return
        turn = (
            (
                await db.execute(
                    select(AgentTurn.id.label("id"), AgentTurn.session_id.label("session_id"))
                    .select_from(AgentTurn)
                    .join(ContextSession, ContextSession.id == AgentTurn.session_id)
                    .where(AgentTurn.id == turn_id, ContextSession.scope_id == scope.id)
                )
            ).one_or_none()
            if turn_id is not None
            else None
        )
        now = datetime.utcnow()
        bot = event.account.self_info.user
        for receipt in event.result:
            if not receipt.id:
                continue
            projection = receipt_projection(receipt.content)
            message = await observe_message(
                db,
                scope=scope,
                native_message_id=str(receipt.id),
                direction="outgoing",
                speaker_id=str(event.account.self_id),
                speaker_name=safe_text(getattr(bot, "name", "") or "bot"),
                projection=projection,
                observed_at=now,
                created_at=now,
            )
            if message is not None and turn is not None:
                version_id = await db.scalar(
                    select(JournalMessageVersion.id).where(
                        JournalMessageVersion.message_id == message.id,
                        JournalMessageVersion.version == message.version,
                    )
                )
                if version_id is not None:
                    await _link(
                        db,
                        turn_id=turn.id,
                        session_id=turn.session_id,
                        message=message,
                        version_id=version_id,
                        relation="delivery",
                    )
            if message is not None:
                bindings = (
                    await db.scalars(
                        select(JournalReceiptBinding).where(
                            JournalReceiptBinding.scope_id == scope.id,
                            JournalReceiptBinding.native_message_id == str(receipt.id),
                        )
                    )
                ).all()
                for binding in bindings:
                    await _bind_receipt(db, binding)


def install_journal_observer(*, session_factory: Any = None):
    """Install outside conversation filters; disposer drains receipt-only work."""
    scope = Scope.of()
    tasks: set[asyncio.Task[None]] = set()
    closed = False

    async def created(event: MessageCreatedEvent) -> None:
        if not closed:
            await observe_native_event(event, session_factory=session_factory)

    async def updated(event: MessageUpdatedEvent) -> None:
        if not closed:
            await observe_native_event(event, mutation="update", session_factory=session_factory)

    async def deleted(event: MessageDeletedEvent) -> None:
        if not closed:
            await observe_native_event(event, mutation="delete", session_factory=session_factory)

    def settled(task: asyncio.Task[None]) -> None:
        tasks.discard(task)
        if not task.cancelled() and task.exception() is not None:
            _LOGGER.warning("Confirmed receipt archive failed: " + type(task.exception()).__name__)

    async def sent(event: SendResponse) -> None:
        if closed or not journal_ready() or not event.result:
            return
        access = current_agent_access() if current_agent_access_is_live() else None
        task = asyncio.create_task(
            observe_receipts(event, turn_id=access.turn_id if access else None, session_factory=session_factory)
        )
        tasks.add(task)
        task.add_done_callback(settled)
        # Never await storage inside the sender's confirmed-send boundary.

    scope.register(created, event=MessageCreatedEvent, priority=-2000)
    scope.register(updated, event=MessageUpdatedEvent, priority=-2000)
    scope.register(deleted, event=MessageDeletedEvent, priority=-2000)
    scope.register(sent, event=SendResponse, priority=-900)

    async def dispose() -> None:
        nonlocal closed
        closed = True
        disposals = scope.dispose()
        pending = asyncio.gather(*tuple(tasks), *(disposals or ()), return_exceptions=True)
        cancelled = False
        while not pending.done():
            try:
                await asyncio.shield(pending)
            except asyncio.CancelledError:
                cancelled = True
        pending.result()
        if cancelled:
            raise asyncio.CancelledError

    return dispose


async def source_is_current(session_or_scope: Any, source: Any, *, session_factory: Any = None, db: Any = None) -> bool:
    """Check the current source inside an optional caller-owned answer fence."""
    if not journal_ready() or not isinstance(source, dict) or type(source.get("revision")) is not int:
        return False
    if db is None:
        async with database_session(session_factory) as owned:
            return await source_is_current(session_or_scope, source, db=owned)
    if hasattr(session_or_scope, "account"):
        native = session_or_scope
        if _native(native.event) != source.get("native_message_id"):
            return False
        scope = await existing_scope(
            db,
            platform=str(native.account.platform),
            account_id=str(native.account.self_id),
            channel_id=str(native.channel.id),
        )
        if scope is None:
            return False
        scope_id = scope.id
    else:
        scope_id = session_or_scope if type(session_or_scope) is int else getattr(session_or_scope, "id", None)
    if type(scope_id) is not int:
        return False
    return (
        await db.scalar(
            select(JournalMessage.id)
            .join(
                JournalMessageVersion,
                (JournalMessageVersion.message_id == JournalMessage.id)
                & (JournalMessageVersion.version == JournalMessage.version),
            )
            .where(
                JournalMessage.scope_id == scope_id,
                JournalMessage.message_ref == source.get("message_ref"),
                JournalMessage.native_message_id == source.get("native_message_id"),
                JournalMessageVersion.version == source["revision"],
                JournalMessageVersion.deleted.is_(False),
            )
        )
        is not None
    )
