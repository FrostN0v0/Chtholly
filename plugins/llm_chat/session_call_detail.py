"""Read one selected conversation call, never a provider prompt or another turn's evidence."""

from __future__ import annotations

import json
from typing import Any
from collections.abc import Callable

from sqlalchemy import case, func, select, literal
from sqlalchemy.orm import load_only
from sqlalchemy.ext.asyncio import AsyncSession

from .models import AgentTurn, AgentEvent, ContextSession
from .core.image_origin import safe_image_prompt
from .session_reading import _field_path, contribution_payload, reading_input_display
from .session_inspection import _nested_user_content_expr
from .session_steering_reading import is_group_contribution, paired_receipt, steer_receipts

_MODEL = ("model_request", "model_response")
_TOOL = ("assistant_tool_call", "tool_result")
_META = load_only(
    AgentEvent.id, AgentEvent.turn_id, AgentEvent.sequence, AgentEvent.event_type, AgentEvent.event_ref,
    AgentEvent.execution_ref, AgentEvent.tool_name, AgentEvent.status, AgentEvent.effect, AgentEvent.duration_ms,
)
_INLINE = 8000
_INPUTS = 8
_INPUT_SOURCE_CHARS = 32_000


def _payload():
    return case((func.json_valid(AgentEvent.payload_json) == 1, AgentEvent.payload_json), else_="{}")


def _string(payload, path):
    return case((func.json_type(payload, path) == "text", func.json_extract(payload, path)))


def _preview_columns(payload, path):
    return func.json_type(payload, path), func.substr(func.json_extract(payload, path), 1, _INLINE + 1)


def _display(kind: str | None, raw: str | None) -> dict[str, object] | None:
    if kind is None:
        return None
    truncated = raw is not None and len(raw) > _INLINE
    if kind == "text":
        value = raw[:_INLINE] if raw else ""
    elif truncated or kind == "null":
        value = None
    elif kind in ("true", "false"):
        value = kind == "true"
    else:
        try:
            value = json.loads(raw) if raw is not None else None
        except (ValueError, RecursionError):
            value, truncated = None, True
    return {"kind": "value", "value": value, "truncated": truncated}


async def _structured_excerpt(db: AsyncSession, event: AgentEvent, field: str) -> str:
    """Read a human-readable field, not a torn JSON prefix or hidden event siblings."""
    payload = _payload()
    base = f"$.{field}"
    if field in {"content", "error", "refusal"}:
        fields = [
            _string(payload, base + ".message"), _string(payload, base + ".text"),
            case((_string(payload, base + "[0].type").in_(("text", "output_text")),
                  _string(payload, base + "[0].text"))),
        ]
    elif field in {"arguments", "audit_arguments.data"}:
        fields = [_string(payload, base + path) for path in (".query", ".text", ".segments[0].text", ".prompt")]
    else:
        paths = (".error.message", ".error", ".summary", ".results[0].title", ".title", ".text", ".content")
        fields = [_string(payload, base + path) for path in paths]
    text = func.coalesce(*(func.nullif(part, "") for part in fields))
    excerpt = await db.scalar(select(func.substr(text, 1, 401)).where(AgentEvent.id == event.id))
    return excerpt[:399] + "…" if excerpt and len(excerpt) > 400 else excerpt or ""


async def _pair(
    db: AsyncSession, anchor: AgentEvent, kinds: tuple[str, str]
) -> tuple[AgentEvent | None, AgentEvent | None]:
    """Only an unambiguous, ordered pair in this turn may inherit the other event's evidence."""
    fallback = (anchor, None) if anchor.event_type == kinds[0] else (None, anchor)
    identity = anchor.execution_ref
    if not identity and kinds == _MODEL:
        # Older archives kept the request identity inside the payload. Read this scalar only on demand.
        key = _string(_payload(), "$.request_id")
        identity = await db.scalar(select(key).where(AgentEvent.id == anchor.id))
        matches = (AgentEvent.execution_ref == "", key == identity)
    else:
        matches = (AgentEvent.execution_ref == identity,)
    if not identity:
        return fallback
    rows = (await db.scalars(select(AgentEvent).options(_META).where(
        AgentEvent.turn_id == anchor.turn_id, AgentEvent.event_type.in_(kinds), *matches,
    ).order_by(AgentEvent.sequence).limit(3))).all()
    if len(rows) != 2 or (rows[0].event_type, rows[1].event_type) != kinds:
        return fallback
    if kinds == _TOOL and rows[0].tool_name != rows[1].tool_name:
        return fallback
    return rows[0], rows[1]


async def _input_display(db: AsyncSession, request: AgentEvent) -> dict[str, object]:
    # Reuse the reader's attribution/quote projection. For an oversized legacy input, keep
    # just its main text, never a raw prefix of an incomplete structured envelope.
    payload = _payload()
    raw_text = _string(payload, "$.content")
    nested = case((func.json_valid(raw_text) == 1, raw_text), else_="{}")
    fmt = _string(payload, "$.input_format")
    excerpt = case(
        (fmt == "plain_preview", raw_text),
        (fmt == "structured_user_turn", _string(nested, "$.content")),
        (func.json_type(payload, "$.content") == "object", _string(payload, "$.content.content")),
        (func.json_type(nested, "$.content") == "text", _nested_user_content_expr(payload)),
        else_=raw_text,
    )
    author = case(
        (func.json_extract(payload, "$.host_author.version") == 1, _string(payload, "$.host_author.display_name")),
        else_=_string(payload, "$.speaker"),
    )
    selected = case((func.length(payload) <= _INPUT_SOURCE_CHARS, payload), else_=func.json_object(
        "input_format", "plain_preview", "content", func.substr(excerpt, 1, 2400),
        "speaker", func.substr(author, 1, 160), "text_truncated", func.json("true"),
    ))
    rows = (await db.execute(select(
        AgentEvent.event_type, AgentEvent.sequence,
        func.json_extract(payload, "$.steer_sequence"),
        case((is_group_contribution(), contribution_payload(payload)), else_=selected),
    ).where(
        AgentEvent.turn_id == request.turn_id, AgentEvent.sequence <= request.sequence,
        (AgentEvent.event_type == "user_input") | is_group_contribution(),
    ).order_by(AgentEvent.sequence.desc()).limit(_INPUTS + 1))).all()
    window = rows[:_INPUTS]
    receipts = await steer_receipts(db, [request.turn_id]) if any(
        type(steer_sequence) is int and steer_sequence >= 2 for _, _, steer_sequence, _ in window
    ) else {}
    values = []
    for kind, sequence, steer_sequence, raw in reversed(window):
        value = json.loads(raw)
        if not isinstance(value, dict):
            continue
        group = kind == "group_contribution"
        receipt = paired_receipt(receipts, request.turn_id, steer_sequence, sequence, group=group)
        if (receipt is not None and receipt.restricted) or (group and receipt is None):
            continue
        if group:
            value["contribution"] = True
        values.append(value)
    display, _ = reading_input_display(values)
    if len(rows) > _INPUTS:
        display["truncated"] = True
    return display


async def _model_detail(db: AsyncSession, anchor: AgentEvent, turn_status: str, trigger: str) -> dict[str, object]:
    if anchor.event_type == "model_request":
        request, result = await _pair(db, anchor, _MODEL)
    else:
        # An orphan response or legacy aggregate is its own record, not a guessed request.
        request, result = None, anchor
    payload = _payload()
    model = await db.scalar(select(func.substr(_string(payload, "$.model"), 1, 200)).where(AgentEvent.id == anchor.id))
    output_kind, path, display = "empty", "", None
    deferred = False
    if result is not None:
        content, raw, error, raw_error, refusal, raw_refusal, tool_count, capture = (await db.execute(select(
            *_preview_columns(payload, "$.content"), *_preview_columns(payload, "$.error"),
            *_preview_columns(payload, "$.refusal"),
            func.json_array_length(payload, "$.tool_calls"), _string(payload, "$.capture_status"),
        ).where(AgentEvent.id == result.id))).one()
        fields = (("content", content, raw), ("error", error, raw_error), ("refusal", refusal, raw_refusal))
        for key, kind, value in fields:
            if kind not in (None, "null") and value not in (None, "") and (kind != "array" or value != "[]"):
                output_kind, path = ("content" if key == "content" else "error"), key
                display = _display(kind, value)
                deferred = bool(display and display["truncated"])
                if display is not None and capture in ("partial", "overflow"):
                    display["truncated"] = True
                break
        else:
            if tool_count:
                output_kind = "tool_calls"
    preview = (
        await _structured_excerpt(db, result, path)
        if result and display and display["value"] is None and deferred else ""
    )
    return {
        "model": model,
        "status": result.status if result else "running" if turn_status == "running" else "not_recorded",
        "duration_ms": result.duration_ms if result else None,
        "request_event_ref": request.event_ref if request else None,
        "response_event_ref": result.event_ref if result else None,
        "input_display": await _input_display(db, request) if request and trigger == "message" else None,
        "output_kind": output_kind, "output_path": path, "output_display": display, "output_deferred": deferred,
        "output_preview": preview,
        "output_capture_status": capture if result is not None else None,
    }


async def _action_fields(db: AsyncSession, event: AgentEvent, name: str, paths: list[str], limit: int) -> list[str]:
    """Select safe scalar fields; a redacted image URL must not hide a retained result title."""
    payload = _payload()
    root = f"$.audit_{name}"
    manifest_path = root + ".redactions"
    row = (await db.execute(select(
        _string(payload, root + ".capture_status"), func.json_type(payload, manifest_path),
        func.substr(func.json_extract(payload, manifest_path), 1, _INLINE + 1),
        *(func.substr(_string(payload, f"{root}.data.{path}"), 1, limit + 1) for path in paths),
    ).where(
        AgentEvent.id == event.id,
        func.json_type(payload, "$.capture_status").is_(None) | (_string(payload, "$.capture_status") == "complete"),
    ))).one_or_none()
    if row is None:
        return []
    capture, kind, raw, *values = row
    if kind not in (None, "array") or (raw and len(raw) > _INLINE):
        return []
    try:
        omissions = json.loads(raw) if raw else []
    except (ValueError, RecursionError):
        return []
    if not isinstance(omissions, list) or capture != ("redacted" if omissions else "complete"):
        return []
    for omission in omissions:
        path = omission.get("path") if isinstance(omission, dict) else None
        if not isinstance(path, str) or not path.startswith("$.") or "<key>" in path:
            return []
        for i, selected in enumerate(paths):
            field = "$." + selected
            if field == path or any(field.startswith(path + sep) or path.startswith(field + sep) for sep in (".", "[")):
                values[i] = None
    return [value for value in values if isinstance(value, str) and value.strip()]


async def _tool_detail(db: AsyncSession, anchor: AgentEvent, turn_status: str) -> dict[str, object]:
    start, end = await _pair(db, anchor, _TOOL)
    call: dict[str, object] = {
        "tool_name": (end.tool_name if end and end.tool_name else anchor.tool_name)[:120],
        "status": end.status if end else "running" if turn_status == "running" else "not_recorded",
        "effect": end.effect if end else anchor.effect, "duration_ms": end.duration_ms if end else None,
        "call_event_ref": start.event_ref if start else None, "result_event_ref": end.event_ref if end else None,
        "error": None,
    }
    if anchor.tool_name in ("send_msg", "finish_turn"):
        return call
    if anchor.tool_name == "web_search":
        if end and end.status == "succeeded":
            titles = await _action_fields(db, end, "result", [f"results[{i}].title" for i in range(5)], 160)
            call["titles"] = [title if len(title) <= 160 else title[:159] + "…" for title in titles]
        return call
    if anchor.tool_name in ("generate_image", "edit_image"):
        if start:
            prompts = await _action_fields(db, start, "arguments", ["prompt"], 32_000)
            if prompts and (prompt := safe_image_prompt(prompts[0])):
                call["prompt"] = prompt.strip()
        return call
    payload = _payload()
    for name, event in (("arguments", start), ("result", end)):
        path, display, capture = "", None, None
        if event is not None:
            field = _field_path(payload, name)
            sql_path = literal("$.") + func.nullif(field, "")
            path, kind, raw, capture = (await db.execute(select(
                field, *_preview_columns(payload, sql_path), _string(payload, f"$.audit_{name}.capture_status"),
            ).where(AgentEvent.id == event.id))).one()
            display = _display(kind, raw)
            if name == "result" and display and isinstance(display["value"], dict):
                error = display["value"].get("error")
                if isinstance(error, str):
                    call["error"] = error[:1200]
            if display and display["value"] is None and display["truncated"]:
                call[f"{name}_preview"] = await _structured_excerpt(db, event, path)
        call.update({f"{name}_path": path, f"{name}_display": display, f"{name}_capture_status": capture})
    return call


async def reading_call_detail(
    turn_ref: str, event_ref: str, *, session_factory: Callable[..., Any]
) -> dict[str, object] | None:
    async with session_factory() as db:
        found = (await db.execute(select(AgentEvent, AgentTurn.status, AgentTurn.trigger_kind).options(_META)
            .join(AgentTurn, AgentTurn.id == AgentEvent.turn_id)
            .join(ContextSession, ContextSession.id == AgentTurn.session_id)
            .where(AgentTurn.turn_ref == turn_ref, AgentEvent.event_ref == event_ref,
                   ContextSession.purpose == "chat", ContextSession.reminder_task_ref == "",
                   AgentEvent.event_type.in_((*_MODEL, *_TOOL, "model_attempt"))))).one_or_none()
        if found is None:
            return None
        anchor, status, trigger = found
        if anchor.event_type in _TOOL:
            return {"kind": "tool", "call": await _tool_detail(db, anchor, status)}
        kind = "model" if anchor.event_type == "model_request" else anchor.event_type
        return {"kind": kind, "call": await _model_detail(db, anchor, status, trigger)}
