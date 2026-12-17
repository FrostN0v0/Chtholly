"""Read conversation content without loading diagnostic requests or tool bodies."""

from __future__ import annotations

import json
from collections.abc import Callable, Iterable, Mapping
from typing import Any

from sqlalchemy import case, func, select, literal
from sqlalchemy.sql.elements import ColumnElement

from .models import AgentEvent
from .agent_events import load_event_payload
from .agent_event_view import _message_projection, _unwrap_user_turn, contribution_message
from .session_inspection import _preview, project_tool_calls, project_model_calls
from .session_steering_reading import (
    input_source_timestamp, is_group_contribution, paired_receipt, project_applied_contribution, steer_receipts,
)

_READING_TYPES = (
    "user_input", "assistant_output", "model_request", "model_response", "model_attempt",
    "assistant_tool_call", "tool_result", "turn_timing", "message_delivery",
    "persona_state",
)
_TOOL_TYPES = ("assistant_tool_call", "tool_result")


def _field_path(payload: Any, name: str) -> Any:
    return case(
        (func.json_type(payload, f"$.audit_{name}.data").is_not(None), literal(f"audit_{name}.data")),
        (func.json_type(payload, f"$.{name}").is_not(None), literal(name)),
        else_=literal(""),
    )


def contribution_payload(payload: ColumnElement[str]) -> ColumnElement[str]:
    return func.json_object(
        "steer_sequence", func.json_extract(payload, "$.steer_sequence"),
        "speaker", func.substr(func.json_extract(payload, "$.speaker"), 1, 160),
        "speaker_id", func.substr(func.json_extract(payload, "$.speaker_id"), 1, 160),
        "content", func.substr(func.json_extract(payload, "$.content"), 1, 2401),
        "source_time", func.json_object(
            "event_at", func.substr(func.json_extract(payload, "$.source_time.event_at"), 1, 64),
            "observed_at", func.substr(func.json_extract(payload, "$.source_time.observed_at"), 1, 64),
        ),
    )


async def reading_turn_events(
    turn_id: int, *, session_factory: Callable[..., Any]
) -> tuple[list[AgentEvent], dict[str, tuple[str, str]]]:
    """Project large opaque fields in SQL; full event payloads stay independently readable."""
    payload = case(
        (func.json_valid(AgentEvent.payload_json) == 1, AgentEvent.payload_json), else_=literal("{}")
    )
    request = func.json_object(
        "request_id", func.json_extract(payload, "$.request_id"),
        "model", func.json_extract(payload, "$.model"),
        "capture_status", func.json_extract(payload, "$.capture_status"),
    )
    error = func.substr(func.coalesce(
        func.json_extract(payload, "$.audit_result.data.error"),
        func.json_extract(payload, "$.result.error"),
        func.json_extract(payload, "$.error"),
    ), 1, 1200)
    tool = func.json_object(
        "error", error,
        "arguments_capture_status", func.json_extract(payload, "$.audit_arguments.capture_status"),
        "result_capture_status", func.json_extract(payload, "$.audit_result.capture_status"),
    )
    audit = AgentEvent.__table__.alias("reading_delivery_audit")
    audited = select(audit.c.id).where(
        audit.c.turn_id == turn_id,
        audit.c.event_type.in_(("turn_timing", "message_delivery")),
    ).exists()
    # Legacy confirmed media can have its only delivery evidence inside the tool result.
    legacy_delivery = (
        (AgentEvent.event_type == "tool_result") & (AgentEvent.effect == "confirmed") & ~audited
    )
    selected_payload = case(
        (AgentEvent.event_type == "model_request", request),
        (legacy_delivery, payload),
        (AgentEvent.event_type.in_(_TOOL_TYPES), tool),
        (AgentEvent.event_type == "group_contribution", contribution_payload(payload)),
        (AgentEvent.event_type == "persona_state", func.json_object("relationship_style", func.json_object(
            "familiarity", func.substr(func.json_extract(payload, "$.relationship_style.familiarity"), 1, 64),
            "affection", func.substr(func.json_extract(payload, "$.relationship_style.affection"), 1, 64),
            "trust", func.substr(func.json_extract(payload, "$.relationship_style.trust"), 1, 64),
        ))),
        else_=payload,
    )
    columns = [column for column in AgentEvent.__table__.columns if column.key != "payload_json"]
    async with session_factory() as db:
        rows = (await db.execute(select(
            *columns,
            selected_payload.label("payload_json"),
            _field_path(payload, "arguments").label("reading_arguments_path"),
            _field_path(payload, "result").label("reading_result_path"),
        ).where(
            AgentEvent.turn_id == turn_id,
            AgentEvent.event_type.in_(_READING_TYPES) | is_group_contribution(),
        ).order_by(AgentEvent.sequence))).mappings().all()
        receipts = await steer_receipts(db, [turn_id]) if any(
            row["event_type"] == "group_contribution" or (row["event_type"] == "user_input" and row["status"] == "applied")
            for row in rows
        ) else {}
    events: list[AgentEvent] = []
    paths: dict[str, tuple[str, str]] = {}
    for row in rows:
        values = dict(row)
        arguments = values.pop("reading_arguments_path")
        result = values.pop("reading_result_path")
        kind = values["event_type"]
        if kind == "group_contribution" or (kind == "user_input" and receipts):
            payload = json.loads(values["payload_json"])
            if not isinstance(payload, dict):
                continue
            group = kind == "group_contribution"
            receipt = paired_receipt(receipts, turn_id, payload.get("steer_sequence"), values["sequence"], group=group)
            if receipt is not None and receipt.restricted:
                continue
            if group:
                if receipt is None or not contribution_message(payload):
                    continue
                payload = project_applied_contribution(payload, receipt, values["created_at"])
            elif receipt is not None:
                source = payload.get("source_time")
                source = source if isinstance(source, dict) else {}
                payload["received_at"] = input_source_timestamp(source.get("event_at"), source.get("observed_at"), receipt.at)
                payload["reading_received_sequence"] = receipt.sequence
                payload["reading_in_timeline"] = receipt.in_timeline
            else:
                payload = None
            if payload is not None:
                values["payload_json"] = json.dumps(payload, ensure_ascii=False)
        paths[values["event_ref"]] = (arguments, result)
        events.append(AgentEvent(**values))
    return events, paths


def reading_tool_calls(
    events: list[AgentEvent], paths: dict[str, tuple[str, str]], *, turn_status: str
) -> list[dict[str, object]]:
    """Keep execution identity and failure truth while deferring full arguments/results."""
    calls = project_tool_calls(events, turn_status=turn_status)
    by_ref = {event.event_ref: event for event in events}
    for call in calls:
        call_ref, result_ref = call["call_event_ref"], call["result_event_ref"]
        call["arguments_path"] = paths.get(call_ref, ("", ""))[0]
        call["result_path"] = paths.get(result_ref, ("", ""))[1]
        call["arguments_deferred"] = call_ref is not None
        call["result_deferred"] = result_ref is not None
        call["arguments_preview"] = ""
        call["arguments_display"] = None
        call["result_display"] = None
        call["result_preview"] = ""
        event = by_ref.get(result_ref) or by_ref.get(call_ref)
        if event is not None:
            payload = load_event_payload(event)
            error = payload.get("error")
            if error is not None:
                call["result_preview"] = error if isinstance(error, str) else json.dumps(error, ensure_ascii=False)
            call["result_capture_status"] = payload.get("result_capture_status")
        event = by_ref.get(call_ref)
        if event is not None:
            call["arguments_capture_status"] = load_event_payload(event).get("arguments_capture_status")
    return calls


def reading_input_display(payloads: Iterable[Mapping[str, object]]) -> tuple[dict[str, object], str]:
    """Render only recorded user inputs, never the provider prompt or tool context."""
    items: list[dict[str, object]] = []
    previews: list[str] = []
    truncated = False
    for payload in payloads:
        if payload.get("contribution") is True:
            message = contribution_message(payload)
            if message is not None:
                items.append({"role": "user", "name": message["speaker"], "content": message["content"], "contribution": True})
                previews.append(f"{message['speaker']}：{message['content']}")
                truncated |= message["truncated"] is True
            continue
        content = payload.get("content")
        structured = payload.get("input_format") == "structured_user_turn"
        message = _message_projection(content, structured=structured)
        truncated = truncated or payload.get("text_truncated") is True or payload.get("capture_status") in (
            "partial", "overflow",
        )
        if message is None and content != "":
            continue
        if message is not None:
            truncated = truncated or message.get("truncated") is True
        text = (
            content if isinstance(content, str) and payload.get("input_format") == "plain_preview"
            else _unwrap_user_turn(
                content if isinstance(content, str) else json.dumps(content, ensure_ascii=False),
                structured=structured,
            )
        )
        item: dict[str, object] = {"role": "user", "content": text}
        author = payload.get("host_author")
        name = (
            author.get("display_name")
            if isinstance(author, dict) and type(author.get("version")) is int and author["version"] == 1
            else payload.get("speaker")
        )
        if isinstance(name, str) and name:
            item["name"] = name
        items.append(item)
        previews.append(text)
    display = (
        {"kind": "messages", "items": items, "truncated": truncated}
        if items else {"kind": "value", "value": None, "truncated": truncated}
    )
    return display, _preview("\n\n".join(previews)) if previews else ""


def reading_model_calls(events: list[AgentEvent], *, turn_status: str) -> list[dict[str, object]]:
    calls = project_model_calls(events, turn_status=turn_status)
    responses = {event.event_ref: event for event in events if event.event_type == "model_response"}
    by_ref = {event.event_ref: event for event in events}
    for call in calls:
        boundary = by_ref[call["request_event_ref"] or call["response_event_ref"]]
        call["input_display"], call["input_preview"] = reading_input_display(
            {**load_event_payload(event), "contribution": True}
            if event.event_type == "group_contribution" else load_event_payload(event)
            for event in events if event.event_type in {"user_input", "group_contribution"}
            and event.turn_id == boundary.turn_id and event.sequence <= boundary.sequence
        )
        call["input_deferred"] = False
        response = responses.get(call["response_event_ref"])
        payload = load_event_payload(response) if response is not None else {}
        content, error, refusal = payload.get("content"), payload.get("error"), payload.get("refusal")
        if content:
            call["output_kind"], call["output_path"] = "content", "content"
            # Audit capture already bounds this value; do not add a reading-preview cutoff.
            call["output_display"] = {
                "kind": "value", "value": content,
                "truncated": payload.get("capture_status") in ("partial", "overflow"),
            }
        elif error or refusal:
            call["output_kind"] = "error"
            call["output_path"] = "error" if error else "refusal"
            call["output_display"] = {
                "kind": "value", "value": error or refusal,
                "truncated": payload.get("capture_status") in ("partial", "overflow"),
            }
            call["output_preview"] = _preview(error or refusal)
        else:
            call["output_kind"] = "tool_calls" if payload.get("tool_calls") else "empty"
            call["output_path"] = ""
            call["output_display"] = None
            call["output_preview"] = ""
    return calls
