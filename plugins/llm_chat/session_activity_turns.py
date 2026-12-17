"""Render uncovered conversation content and retained context, never native audit bodies."""

from __future__ import annotations

from collections.abc import AsyncIterator
from collections import Counter, defaultdict
from datetime import datetime
from typing import Any, Literal, NotRequired, TypedDict
from urllib.parse import quote

from sqlalchemy import LargeBinary, and_, case, cast, func, or_, select
from sqlalchemy.orm import load_only

from .activity_changes import ActivityChange
from .agent_attachments import MAX_EVENT_ATTACHMENTS, MAX_INPUT_AUDIT_ATTACHMENTS, is_agent_attachment
from .companion_admin_projection import utc
from .core.image_origin import read_image_origin
from .conversation_journal import reading as journal
from .models import AgentEvent, AgentTurn, ChatScope, ContextSession
from .session_activity_context import (
    Attachment, ReadingContextMessage, ReadingImage, decode_prefix, project_context, snapshot_text,
)
from .session_call_outline import CallStep, reading_call_outlines
from .session_inspection import _nested_user_content_expr
from .session_steering_reading import input_source_timestamp, is_group_contribution, paired_receipt, steer_receipts

_TEXT_LIMIT = 2400
_EVENT_LIMIT = 16
_QUOTE_BYTES = 12 * 1024
_FORWARD_BYTES = 32 * 1024
_ATTACHMENT_BYTES = 24 * 1024
_INDEX_BYTES = 1024


class ReadingSpeaker(TypedDict):
    name: str
    role: Literal["user", "assistant"]


class ReadingMessage(TypedDict):
    event_ref: str | None
    sequence: int | None
    created_at: str | None
    direction: Literal["incoming", "outgoing"]
    speaker: ReadingSpeaker
    content: str
    content_available: bool
    content_truncated: bool
    images: list[ReadingImage]
    reply_to: ReadingContextMessage | None
    forwarded_messages: list[ReadingContextMessage]
    delivery: Literal["confirmed", "legacy_unverified"] | None
    input_kind: NotRequired[Literal["supplement", "contribution"]]


class ReadingTurn(TypedDict):
    turn_ref: str
    sequence: int
    user_name: str
    status: str
    trigger_kind: str
    purpose: str
    created_at: str | None
    finished_at: str | None
    recording_status: Literal["native_messages", "partial_native_messages", "legacy_turn_only"]


class ReadingTurnItem(TypedDict):
    kind: Literal["turn"]
    key: str
    relation: Literal["direct"]
    revision: int
    scope_ref: str
    session_ref: str
    native_session_ref: str
    created_at: str | None
    reading: list[ReadingMessage]
    reading_truncated: bool
    call_steps: list[CallStep]
    call_steps_truncated: bool
    turn: ReadingTurn


def _valid_json(value: Any) -> Any:
    return case((func.json_valid(value) == 1, value), else_="{}")


def _text(payload: Any, path: str) -> Any:
    return case((func.json_type(payload, path) == "text", func.json_extract(payload, path)))


def _json_prefix(value: Any, path: str, limit: int) -> Any:
    kind = func.json_type(value, path)
    # BLOB substr counts bytes, including NULs. A sentinel byte distinguishes
    # oversized captures from complete JSON without transferring event bodies.
    return case(
        (kind.in_(("object", "array")), func.substr(cast(func.json_extract(value, path), LargeBinary), 1, limit + 1)),
        (kind != "null", b"!"),
    )


def _audited() -> Any:
    return select(AgentEvent.id).where(
        AgentEvent.turn_id == AgentTurn.id, AgentEvent.event_type.in_(("turn_timing", "message_delivery")),
    ).correlate(AgentTurn).exists()


async def _event_keys(db: Any, turn_ids: list[int]) -> tuple[list[Any], set[int]]:
    # Rank narrow metadata only. Nothing outside these turns can enter the
    # window, and no payload is read to decide an event's visibility or rank.
    ranked = select(
        AgentEvent.id, AgentEvent.turn_id, AgentEvent.event_type, AgentEvent.event_ref,
        AgentEvent.sequence, AgentEvent.created_at,
        func.row_number().over(partition_by=AgentEvent.turn_id, order_by=AgentEvent.sequence).label("position"),
    ).join(AgentTurn, AgentTurn.id == AgentEvent.turn_id).where(
        AgentEvent.turn_id.in_(turn_ids),
        or_(
            AgentEvent.event_type == "user_input",
            is_group_contribution(),
            and_(AgentEvent.event_type == "message_delivery", AgentEvent.status == "confirmed",
                 AgentEvent.effect == "confirmed", AgentEvent.model_visible.is_(False)),
            and_(AgentEvent.event_type.in_(("assistant_output", "tool_result")),
                 AgentEvent.effect == "confirmed", ~_audited()),
        ),
    ).subquery()
    rows = (await db.execute(select(ranked).where(ranked.c.position <= _EVENT_LIMIT + 1)
                             .order_by(ranked.c.turn_id, ranked.c.position))).all()
    return [row for row in rows if row.position <= _EVENT_LIMIT], {
        row.turn_id for row in rows if row.position > _EVENT_LIMIT
    }


async def _event_fields(db: Any, ids: list[int]) -> AsyncIterator[Any]:
    if not ids:
        return
    safe = _valid_json(AgentEvent.payload_json)
    raw_input = _text(safe, "$.content")
    captured = _valid_json(raw_input)
    input_event = AgentEvent.event_type == "user_input"
    delivery = AgentEvent.event_type == "message_delivery"
    structured = _text(safe, "$.input_format") == "structured_user_turn"
    input_snapshot = input_event & structured
    delivery_snapshot = delivery & (func.json_type(safe, "$.message") == "object")
    delivery_shape = func.json_type(safe, "$.message")
    malformed_input = input_snapshot & or_(
        func.coalesce(func.json_valid(raw_input), 0) != 1, func.json_type(captured) != "object",
    )
    malformed_delivery = delivery & delivery_shape.notin_(("null", "object"))
    owner = case((input_snapshot, captured), (delivery_snapshot, func.json_extract(safe, "$.message")))
    text = case(
        (input_snapshot, func.coalesce(_text(safe, "$.raw_user_text"), _text(captured, "$.content"))),
        (input_event, case((_text(safe, "$.content").is_not(None), _nested_user_content_expr(safe, preview_chars=None)))),
        (AgentEvent.event_type == "group_contribution", raw_input),
        (delivery_snapshot, _text(safe, "$.message.content")),
        (AgentEvent.event_type.in_(("message_delivery", "assistant_output")), _text(safe, "$.content")),
    )
    label = case(
        (input_event, func.coalesce(
            case((func.json_extract(safe, "$.host_author.version") == 1, _text(safe, "$.host_author.display_name"))),
            _text(captured, "$.speaker"), _text(safe, "$.speaker"),
        )),
        (AgentEvent.event_type == "group_contribution", _text(safe, "$.speaker")),
        (delivery, _text(safe, "$.message.speaker")),
    )
    query = select(
        AgentEvent.id,
        func.substr(text, 1, _TEXT_LIMIT + 1).label("text"),
        func.substr(label, 1, 160).label("speaker"),
        case((func.json_type(safe, "$.steer_sequence") == "integer", func.json_extract(safe, "$.steer_sequence"))).label(
            "steer_sequence"
        ),
        func.substr(_text(safe, "$.speaker_id"), 1, 160).label("speaker_id"),
        func.substr(_text(safe, "$.source_time.event_at"), 1, 64).label("source_at"),
        func.substr(_text(safe, "$.source_time.observed_at"), 1, 64).label("observed_at"),
        func.substr(_text(safe, "$.received_at"), 1, 64).label("received_at"),
        or_(
            _text(safe, "$.capture_status").in_(("partial", "overflow")),
            func.json_extract(safe, "$.message.truncated") == 1,
            func.json_extract(safe, "$.text_truncated") == 1,
            input_snapshot & (func.json_extract(captured, "$.truncated") == 1),
            malformed_input, malformed_delivery,
        ).label("partial"),
        case((input_snapshot, "input"), (delivery_snapshot | malformed_delivery, "delivery"), else_="").label("kind"),
        _json_prefix(owner, "$.reply_to", _QUOTE_BYTES).label("reply"),
        _json_prefix(owner, "$.forwarded_messages", _FORWARD_BYTES).label("forwards"),
        case((delivery_snapshot, _json_prefix(owner, "$.image_indexes", _INDEX_BYTES))).label("indexes"),
        and_(
            delivery_snapshot, _text(safe, "$.capture_status").in_(("complete", "partial")),
            func.coalesce(func.json_type(safe, "$.no_save"), "null") != "true",
        ).label("origins_visible"),
        case((input_snapshot, _json_prefix(owner, "$.input_images", _ATTACHMENT_BYTES))).label("input_images"),
        _json_prefix(safe, "$.attachments", _ATTACHMENT_BYTES).label("attachments"),
        _json_prefix(safe, "$.evidence.attachments", _ATTACHMENT_BYTES).label("evidence_attachments"),
    ).where(AgentEvent.id.in_(ids)).order_by(AgentEvent.turn_id, AgentEvent.sequence)
    result = await db.stream(query)
    try:
        async for row in result.yield_per(32):
            yield row
    finally:
        await result.close()


def _attachments(event: Any, fields: Any) -> tuple[list[Attachment], bool]:
    images: list[Attachment] = []
    metadata: list[tuple[dict[str, Any], bool]] = []
    complete = True
    incoming = event.event_type == "user_input"
    for payload, maximum, direct in (
        (fields.attachments, MAX_INPUT_AUDIT_ATTACHMENTS, True),
        (fields.evidence_attachments, MAX_EVENT_ATTACHMENTS, False),
    ):
        raw, omitted = decode_prefix(payload, _ATTACHMENT_BYTES)
        if omitted or (raw is not None and not isinstance(raw, list)):
            complete = False
            continue
        if not raw:
            continue
        complete &= len(raw) <= maximum
        metadata.extend((item, direct) for item in raw[:maximum] if isinstance(item, dict))
    refs = Counter(ref for item, _ in metadata if isinstance(ref := item.get("attachment_ref"), str))
    indexes = Counter(index for item, _ in metadata if type(index := item.get("index")) is int)
    for item, direct in metadata:
        ref, mime = item.get("attachment_ref"), item.get("mime")
        if not isinstance(ref, str) or refs[ref] != 1 or not is_agent_attachment(ref, mime):
            continue
        if not ref.startswith("input_" if incoming else "output_"):
            continue
        source = item.get("source")
        if source is not None and not isinstance(source, str):
            continue
        if item.get("no_save") is True or item.get("audit_status") == "unrecorded" or item.get("status") == "unavailable":
            continue
        if incoming and source not in (None, "", "direct", "quoted", "forward"):
            continue
        if fields.kind == "input" and source in (None, ""):
            continue
        if fields.kind == "delivery" and source not in (None, "", "confirmed_inline", "confirmed_public_url"):
            continue
        index = item.get("index")
        label = snapshot_text(item.get("label"))
        image: ReadingImage = {
            "url": f"/api/llm-chat/sessions/events/{quote(event.event_ref, safe='')}/attachments/{quote(ref, safe='')}",
            "alt": label[:120] if label else "Image",
            "index": index if type(index) is int and 0 < index <= 2**53 - 1 else None,
        }
        if (
            direct and complete and bool(fields.origins_visible) and type(index) is int and indexes[index] == 1
            and source == "confirmed_inline" and item.get("capture_status") not in ("redacted", "overflow")
        ):
            if origin := read_image_origin(item.get("origin")):
                image["origin"] = origin
        images.append(Attachment(ref, source, image))
    return images, complete


def _message(
    event_ref: str | None, direction: Literal["incoming", "outgoing"], name: str, text: str,
    images: list[ReadingImage], *, partial: bool = False,
    reply_to: ReadingContextMessage | None = None,
    forwarded_messages: list[ReadingContextMessage] | None = None,
    sequence: int | None = None,
    at: datetime | None = None,
    delivery: Literal["confirmed", "legacy_unverified"] | None = None,
) -> ReadingMessage:
    return {
        "event_ref": event_ref, "sequence": sequence, "direction": direction, "created_at": utc(at),
        "speaker": {"name": name, "role": "user" if direction == "incoming" else "assistant"},
        "content": text[:_TEXT_LIMIT], "content_available": bool(text or images or reply_to or forwarded_messages),
        "content_truncated": partial or len(text) > _TEXT_LIMIT, "images": images, "delivery": delivery,
        "reply_to": reply_to, "forwarded_messages": forwarded_messages or [],
    }


async def reading_turns(
    db: Any, source: ContextSession, scope: ChatScope, *, ids: list[int], refs: list[str],
) -> list[ReadingTurnItem]:
    if not ids and not refs:
        return []
    revision = select(ActivityChange.id).where(
        ActivityChange.scope_id == source.scope_id, ActivityChange.kind == "turn", ActivityChange.ref == AgentTurn.turn_ref,
    ).order_by(ActivityChange.id.desc()).limit(1).correlate(AgentTurn).scalar_subquery()
    rows = (await db.execute(select(
        AgentTurn, func.coalesce(revision, 0), _audited(),
        select(AgentEvent.id).where(
            AgentEvent.turn_id == AgentTurn.id,
            AgentEvent.event_type == "assistant_output", AgentEvent.effect == "confirmed",
        ).correlate(AgentTurn).exists(),
    ).options(load_only(
        AgentTurn.id, AgentTurn.turn_ref, AgentTurn.sequence, AgentTurn.user_name, AgentTurn.status,
        AgentTurn.trigger_kind, AgentTurn.created_at, AgentTurn.finished_at,
    )).where(AgentTurn.session_id == source.id, AgentTurn.id.in_(ids) if ids else AgentTurn.turn_ref.in_(refs)))).all()
    if not rows:
        return []
    turn_map = {turn.id: turn for turn, *_ in rows}
    outlines, outlines_truncated = await reading_call_outlines(
        db, {turn_id: turn.status for turn_id, turn in turn_map.items()},
    )
    links = await journal.linked_directions(db, source, list(turn_map))
    events, truncated = await _event_keys(db, list(turn_map))
    covered, archived_receipts = await journal.event_coverage(
        db, source, [event.id for event in events if event.turn_id in links]
    )
    if archived_receipts:
        candidates = list(archived_receipts.keys() - covered)
        if candidates:
            counts = (await db.execute(select(
                AgentEvent.id, func.json_array_length(_valid_json(AgentEvent.payload_json), "$.native_message_ids"),
            ).where(AgentEvent.id.in_(candidates)))).all()
            covered.update(event_id for event_id, count in counts if count == archived_receipts[event_id])
    visible = {event.id: event for event in events if event.id not in covered}
    receipts = await steer_receipts(db, sorted({
        event.turn_id for event in visible.values() if event.event_type in {"user_input", "group_contribution"}
    }))
    visible_inputs: dict[int, set[int]] = defaultdict(set)
    for event in visible.values():
        if event.event_type == "user_input":
            visible_inputs[event.turn_id].add(event.sequence)
    messages: dict[int, list[ReadingMessage]] = defaultdict(list)
    async for fields in _event_fields(db, list(visible)):
        event = visible[fields.id]
        text = fields.text or ""
        contribution = event.event_type == "group_contribution"
        receipt = paired_receipt(receipts, event.turn_id, fields.steer_sequence, event.sequence, group=contribution)
        if receipt is not None and (receipt.in_timeline or receipt.restricted):
            continue
        if contribution:
            if receipt is None or not (text.strip() and (fields.speaker or "").strip() and (fields.speaker_id or "").strip()):
                continue
            message = _message(
                event.event_ref, "incoming", fields.speaker, text, [], sequence=receipt.sequence,
                partial=bool(fields.partial),
            )
            message["created_at"] = input_source_timestamp(fields.source_at, fields.observed_at, receipt.at)
            message["input_kind"] = "contribution"
            messages[event.turn_id].append(message)
            continue
        attachments, complete_attachments = _attachments(event, fields)
        reply, reply_omitted = decode_prefix(fields.reply, _QUOTE_BYTES)
        forwards, forwards_omitted = decode_prefix(fields.forwards, _FORWARD_BYTES)
        indexes, indexes_omitted = decode_prefix(fields.indexes, _INDEX_BYTES)
        input_images, input_images_omitted = decode_prefix(fields.input_images, _ATTACHMENT_BYTES)
        direct, reply_to, forwarded, partial = project_context(
            kind=fields.kind, reply=reply, forwards=forwards, indexes=indexes,
            incomplete=reply_omitted or forwards_omitted or indexes_omitted,
            input_images=input_images, declared_direct=fields.input_images is not None,
            visible_inputs={sequence for sequence in visible_inputs[event.turn_id] if sequence < event.sequence},
            attachments=attachments, complete_attachments=complete_attachments and not input_images_omitted,
        )
        incoming = event.event_type == "user_input"
        confirmed = event.event_type == "message_delivery"
        if not (text or direct or reply_to or forwarded or confirmed):
            if partial or fields.partial:
                truncated.add(event.turn_id)
            continue
        message = _message(
            event.event_ref, "incoming" if incoming else "outgoing",
            fields.speaker or (turn_map[event.turn_id].user_name if incoming else ""),
            text, direct, partial=partial or bool(fields.partial), reply_to=reply_to, forwarded_messages=forwarded,
            sequence=receipt.sequence if incoming and receipt is not None else event.sequence,
            at=event.created_at,
            delivery=None if incoming else "confirmed" if confirmed else "legacy_unverified",
        )
        if incoming:
            message["created_at"] = input_source_timestamp(
                fields.source_at, fields.observed_at, receipt.at if receipt else fields.received_at or event.created_at,
            ) or message["created_at"]
            if type(fields.steer_sequence) is int and fields.steer_sequence >= 2:
                message["input_kind"] = "supplement"
        messages[event.turn_id].append(message)
    fallback_ids = [
        turn.id for turn, _, audited, has_output in rows
        if turn.finished_at is not None and turn.status == "completed" and turn.id not in links and not audited and not has_output
    ]
    if fallback_ids:
        texts = (await db.execute(select(
            AgentTurn.id, func.substr(AgentTurn.final_text, 1, _TEXT_LIMIT + 1),
        ).where(AgentTurn.id.in_(fallback_ids)))).all()
        for turn_id, text in texts:
            if text and not any(item["direction"] == "outgoing" and item["content"] for item in messages[turn_id]):
                messages[turn_id].append(_message(
                    None, "outgoing", "", text, [], at=turn_map[turn_id].finished_at, delivery="legacy_unverified",
                ))
    archived_directions: dict[int, set[str]] = defaultdict(set)
    for event in events:
        if event.id in covered:
            direction = "incoming" if event.event_type == "user_input" else "outgoing"
            archived_directions[event.turn_id].add(direction)
    return [
        {
            "kind": "turn", "key": f"turn:{turn.turn_ref}", "relation": "direct", "revision": rev,
            "scope_ref": scope.scope_ref, "session_ref": source.session_ref, "native_session_ref": source.session_ref,
            "created_at": utc(turn.created_at), "reading": messages[turn.id], "reading_truncated": turn.id in truncated,
            "call_steps": outlines.get(turn.id, []), "call_steps_truncated": turn.id in outlines_truncated,
            "turn": {
                "turn_ref": turn.turn_ref, "sequence": turn.sequence, "user_name": turn.user_name,
                "status": turn.status, "trigger_kind": turn.trigger_kind, "purpose": source.purpose,
                "created_at": utc(turn.created_at), "finished_at": utc(turn.finished_at),
                "recording_status": (
                    "native_messages"
                    if archived_directions[turn.id] == {"incoming", "outgoing"}
                    and not messages[turn.id] and turn.id not in truncated
                    else "partial_native_messages" if turn.id in links else "legacy_turn_only"
                ),
            },
        }
        for turn, rev, _, _ in rows
    ]
