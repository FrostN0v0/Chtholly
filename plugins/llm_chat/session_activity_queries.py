"""One scope-owned chronological union; never enumerate context sessions."""

from __future__ import annotations

from typing import Any
from datetime import datetime

from sqlalchemy import String, or_, and_, case, cast, func, select, literal, union_all
from sqlalchemy.orm import aliased

from .models import AgentTurn, AgentEvent, ContextSession
from .conversation_journal.models import JournalMessage, JournalTurnSource, JournalMessageVersion, JournalReceiptBinding


def safe_payload() -> Any:
    return case((func.json_valid(AgentEvent.payload_json) == 1, AgentEvent.payload_json), else_="{}")


def invocation_groups(scope_id: int, turn_ids: list[int]) -> Any:
    payload = safe_payload()
    tool = AgentEvent.event_type.in_(("assistant_tool_call", "tool_result"))
    kind = case((tool, "tool"), else_="model")
    request = func.json_extract(payload, "$.request_id")
    identity = case(
        (tool, func.coalesce(func.nullif(AgentEvent.execution_ref, ""), AgentEvent.event_ref)),
        else_=case(
            (
                func.json_type(payload, "$.request_id") == "text",
                func.coalesce(func.nullif(request, ""), AgentEvent.event_ref),
            ),
            else_=AgentEvent.event_ref,
        ),
    )
    statement = (
        select(
            AgentEvent.turn_id.label("turn_id"),
            kind.label("invocation_type"),
            identity.label("identity"),
            func.min(AgentEvent.id).label("anchor_id"),
            func.max(case((AgentEvent.event_type.in_(("assistant_tool_call", "model_request")), AgentEvent.id))).label(
                "call_id"
            ),
            func.max(case((AgentEvent.event_type.in_(("tool_result", "model_response")), AgentEvent.id))).label(
                "result_id"
            ),
        )
        .join(AgentTurn, AgentTurn.id == AgentEvent.turn_id)
        .join(ContextSession, ContextSession.id == AgentTurn.session_id)
        .where(
            ContextSession.scope_id == scope_id,
            AgentEvent.turn_id.in_(turn_ids),
            AgentEvent.event_type.in_(("assistant_tool_call", "tool_result", "model_request", "model_response")),
        )
        .group_by(AgentEvent.turn_id, kind, identity)
    )
    return statement.subquery()


def real_user_input() -> Any:
    payload = safe_payload()
    attributed = and_(
        func.json_extract(payload, "$.input_format") == "structured_user_turn",
        func.json_type(payload, "$.host_author.version") == "integer",
        func.json_extract(payload, "$.host_author.version") == 1,
        *(
            and_(
                func.json_type(payload, "$.host_author." + field) == "text",
                func.length(func.json_extract(payload, "$.host_author." + field)) > 0,
            )
            for field in ("user_id", "speaker_id", "source_message_id")
        ),
    )
    return and_(AgentEvent.event_type == "user_input", or_(AgentTurn.trigger_kind == "message", attributed))


def legacy_condition(scope_id: int) -> Any:
    """Suppress only exact, current native bindings for the individual event."""
    payload = safe_payload()
    audit = aliased(AgentEvent)
    audited = (
        select(audit.id)
        .where(audit.turn_id == AgentEvent.turn_id, audit.event_type.in_(("turn_timing", "message_delivery")))
        .correlate(AgentEvent)
        .exists()
    )
    incoming = real_user_input()
    confirmed = and_(
        AgentEvent.event_type == "message_delivery",
        AgentEvent.status == "confirmed",
        AgentEvent.effect == "confirmed",
        AgentEvent.model_visible.is_(False),
    )
    legacy_output = and_(
        ~audited,
        AgentEvent.effect == "confirmed",
        or_(
            AgentEvent.event_type == "assistant_output",
            and_(
                AgentEvent.event_type == "tool_result",
                or_(
                    func.coalesce(func.json_array_length(payload, "$.attachments"), 0) > 0,
                    func.coalesce(func.json_array_length(payload, "$.evidence.attachments"), 0) > 0,
                ),
            ),
        ),
    )
    valid_link = and_(
        JournalTurnSource.event_id == AgentEvent.id,
        JournalTurnSource.turn_id == AgentEvent.turn_id,
        JournalTurnSource.session_id == AgentTurn.session_id,
        JournalMessage.scope_id == scope_id,
        JournalMessage.direction == case((incoming, "incoming"), else_="outgoing"),
        JournalMessageVersion.id == JournalTurnSource.version_id,
        JournalMessageVersion.message_id == JournalMessage.id,
        JournalMessageVersion.version == JournalMessage.version,
        JournalMessageVersion.content_available.is_(True),
        JournalMessageVersion.deleted.is_(False),
        JournalTurnSource.relation == case((incoming, "input"), else_="delivery"),
    )
    count = (
        select(func.count(func.distinct(JournalMessage.id)))
        .select_from(JournalTurnSource)
        .join(JournalMessage, JournalMessage.id == JournalTurnSource.message_id)
        .join(JournalMessageVersion, JournalMessageVersion.id == JournalTurnSource.version_id)
        .where(valid_link)
        .correlate(AgentEvent, AgentTurn)
        .scalar_subquery()
    )
    all_count = (
        select(func.count(JournalTurnSource.id))
        .where(JournalTurnSource.event_id == AgentEvent.id)
        .correlate(AgentEvent)
        .scalar_subquery()
    )
    binding = (
        select(JournalReceiptBinding.id)
        .where(
            JournalReceiptBinding.scope_id == scope_id,
            JournalReceiptBinding.event_id == AgentEvent.id,
            JournalReceiptBinding.turn_id == AgentEvent.turn_id,
            JournalReceiptBinding.native_message_id == JournalMessage.native_message_id,
        )
        .correlate(AgentEvent, JournalMessage)
        .exists()
    )
    bound_count = (
        select(func.count(func.distinct(JournalMessage.id)))
        .select_from(JournalTurnSource)
        .join(JournalMessage, JournalMessage.id == JournalTurnSource.message_id)
        .join(JournalMessageVersion, JournalMessageVersion.id == JournalTurnSource.version_id)
        .where(valid_link, binding)
        .correlate(AgentEvent, AgentTurn)
        .scalar_subquery()
    )
    receipt_count = (
        select(func.count(func.distinct(JournalReceiptBinding.native_message_id)))
        .where(
            JournalReceiptBinding.scope_id == scope_id,
            JournalReceiptBinding.event_id == AgentEvent.id,
            JournalReceiptBinding.turn_id == AgentEvent.turn_id,
        )
        .correlate(AgentEvent)
        .scalar_subquery()
    )
    expected = func.coalesce(func.json_array_length(payload, "$.native_message_ids"), 0)
    exact = or_(
        and_(incoming, count == 1, all_count == 1),
        and_(
            confirmed,
            expected > 0,
            count == expected,
            all_count == expected,
            bound_count == expected,
            receipt_count == expected,
        ),
    )
    return and_(or_(incoming, confirmed, legacy_output), ~exact)


def candidates(
    scope_id: int,
    maxima: tuple[int, int] | None = None,
    *,
    limit: int,
    position: tuple[datetime, str] | None = None,
    changed_turns: set[str] | None = None,
    changed_messages: set[str] | None = None,
) -> Any:
    event_max, message_max = maxima if maxima is not None else (None, None)

    def window(statement: Any, stamp: Any, reference: Any, key: Any) -> Any:
        if position is not None:
            before, before_key = position
            statement = statement.where(stamp <= before, or_(stamp < before, and_(stamp == before, key < before_key)))
        return select(statement.order_by(stamp.desc(), reference.desc()).limit(limit).subquery())

    # Each fixed event type can walk the covering chronological index. Filtering
    # JSON or sorting the whole scope here would revisit old multi-megabyte bodies.
    parts = []
    for kind, event_types in (
        ("invocation", ("assistant_tool_call", "tool_result", "model_request", "model_response")),
        ("legacy", ("user_input", "message_delivery", "assistant_output", "tool_result")),
    ):
        key = literal("invocation:" if kind == "invocation" else "message:legacy_") + AgentEvent.event_ref
        reference = cast(AgentEvent.id, String) if kind == "invocation" else AgentEvent.event_ref
        for event_type in event_types:
            statement = (
                select(
                    literal(kind).label("kind"),
                    reference.label("ref"),
                    AgentEvent.created_at.label("at"),
                    key.label("key"),
                    AgentTurn.turn_ref.label("turn_ref"),
                )
                .select_from(AgentEvent)
                .join(AgentTurn, AgentTurn.id == AgentEvent.turn_id)
                .join(ContextSession, ContextSession.id == AgentTurn.session_id)
                .where(ContextSession.scope_id == scope_id, AgentEvent.event_type == event_type)
            )
            if kind == "legacy" and event_type != "user_input":
                statement = statement.where(AgentEvent.effect == "confirmed")
                if event_type == "message_delivery":
                    statement = statement.where(AgentEvent.status == "confirmed", AgentEvent.model_visible.is_(False))
            if event_max is not None:
                statement = statement.where(AgentEvent.id <= event_max)
            if changed_turns is not None:
                statement = statement.where(AgentTurn.turn_ref.in_(changed_turns))
            parts.append(window(statement, AgentEvent.created_at, AgentEvent.event_ref, key))

    message_key = literal("message:") + JournalMessage.message_ref
    messages = select(
        literal("message").label("kind"),
        JournalMessage.message_ref.label("ref"),
        JournalMessage.created_at.label("at"),
        message_key.label("key"),
        literal(None, String).label("turn_ref"),
    ).where(JournalMessage.scope_id == scope_id)
    if message_max is not None:
        messages = messages.where(JournalMessage.id <= message_max)
    if changed_messages is not None:
        messages = messages.where(JournalMessage.message_ref.in_(changed_messages))
    parts.append(window(messages, JournalMessage.created_at, JournalMessage.message_ref, message_key))
    return union_all(*parts).subquery()
