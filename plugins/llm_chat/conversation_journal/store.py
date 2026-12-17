"""Scope-bound administrative archive and exact message versions."""

from __future__ import annotations

import json
import base64
from typing import Any
import asyncio
from secrets import token_hex
import binascii
from datetime import datetime

from sqlalchemy import LargeBinary, or_, and_, case, cast, func, select
from sqlalchemy.orm import defer, aliased
from entari_plugin_database import Base, get_session

from .models import (
    JournalMessage,
    JournalTurnSource,
    JournalMessageVersion,
    JournalReceiptBinding,
    JournalCollectionState,
)
from ..models import AgentTurn, ChatScope, AgentEvent, ContextSession
from .projection import MessageProjection, utc_naive
from ..activity_changes import ActivityScope, record_turn_change, record_activity_change, initialize_activity_changes
from ..db import transaction
from ..companion_admin_projection import CompanionAdminError, utc
from ..core.image_origin import ImageOrigin, MAX_RECEIPT_ORIGIN_BYTES, MAX_RECEIPT_IMAGES, read_image_origin
from ..agent_attachments import MAX_EVENT_ATTACHMENTS
from ..session_activity_context import decode_prefix

_INITIALIZE_LOCK = asyncio.Lock()
_INSTANCE = token_hex(16)
_READY = False
_TABLES = [
    JournalCollectionState.__table__,
    JournalMessage.__table__,
    JournalMessageVersion.__table__,
    JournalTurnSource.__table__,
    JournalReceiptBinding.__table__,
]


async def initialize_journal_store(*, session_factory: Any = get_session, now: datetime | None = None) -> None:
    """Additive, idempotent startup; never synthesize old messages."""
    global _READY
    async with _INITIALIZE_LOCK:
        async with transaction(session_factory) as db:
            await initialize_activity_changes(db)
            connection = await db.connection()
            await connection.run_sync(lambda sync: Base.metadata.create_all(sync, tables=_TABLES))
            for table in (AgentEvent.__table__, JournalMessage.__table__):
                for index in table.indexes:
                    if index.name in {"ix_chat_agent_event_activity", "ix_chat_journal_message_scope_time"}:
                        await connection.run_sync(lambda sync, index=index: index.create(sync, checkfirst=True))
            state = await db.get(JournalCollectionState, 1)
            moment = utc_naive(now)
            if state is None:
                db.add(JournalCollectionState(id=1, started_at=moment, instance_id=_INSTANCE, gaps_json="[]"))
            elif state.instance_id != _INSTANCE:
                gaps = json.loads(state.gaps_json)
                gaps.append(
                    {
                        "from": utc(state.last_observed_at or state.started_at),
                        "to": utc(moment),
                        "reason": "process_restart_unobserved_interval",
                    }
                )
                state.gaps_json = json.dumps(gaps, separators=(",", ":"))
                state.instance_id = _INSTANCE
        _READY = True


def journal_ready() -> bool:
    """Native listeners remain read-only/no-op until schema initialization commits."""
    return _READY


async def _receive_session(db: Any, scope_id: int) -> int | None:
    return await db.scalar(
        select(ContextSession.id)
        .where(
            ContextSession.scope_id == scope_id,
            ContextSession.purpose == "chat",
            ContextSession.status == "active",
            ContextSession.reminder_task_ref == "",
        )
        .order_by(ContextSession.sequence.desc())
        .limit(1)
    )


async def observe_message(
    db: Any,
    *,
    scope: ChatScope,
    native_message_id: str,
    direction: str,
    speaker_id: str,
    speaker_name: str,
    projection: MessageProjection | None,
    observed_at: datetime,
    created_at: datetime | None = None,
    mutation: str = "create",
) -> JournalMessage | None:
    """Record a real event within the caller's transaction; never make a chat scope."""
    if not native_message_id or direction not in {"incoming", "outgoing"}:
        return None
    message = await db.scalar(
        select(JournalMessage).where(
            JournalMessage.scope_id == scope.id,
            JournalMessage.native_message_id == native_message_id,
        )
    )
    if message is None:
        # A delete without an observed body is still a genuine native tombstone.
        receive = await _receive_session(db, scope.id)
        message = JournalMessage(
            scope_id=scope.id,
            native_message_id=native_message_id,
            direction=direction,
            speaker_id=speaker_id,
            speaker_name=speaker_name,
            receive_session_id=receive,
            created_at=utc_naive(created_at or observed_at),
            observed_at=utc_naive(observed_at),
        )
        db.add(message)
        await db.flush()
    previous = (
        await db.scalar(
            select(JournalMessageVersion).where(
                JournalMessageVersion.message_id == message.id,
                JournalMessageVersion.version == message.version,
            )
        )
        if message.version
        else None
    )
    deleted = mutation == "delete"
    if previous is not None and (
        (deleted and previous.deleted)
        or (
            mutation != "update"
            and not deleted
            and not previous.deleted
            and projection is not None
            and previous.fingerprint == projection.fingerprint
            and previous.content_available == projection.content_available
        )
    ):
        return message
    if previous is not None and previous.deleted:
        return message  # A deleted native ID cannot be revived by a stale event.
    if previous is not None and direction == "outgoing" and not deleted and (
        projection is None or not projection.content_available
    ):
        # Empty protocol echoes report no new body, not removal of the retained
        # body. An explicit native delete remains a separate tombstone.
        return message
    if previous is not None and mutation == "create":
        # Create echoes cannot revise/resurrect an existing native source. Only
        # an initially body-less receipt may gain its genuine returned body.
        if direction == "incoming" or previous.deleted or previous.edited or previous.content_available:
            return message
        if projection is None or not projection.content_available:
            return message
    # Do not allow a stale created event to resurrect a known deletion/edit.
    if previous is not None and utc_naive(observed_at) < previous.observed_at:
        return message
    version = JournalMessageVersion(
        message_id=message.id,
        version=message.version + 1,
        fingerprint="deleted" if deleted else projection.fingerprint if projection else "unavailable",
        observation_kind=mutation,
        content=previous.content if deleted and previous else projection.content if projection else "",
        content_available=previous.content_available
        if deleted and previous
        else projection.content_available
        if projection
        else False,
        image_count=previous.image_count if deleted and previous else projection.image_count if projection else 0,
        reply_to_native_id=previous.reply_to_native_id
        if deleted and previous
        else projection.reply_to_native_id
        if projection
        else "",
        no_save=previous.no_save if deleted and previous else projection.no_save if projection else False,
        deleted=deleted,
        edited=mutation == "update" or (previous.edited if previous else False),
        observed_at=utc_naive(observed_at),
    )
    db.add(version)
    message.version = version.version
    message.observed_at = version.observed_at
    message.revision = await record_activity_change(
        db,
        scope_id=scope.id,
        session_id=message.receive_session_id,
        kind="message",
        ref=message.message_ref,
    )
    await _touch_linked_turns(db, message.id)
    state = await db.get(JournalCollectionState, 1)
    if state is not None:
        state.last_observed_at = max(state.last_observed_at or version.observed_at, version.observed_at)
    return message


async def existing_scope(db: Any, *, platform: str, account_id: str, channel_id: str) -> ChatScope | None:
    return await db.scalar(
        select(ChatScope).where(
            ChatScope.platform == platform,
            ChatScope.account_id == account_id,
            ChatScope.channel_id == channel_id,
        )
    )


def _membership(source: Any) -> Any:
    if isinstance(source, ActivityScope):
        return JournalMessage.scope_id == source.scope_id
    return or_(
        JournalMessage.receive_session_id == source.id,
        select(JournalTurnSource.id)
        .where(
            JournalTurnSource.message_id == JournalMessage.id,
            JournalTurnSource.session_id == source.id,
        )
        .correlate(JournalMessage)
        .exists(),
    )


async def _validate_source(db: Any, source: Any) -> ChatScope:
    if isinstance(source, ActivityScope):
        scope = await db.get(ChatScope, source.scope_id)
        if scope is None or scope.scope_ref != source.scope_ref:
            raise CompanionAdminError("Unknown journal scope", code="scope_not_found", status=404)
        return scope
    native = (
        await db.execute(
            select(ContextSession.scope_id, ContextSession.session_ref).where(ContextSession.id == source.id)
        )
    ).one_or_none()
    scope = await db.get(ChatScope, source.scope_id)
    if (
        native is None
        or scope is None
        or (native.scope_id, native.session_ref) != (source.scope_id, source.session_ref)
    ):
        raise CompanionAdminError("Unknown journal session", code="session_not_found", status=404)
    return scope


def _native_image_origins(
    raw: bytes | None, native_id: str, fingerprint: str, image_count: int,
) -> dict[int, ImageOrigin]:
    entries, omitted = decode_prefix(raw, MAX_RECEIPT_ORIGIN_BYTES)
    if omitted or not isinstance(entries, list) or len(entries) > MAX_EVENT_ATTACHMENTS:
        return {}
    known: dict[int, ImageOrigin] = {}
    seen: set[int] = set()
    for item in entries:
        if not isinstance(item, dict) or item.get("native_message_id") != native_id:
            continue
        index = item.get("index")
        if (
            item.get("fingerprint") != fingerprint or type(index) is not int
            or not 0 <= index < min(image_count, MAX_RECEIPT_IMAGES) or index in seen
        ):
            return {}
        seen.add(index)
        if item.get("no_save") is True or item.get("capture_status") in ("redacted", "overflow"):
            continue
        if origin := read_image_origin(item.get("origin")):
            known[index] = origin
    return known


async def _project_rows(
    db: Any,
    source: Any,
    scope: ChatScope,
    rows: list[Any],
    *,
    full: bool = False,
    reading: bool = False,
    previews: dict[int, tuple[str, int]] | None = None,
) -> list[dict[str, object]]:
    if not rows:
        return []
    ids = [message.id for message, _ in rows]
    receive_ids = {message.receive_session_id for message, _ in rows if message.receive_session_id is not None}
    receive_refs = (
        dict(
            (
                await db.execute(
                    select(ContextSession.id, ContextSession.session_ref).where(
                        ContextSession.scope_id == scope.id, ContextSession.id.in_(receive_ids)
                    )
                )
            ).all()
        )
        if receive_ids
        else {}
    )
    turns: dict[int, list[str]] = {key: [] for key in ids}
    for message_id, ref in (
        await db.execute(
            select(JournalTurnSource.message_id, AgentTurn.turn_ref)
            .join(
                AgentTurn,
                AgentTurn.id == JournalTurnSource.turn_id,
            )
            .join(ContextSession, ContextSession.id == AgentTurn.session_id)
            .where(JournalTurnSource.message_id.in_(ids), ContextSession.scope_id == source.scope_id)
            .where(ContextSession.id == source.id if reading else True)
        )
    ).all():
        if ref not in turns[message_id]:
            turns[message_id].append(ref)
    deliveries: dict[int, list[str]] = {key: [] for key in ids}
    origin_links: dict[int, dict[int, tuple[str, str]]] = {key: {} for key in ids}
    for message_id, event_ref, event_id, native_id, fingerprint in (
        await db.execute(
            select(
                JournalTurnSource.message_id, AgentEvent.event_ref, AgentEvent.id,
                JournalReceiptBinding.native_message_id, JournalReceiptBinding.fingerprint,
            )
            .select_from(JournalTurnSource)
            .join(AgentEvent, and_(
                AgentEvent.id == JournalTurnSource.event_id,
                AgentEvent.turn_id == JournalTurnSource.turn_id,
            ))
            .join(AgentTurn, AgentTurn.id == AgentEvent.turn_id)
            .join(ContextSession, and_(
                ContextSession.id == AgentTurn.session_id,
                ContextSession.id == JournalTurnSource.session_id,
            ))
            .join(JournalMessage, JournalMessage.id == JournalTurnSource.message_id)
            .join(JournalMessageVersion, and_(
                JournalMessageVersion.id == JournalTurnSource.version_id,
                JournalMessageVersion.message_id == JournalMessage.id,
                JournalMessageVersion.version == JournalMessage.version,
            ))
            .join(JournalReceiptBinding, and_(
                JournalReceiptBinding.event_id == AgentEvent.id,
                JournalReceiptBinding.scope_id == JournalMessage.scope_id,
                JournalReceiptBinding.turn_id == JournalTurnSource.turn_id,
                JournalReceiptBinding.session_id == JournalTurnSource.session_id,
                JournalReceiptBinding.native_message_id == JournalMessage.native_message_id,
                JournalReceiptBinding.fingerprint == JournalMessageVersion.fingerprint,
            ))
            .where(
                JournalMessage.id.in_(ids),
                JournalMessage.scope_id == source.scope_id,
                ContextSession.scope_id == source.scope_id,
                ContextSession.id == source.id if reading else True,
                JournalMessage.direction == "outgoing",
                JournalTurnSource.relation == "delivery",
                JournalMessageVersion.deleted.is_(False),
                AgentEvent.event_type == "message_delivery",
                AgentEvent.status == "confirmed",
                AgentEvent.effect == "confirmed",
                AgentEvent.model_visible.is_(False),
            )
            .order_by(AgentEvent.sequence, AgentEvent.id)
        )
    ).all():
        if event_ref not in deliveries[message_id]:
            deliveries[message_id].append(event_ref)
        origin_links[message_id][event_id] = (native_id, fingerprint)
    candidates = {
        message.id: (version.image_count, next(iter(origin_links[message.id].items())))
        for message, version in rows
        if reading and len(origin_links[message.id]) == 1 and version.content_available
        and not version.deleted and not version.no_save and not version.edited and version.image_count
    }
    image_origins: dict[int, dict[int, ImageOrigin]] = {}
    if candidates:
        safe = case((func.json_valid(AgentEvent.payload_json) == 1, AgentEvent.payload_json), else_="{}")
        proofs = dict((await db.execute(select(
            AgentEvent.id,
            func.substr(cast(func.json_extract(safe, "$.receipt_image_origins"), LargeBinary),
                        1, MAX_RECEIPT_ORIGIN_BYTES + 1),
        ).where(
            AgentEvent.id.in_({event_id for _, (event_id, _) in candidates.values()}),
            func.json_extract(safe, "$.capture_status").in_(("complete", "partial")),
            func.coalesce(func.json_type(safe, "$.no_save"), "null") != "true",
        ))).all())
        image_origins = {
            message_id: _native_image_origins(proofs.get(event_id), native_id, fingerprint, count)
            for message_id, (count, (event_id, (native_id, fingerprint))) in candidates.items()
        }
    reply_ids = [version.reply_to_native_id for _, version in rows if version.reply_to_native_id]
    replies = (
        dict(
            (
                await db.execute(
                    select(JournalMessage.native_message_id, JournalMessage.message_ref).where(
                        JournalMessage.scope_id == source.scope_id,
                        JournalMessage.native_message_id.in_(reply_ids),
                        _membership(source),
                    )
                )
            ).all()
        )
        if reply_ids
        else {}
    )
    output = []
    for message, version in rows:
        preview, content_chars = (
            previews[version.id] if previews is not None else (version.content, len(version.content))
        )
        known_origins = image_origins.get(message.id, {})
        body: dict[str, object] = {
            "message_ref": message.message_ref,
            "direction": message.direction,
            "speaker": {
                "name": message.speaker_name,
                "role": "assistant" if message.direction == "outgoing" else "user",
            },
            "content": preview,
            "content_chars": content_chars,
            "content_truncated": len(preview) < content_chars,
            "content_available": version.content_available,
            "deleted": version.deleted,
            "edited": version.edited,
            "images": [
                {
                    "index": index,
                    "loadable": bool(
                        message.native_message_id
                        and version.content_available
                        and not version.deleted
                        and not version.no_save
                        and index < 32
                    ),
                    **({"origin": known_origins[index]} if index in known_origins else {}),
                }
                for index in range(min(version.image_count, 32) if reading else version.image_count)
            ],
            "reply_to_message_ref": replies.get(version.reply_to_native_id),
            "turn_refs": turns[message.id],
            "delivery_event_refs": deliveries[message.id],
            "source_revision": version.version,
        }
        if full:
            body["versions"] = [
                {
                    "source_revision": item.version,
                    "content": item.content,
                    "content_available": item.content_available,
                    "observation_kind": item.observation_kind,
                    "deleted": item.deleted,
                    "edited": item.edited,
                    "observed_at": utc(item.observed_at),
                    "images": [{"index": index, "loadable": False} for index in range(item.image_count)],
                }
                for item in (
                    await db.scalars(
                        select(JournalMessageVersion)
                        .where(
                            JournalMessageVersion.message_id == message.id,
                        )
                        .order_by(JournalMessageVersion.version)
                    )
                ).all()
            ]
        output.append(
            {
                "kind": "message",
                "key": "message:" + message.message_ref,
                "scope_ref": scope.scope_ref,
                "session_ref": receive_refs.get(message.receive_session_id),
                "created_at": utc(message.created_at),
                "revision": message.revision,
                "message": body,
            }
        )
    return output


async def message_candidates(
    source: Any,
    *,
    before: tuple[datetime, str] | None = None,
    limit: int = 101,
    refs: list[str] | None = None,
    max_id: int | None = None,
    session_factory: Any = get_session,
) -> list[dict[str, object]]:
    if type(limit) is not int or not 1 <= limit <= 101:
        raise CompanionAdminError("Invalid message candidate limit")
    async with session_factory() as db:
        scope = await _validate_source(db, source)
        key = "message:" + JournalMessage.message_ref
        statement = (
            select(
                JournalMessage,
                JournalMessageVersion,
                func.substr(JournalMessageVersion.content, 1, 800),
                func.length(JournalMessageVersion.content),
            )
            .options(defer(JournalMessageVersion.content))
            .join(
                JournalMessageVersion,
                and_(
                    JournalMessageVersion.message_id == JournalMessage.id,
                    JournalMessageVersion.version == JournalMessage.version,
                ),
            )
            .where(JournalMessage.scope_id == source.scope_id, _membership(source))
        )
        if before is not None:
            stamp, at_key = before
            statement = statement.where(
                or_(JournalMessage.created_at < stamp, and_(JournalMessage.created_at == stamp, key < at_key))
            )
        if refs is not None:
            statement = statement.where(JournalMessage.message_ref.in_(refs))
        if max_id is not None:
            statement = statement.where(JournalMessage.id <= max_id)
        rows = (await db.execute(statement.order_by(JournalMessage.created_at.desc(), key.desc()).limit(limit))).all()
        pairs = [(message, version) for message, version, _, _ in rows]
        previews = {version.id: (preview, int(chars)) for _, version, preview, chars in rows}
        return await _project_rows(db, source, scope, pairs, previews=previews)


async def message_max_id(source: Any, *, session_factory: Any = get_session) -> int:
    async with session_factory() as db:
        await _validate_source(db, source)
        return int(
            await db.scalar(
                select(func.max(JournalMessage.id)).where(
                    JournalMessage.scope_id == source.scope_id,
                    _membership(source),
                )
            )
            or 0
        )


async def message_coverage(source: Any, *, session_factory: Any = get_session) -> dict[str, object]:
    async with session_factory() as db:
        await _validate_source(db, source)
        state = await db.get(JournalCollectionState, 1)
        unassociated = int(
            await db.scalar(
                select(func.count(JournalMessage.id)).where(
                    JournalMessage.scope_id == source.scope_id, JournalMessage.receive_session_id.is_(None)
                )
            )
            or 0
        )
        return {
            "collection_started_at": utc(state.started_at) if state else None,
            "archive_complete": False,
            "legacy_complete": False,
            "status": "collecting" if state and journal_ready() else "not_ready",
            "gaps": json.loads(state.gaps_json) if state else [],
            "receive_session_unknown_count": unassociated,
            "limitations": [
                "Only native events observed while this runtime was active are archived.",
                "The observer is gated until startup initialization commits; pre-readiness events are not collected.",
                (
                    "Messages before collection and transport delivery gaps are unknown; "
                    "legacy perception is not a complete archive."
                ),
                (
                    "A scope without an active ordinary session is archived without inventing a receive-session; "
                    "later actual turn links remain separate."
                ),
                "Image bytes are not collected by the journal.",
            ],
        }


def _page_cursor(source: Any, maximum: int, item: dict[str, object]) -> str:
    return (
        base64.urlsafe_b64encode(
            json.dumps(
                {
                    "v": 1,
                    "scope": source.scope_id,
                    "session": source.session_ref,
                    "max": maximum,
                    "at": item["created_at"],
                    "key": item["key"],
                },
                separators=(",", ":"),
            ).encode()
        )
        .decode()
        .rstrip("=")
    )


async def message_page(
    source: Any, *, limit: int = 50, cursor: str = "", session_factory: Any = get_session
) -> dict[str, object]:
    if type(limit) is not int or not 1 <= limit <= 100:
        raise CompanionAdminError("Message limit must be between 1 and 100")
    before = None
    if cursor:
        try:
            if not isinstance(cursor, str) or len(cursor) > 1500:
                raise ValueError
            value = json.loads(base64.b64decode(cursor + "=" * (-len(cursor) % 4), altchars=b"-_", validate=True))
            if (value["v"], value["scope"], value["session"]) != (1, source.scope_id, source.session_ref):
                raise ValueError
            maximum = value["max"]
            if type(maximum) is not int or maximum < 0 or not isinstance(value["key"], str):
                raise ValueError
            moment = datetime.fromisoformat(value["at"])
            if moment.tzinfo is None:
                raise ValueError
            before = (utc_naive(moment), value["key"])
        except (ValueError, TypeError, KeyError, binascii.Error, UnicodeError, RecursionError):
            raise CompanionAdminError("Invalid message cursor", code="invalid_cursor") from None
    else:
        maximum = await message_max_id(source, session_factory=session_factory)
    rows = await message_candidates(
        source, before=before, limit=limit + 1, max_id=maximum, session_factory=session_factory
    )
    more = len(rows) > limit
    rows = rows[:limit]
    return {
        "items": list(reversed(rows)),
        "next_cursor": _page_cursor(source, maximum, rows[-1]) if more else "",
        "coverage": await message_coverage(source, session_factory=session_factory),
    }


async def message_detail(
    source: Any, message_ref: str, *, session_factory: Any = get_session, reading: bool = False
) -> dict[str, object]:
    async with session_factory() as db:
        scope = await _validate_source(db, source)
        rows = (
            await db.execute(
                select(JournalMessage, JournalMessageVersion)
                .join(
                    JournalMessageVersion,
                    and_(
                        JournalMessageVersion.message_id == JournalMessage.id,
                        JournalMessageVersion.version == JournalMessage.version,
                    ),
                )
                .where(
                    JournalMessage.scope_id == source.scope_id,
                    JournalMessage.message_ref == message_ref,
                    _membership(source),
                )
            )
        ).all()
        if not rows:
            raise CompanionAdminError("Unknown message", code="message_not_found", status=404)
        items = await _project_rows(
            db, source, scope, list(rows), full=not reading, reading=reading
        )
        return items[0]


async def messages_for_turns(
    source: Any, turn_refs: list[str], *, session_factory: Any = get_session
) -> dict[str, list[str]]:
    if not turn_refs:
        return {}
    async with session_factory() as db:
        await _validate_source(db, source)
        rows = (
            await db.execute(
                select(AgentTurn.turn_ref, JournalMessage.message_ref)
                .select_from(JournalTurnSource)
                .join(AgentTurn, AgentTurn.id == JournalTurnSource.turn_id)
                .join(JournalMessage, JournalMessage.id == JournalTurnSource.message_id)
                .where(
                    JournalMessage.scope_id == source.scope_id, AgentTurn.turn_ref.in_(turn_refs), _membership(source)
                )
            )
        ).all()
        output: dict[str, list[str]] = {}
        for turn_ref, message_ref in rows:
            if message_ref not in output.setdefault(turn_ref, []):
                output[turn_ref].append(message_ref)
        return output


async def native_message_state(
    scope_id: int, native_message_id: str, *, session_factory: Any = get_session
) -> dict[str, object] | None:
    async with session_factory() as db:
        row = (
            (
                await db.execute(
                    select(
                        ChatScope.id.label("scope_id"),
                        ChatScope.platform,
                        ChatScope.account_id,
                        ChatScope.channel_id,
                        JournalMessage.native_message_id,
                        JournalMessage.message_ref,
                        JournalMessageVersion.version.label("revision"),
                        JournalMessageVersion.deleted,
                        JournalMessageVersion.no_save,
                        JournalMessage.speaker_id,
                        JournalMessage.direction,
                        JournalMessageVersion.image_count,
                        JournalMessageVersion.content_available,
                        JournalMessageVersion.fingerprint,
                        JournalMessageVersion.reply_to_native_id,
                    )
                    .select_from(JournalMessage)
                    .join(
                        JournalMessageVersion,
                        and_(
                            JournalMessageVersion.message_id == JournalMessage.id,
                            JournalMessageVersion.version == JournalMessage.version,
                        ),
                    )
                    .join(ChatScope, ChatScope.id == JournalMessage.scope_id)
                    .where(JournalMessage.scope_id == scope_id, JournalMessage.native_message_id == native_message_id)
                )
            )
            .mappings()
            .one_or_none()
        )
        return {**row, "image_available": False} if row is not None else None


async def authorize_message_image(
    scope_id: int, message_ref: str, index: int, *, session_factory: Any = get_session
) -> dict[str, object] | None:
    if type(index) is not int or index < 0:
        return None
    async with session_factory() as db:
        native = await db.scalar(
            select(JournalMessage.native_message_id).where(
                JournalMessage.scope_id == scope_id, JournalMessage.message_ref == message_ref
            )
        )
    state = await native_message_state(scope_id, native, session_factory=session_factory) if native else None
    return state if state and not state["deleted"] and not state["no_save"] and index < state["image_count"] else None


async def touch_message(db: Any, *, scope_id: int, message_ref: str) -> int | None:
    """Refresh safe derived metadata without changing the native content version."""
    message = await db.scalar(
        select(JournalMessage).where(
            JournalMessage.scope_id == scope_id,
            JournalMessage.message_ref == message_ref,
        )
    )
    if message is None:
        return None
    message.revision = await record_activity_change(
        db, scope_id=scope_id, session_id=message.receive_session_id, kind="message", ref=message_ref
    )
    await _touch_linked_turns(db, message.id)
    return message.revision


async def _touch_linked_turns(db: Any, message_id: int) -> None:
    turn_ids = (
        await db.scalars(select(JournalTurnSource.turn_id).where(JournalTurnSource.message_id == message_id).distinct())
    ).all()
    for turn_id in turn_ids:
        await record_turn_change(db, turn_id)


async def message_directions_for_turns(
    source: Any,
    turn_refs: list[str],
    *,
    session_factory: Any = get_session,
) -> dict[str, dict[str, object]]:
    """Suppress only complete native event sets at their exact rendered revision."""
    if not turn_refs:
        return {}
    current = aliased(JournalMessageVersion)
    async with session_factory() as db:
        await _validate_source(db, source)
        rows = (
            await db.execute(
                select(
                    AgentTurn.turn_ref,
                    JournalMessage.id,
                    JournalMessage.native_message_id,
                    JournalMessage.direction,
                    JournalTurnSource.event_id,
                    JournalTurnSource.relation,
                    JournalMessageVersion.id,
                    current.id,
                    JournalMessageVersion.content_available,
                    current.content_available,
                    current.deleted,
                )
                .select_from(JournalTurnSource)
                .join(AgentTurn, AgentTurn.id == JournalTurnSource.turn_id)
                .join(ContextSession, ContextSession.id == AgentTurn.session_id)
                .join(JournalMessage, JournalMessage.id == JournalTurnSource.message_id)
                .join(
                    JournalMessageVersion,
                    and_(
                        JournalMessageVersion.id == JournalTurnSource.version_id,
                        JournalMessageVersion.message_id == JournalMessage.id,
                    ),
                )
                .join(current, and_(current.message_id == JournalMessage.id, current.version == JournalMessage.version))
                .where(
                    JournalMessage.scope_id == source.scope_id,
                    ContextSession.scope_id == source.scope_id,
                    AgentTurn.turn_ref.in_(turn_refs),
                    _membership(source),
                )
            )
        ).all()
        events = (
            await db.execute(
                select(
                    AgentTurn.turn_ref,
                    AgentEvent.id,
                    AgentEvent.event_ref,
                    AgentEvent.event_type,
                    case(
                        (
                            func.json_valid(AgentEvent.payload_json) == 1,
                            func.coalesce(func.json_array_length(AgentEvent.payload_json, "$.native_message_ids"), 0),
                        ),
                        else_=0,
                    ),
                )
                .select_from(AgentEvent)
                .join(AgentTurn, AgentTurn.id == AgentEvent.turn_id)
                .join(ContextSession, ContextSession.id == AgentTurn.session_id)
                .where(
                    ContextSession.scope_id == source.scope_id,
                    AgentTurn.turn_ref.in_(turn_refs),
                    or_(
                        AgentEvent.event_type == "user_input",
                        and_(
                            AgentEvent.event_type == "message_delivery",
                            AgentEvent.status == "confirmed",
                            AgentEvent.effect == "confirmed",
                            AgentEvent.model_visible.is_(False),
                        ),
                    ),
                )
                .order_by(AgentTurn.id, AgentEvent.sequence)
            )
        ).all()
        binding_rows = (
            await db.execute(
                select(JournalReceiptBinding.event_id, JournalReceiptBinding.native_message_id)
                .join(AgentTurn, AgentTurn.id == JournalReceiptBinding.turn_id)
                .where(JournalReceiptBinding.scope_id == source.scope_id, AgentTurn.turn_ref.in_(turn_refs))
            )
        ).all()
    links_by_event: dict[int, list[tuple[str, str, bool]]] = {}
    counts: dict[str, dict[str, set[int]]] = {}
    unbound: set[tuple[str, str]] = set()
    for (
        turn_ref,
        message_id,
        native_id,
        direction,
        event_id,
        relation,
        captured_id,
        current_id,
        captured_ok,
        current_ok,
        deleted,
    ) in rows:
        available = bool(captured_id == current_id and captured_ok and current_ok and not deleted)
        per_turn = counts.setdefault(turn_ref, {"incoming": set(), "outgoing": set()})
        if available:
            per_turn[direction].add(message_id)
        if event_id is None:
            unbound.add((turn_ref, direction))
        else:
            links_by_event.setdefault(event_id, []).append((native_id, relation, available))
    bindings: dict[int, set[str]] = {}
    for event_id, native_id in binding_rows:
        bindings.setdefault(event_id, set()).add(native_id)
    event_groups: dict[str, dict[str, list[tuple[str, bool]]]] = {}
    for turn_ref, event_id, event_ref, kind, expected_count in events:
        groups = event_groups.setdefault(turn_ref, {"incoming": [], "outgoing": []})
        direction = "incoming" if kind == "user_input" else "outgoing"
        expected_relation = "input" if direction == "incoming" else "delivery"
        entries = links_by_event.get(event_id, [])
        native_ids = {entry[0] for entry in entries}
        complete = bool(entries) and all(entry[1] == expected_relation and entry[2] for entry in entries)
        if direction == "incoming":
            complete = complete and len(native_ids) == 1
        else:
            complete = (
                complete
                and expected_count > 0
                and expected_count == len(native_ids)
                and native_ids == bindings.get(event_id, set())
            )
        groups[direction].append((event_ref, complete))
    result: dict[str, dict[str, object]] = {}
    for turn_ref, directions in counts.items():
        groups = event_groups.get(turn_ref, {"incoming": [], "outgoing": []})
        value: dict[str, object] = {}
        for direction, message_ids in directions.items():
            expected = groups[direction]
            refs = [ref for ref, complete in expected if complete]
            value[direction] = bool(expected) and len(refs) == len(expected) and (turn_ref, direction) not in unbound
            value[direction + "_count"] = len(message_ids)
            value[direction + "_event_count"] = len(refs)
            value[direction + "_event_refs"] = refs
        result[turn_ref] = value
    return result
