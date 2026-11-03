"""Bounded atomic summaries and explicitly requested legacy message bodies."""

from __future__ import annotations

from typing import Any

from sqlalchemy import or_, case, func, select
from sqlalchemy.orm import aliased

from .models import AgentTurn, AgentEvent, ContextSession
from .agent_events import load_event_payload
from .activity_changes import ActivityChange
from .agent_event_view import serialize_event_view
from .session_inspection import _message_owner, project_outputs, _nested_user_content_expr
from .session_activity_queries import safe_payload, real_user_input, legacy_condition, invocation_groups
from .companion_admin_projection import CompanionAdminError, utc


def turn_revision(scope_id: int) -> Any:
    return (
        select(func.coalesce(func.max(ActivityChange.id), 0))
        .where(
            ActivityChange.scope_id == scope_id, ActivityChange.kind == "turn", ActivityChange.ref == AgentTurn.turn_ref
        )
        .correlate(AgentTurn)
        .scalar_subquery()
    )


def _value(payload: Any, *paths: str) -> Any:
    return func.coalesce(*(func.json_extract(payload, path) for path in paths), "")


def _tool_value(payload: Any, audit: str, field: str) -> tuple[Any, Any]:
    private_path, public_path = f"$.{audit}.data", f"$.{field}"
    has_private = func.json_type(payload, private_path).is_not(None)
    path = case((has_private, private_path), else_=public_path)
    value_type = func.json_type(payload, path)
    value = case(
        (value_type == "null", "null"),
        (value_type.in_(("true", "false")), value_type),
        else_=func.json_extract(payload, path),
    )
    field_path = case(
        (has_private, f"{audit}.data"),
        (func.json_type(payload, public_path).is_not(None), field),
        else_="",
    )
    return value, field_path


async def project_invocations(db: Any, scope: Any, anchors: list[int]) -> list[dict[str, object]]:
    if not anchors:
        return []
    turn_ids = list((await db.scalars(select(AgentEvent.turn_id).where(AgentEvent.id.in_(anchors)).distinct())).all())
    groups = invocation_groups(scope.scope_id, turn_ids)
    anchor, call, result = aliased(AgentEvent), aliased(AgentEvent), aliased(AgentEvent)
    call_json = case((func.json_valid(call.payload_json) == 1, call.payload_json), else_="{}")
    result_json = case((func.json_valid(result.payload_json) == 1, result.payload_json), else_="{}")
    model = groups.c.invocation_type == "model"
    arguments, arguments_path = _tool_value(call_json, "audit_arguments", "arguments")
    tool_output, tool_result_path = _tool_value(result_json, "audit_result", "result")
    output = case((model, _value(result_json, "$.content", "$.error", "$.tool_calls")), else_=tool_output)
    rows = (
        await db.execute(
            select(
                anchor.event_ref,
                anchor.created_at,
                groups.c.invocation_type,
                AgentTurn.turn_ref,
                AgentTurn.status,
                ContextSession.session_ref,
                ContextSession.purpose,
                call.event_ref,
                result.event_ref,
                func.coalesce(result.status, ""),
                func.coalesce(result.effect, call.effect, ""),
                func.coalesce(call.attempt, result.attempt, 0),
                result.duration_ms,
                case(
                    (
                        model,
                        func.substr(
                            func.coalesce(
                                func.nullif(_value(call_json, "$.model"), ""), _value(result_json, "$.model")
                            ),
                            1,
                            200,
                        ),
                    ),
                    else_=func.substr(func.coalesce(func.nullif(call.tool_name, ""), result.tool_name, ""), 1, 200),
                ),
                case((model, ""), else_=func.substr(arguments, 1, 800)),
                case((model, func.length(func.json_extract(call_json, "$.messages"))), else_=func.length(arguments)),
                func.substr(output, 1, 800),
                func.length(output),
                case(
                    (
                        model,
                        case((func.json_type(call_json, "$.messages").is_not(None), "messages"), else_=""),
                    ),
                    else_=arguments_path,
                ),
                tool_result_path,
                turn_revision(scope.scope_id),
                func.substr(
                    func.coalesce(func.nullif(call.execution_ref, ""), func.nullif(result.execution_ref, "")), 1, 400
                ),
                case(
                    (
                        model,
                        func.substr(
                            func.coalesce(
                                case(
                                    (
                                        func.json_type(call_json, "$.request_id") == "text",
                                        func.json_extract(call_json, "$.request_id"),
                                    )
                                ),
                                case(
                                    (
                                        func.json_type(result_json, "$.request_id") == "text",
                                        func.json_extract(result_json, "$.request_id"),
                                    )
                                ),
                            ),
                            1,
                            400,
                        ),
                    )
                ),
            )
            .select_from(groups)
            .join(anchor, anchor.id == groups.c.anchor_id)
            .join(AgentTurn, AgentTurn.id == groups.c.turn_id)
            .join(ContextSession, ContextSession.id == AgentTurn.session_id)
            .outerjoin(call, call.id == groups.c.call_id)
            .outerjoin(result, result.id == groups.c.result_id)
            .where(groups.c.anchor_id.in_(anchors), ContextSession.scope_id == scope.scope_id)
        )
    ).all()
    items = []
    for (
        event_ref,
        created_at,
        kind,
        turn_ref,
        turn_status,
        session_ref,
        purpose,
        call_ref,
        result_ref,
        status,
        effect,
        attempt,
        duration,
        name,
        input_preview,
        input_chars,
        output_preview,
        output_chars,
        input_path,
        result_path,
        revision,
        execution_ref,
        request_id,
    ) in rows:
        items.append(
            {
                "kind": "invocation",
                "key": "invocation:" + event_ref,
                "created_at": utc(created_at),
                "scope_ref": scope.scope_ref,
                "session_ref": session_ref,
                "revision": revision,
                "invocation": {
                    "type": kind,
                    "turn_ref": turn_ref,
                    "native_session_ref": session_ref,
                    "purpose": purpose,
                    "execution_ref": execution_ref if kind == "tool" else None,
                    "request_id": request_id if kind == "model" else None,
                    "name": name or "",
                    "status": status if result_ref else "running" if turn_status == "running" else "not_recorded",
                    "effect": effect,
                    "attempt": attempt,
                    "duration_ms": duration,
                    "call_event_ref": call_ref,
                    "result_event_ref": result_ref,
                    "input_preview": input_preview or "",
                    "output_preview": output_preview or "",
                    "input_chars": input_chars,
                    "output_chars": output_chars,
                    "input_path": input_path,
                    "result_path": "" if kind == "model" else result_path,
                },
            }
        )
    return items


async def project_legacy(db: Any, scope: Any, refs: list[str]) -> list[dict[str, object]]:
    if not refs:
        return []
    payload = safe_payload()
    content = case(
        (AgentEvent.event_type == "user_input", _nested_user_content_expr(payload, preview_chars=None)),
        else_=_value(payload, "$.message.content", "$.content"),
    )
    # Keep eligibility out of WHERE: SQLite can otherwise choose global event-type
    # OR scans instead of the exact references, parsing unrelated historical JSON.
    rows = (
        await db.execute(
            select(
                AgentEvent.event_ref,
                AgentEvent.created_at,
                AgentEvent.event_type,
                AgentTurn.turn_ref,
                func.substr(
                    func.coalesce(
                        func.nullif(_value(payload, "$.speaker", "$.host_author.display_name"), ""), AgentTurn.user_name
                    ),
                    1,
                    160,
                ),
                ContextSession.session_ref,
                func.substr(content, 1, 800),
                func.length(content),
                turn_revision(scope.scope_id),
                legacy_condition(scope.scope_id).label("eligible"),
            )
            .join(AgentTurn, AgentTurn.id == AgentEvent.turn_id)
            .join(ContextSession, ContextSession.id == AgentTurn.session_id)
            .where(
                ContextSession.scope_id == scope.scope_id,
                AgentEvent.event_ref.in_(refs),
            )
        )
    ).all()
    return [
        _legacy_row(
            scope, event_ref, created_at, event_type, turn_ref, name, session_ref, content or "", chars or 0, revision
        )
        for event_ref, created_at, event_type, turn_ref, name, session_ref, content, chars, revision, eligible in rows
        if eligible
    ]


def _legacy_row(
    scope: Any,
    event_ref: str,
    created_at: Any,
    event_type: str,
    turn_ref: str,
    name: str,
    session_ref: str,
    content: str,
    chars: int,
    revision: int,
) -> dict[str, object]:
    incoming = event_type == "user_input"
    return {
        "kind": "message",
        "key": "message:legacy_" + event_ref,
        "created_at": utc(created_at),
        "scope_ref": scope.scope_ref,
        "session_ref": session_ref,
        "revision": revision,
        "message": {
            "message_ref": "legacy_" + event_ref,
            "event_ref": event_ref,
            "direction": "incoming" if incoming else "outgoing",
            "speaker": {"name": name if incoming else "", "role": "user" if incoming else "assistant"},
            "content": content,
            "content_chars": chars,
            "content_truncated": chars > len(content),
            "detail_available": True,
            "content_available": True,
            "deleted": False,
            "edited": False,
            "images": [],
            "reply_to_message_ref": None,
            "reply_to": None,
            "forwarded_messages": [],
            "decisions": [],
            "turn_refs": [turn_ref],
            "source_revision": None,
            "recording_status": "legacy_incomplete",
        },
    }


async def legacy_detail(scope: Any, message_ref: str, *, session_factory: Any) -> dict[str, object]:
    event_ref = message_ref.removeprefix("legacy_")
    async with session_factory() as db:
        native = (
            await db.execute(
                select(AgentEvent, AgentTurn.user_name, AgentTurn.turn_ref, ContextSession.session_ref)
                .join(AgentTurn, AgentTurn.id == AgentEvent.turn_id)
                .join(ContextSession, ContextSession.id == AgentTurn.session_id)
                .where(
                    ContextSession.scope_id == scope.scope_id,
                    AgentEvent.event_ref == event_ref,
                    AgentEvent.event_type.in_(("user_input", "message_delivery", "assistant_output", "tool_result")),
                    or_(AgentEvent.event_type != "user_input", real_user_input()),
                )
            )
        ).one_or_none()
        if native is None:
            raise CompanionAdminError("Unknown message", code="message_not_found", status=404)
        event, name, turn_ref, session_ref = native
        revision = int(
            await db.scalar(
                select(func.coalesce(func.max(ActivityChange.id), 0)).where(
                    ActivityChange.scope_id == scope.scope_id,
                    ActivityChange.kind == "turn",
                    ActivityChange.ref == turn_ref,
                )
            )
            or 0
        )
        if event.event_type == "user_input":
            projection = serialize_event_view(event, load_event_payload(event)).get("message", {})
            message = _message_owner(projection, event.event_ref, {"nodes": 0, "chars": 50_000})
        else:
            inputs = list(
                (
                    await db.scalars(
                        select(AgentEvent)
                        .where(
                            AgentEvent.turn_id == event.turn_id,
                            AgentEvent.event_type == "user_input",
                            AgentEvent.sequence < event.sequence,
                        )
                        .order_by(AgentEvent.sequence)
                    )
                ).all()
            )
            outputs = project_outputs([*inputs, event])
            if not outputs:
                raise CompanionAdminError("Unknown message", code="message_not_found", status=404)
            message = outputs[0]["message"]
        content = message.get("content", "")
        row = _legacy_row(
            scope,
            event_ref,
            event.created_at,
            event.event_type,
            turn_ref,
            name,
            session_ref,
            content,
            len(content),
            revision,
        )
        body = row["message"]
        body.update({key: message.get(key) for key in ("event_ref", "images", "reply_to", "forwarded_messages")})
        body["content_truncated"] = bool(message.get("truncated"))
        if isinstance(message.get("speaker"), str) and message["speaker"]:
            body["speaker"]["name"] = message["speaker"]
        return row
