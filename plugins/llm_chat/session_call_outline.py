"""Build an ordered turn outline from call metadata and safe search excerpts."""

from __future__ import annotations

from codecs import getincrementaldecoder
from collections import defaultdict
from collections.abc import Mapping
from typing import Literal, NotRequired, TypedDict

from sqlalchemy import LargeBinary, and_, case, cast, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased
from sqlalchemy.sql.elements import ColumnElement
from sqlalchemy.sql.selectable import Subquery

from .models import AgentEvent

_CALL_STEP_LIMIT = 32
_TOOL_NAME_BYTES = 120
_QUERY_BYTES = 512
_MODEL_EVENTS = ("model_request", "model_response")
_TOOL_EVENTS = ("assistant_tool_call", "tool_result")
_START_EVENTS = ("model_request", "assistant_tool_call")
_TERMINAL_EVENTS = ("model_response", "tool_result")
_SETTLED_EVENTS = (*_TERMINAL_EVENTS, "model_attempt")


class CallStep(TypedDict):
    kind: Literal["model", "tool", "model_response", "model_attempt"]
    event_ref: str
    sequence: int
    number: int | None
    name: str
    status: str
    duration_ms: int | None
    query: NotRequired[str]
    query_truncated: NotRequired[Literal[True]]


def _step_keys(turn_ids: list[int]) -> Subquery:
    event = AgentEvent
    tool = event.event_type.in_(_TOOL_EVENTS)
    actual_model = event.event_type.in_(_MODEL_EVENTS)
    family = case((tool, "tool"), (actual_model, "model"), else_="aggregate")
    # A missing identity is never a shared identity, even on the same attempt.
    missing_identity = or_(event.execution_ref.is_(None), event.execution_ref == "")
    isolated = case((or_(missing_identity, event.event_type == "model_attempt"), event.id))
    pair = (event.turn_id, family, event.execution_ref, isolated)
    facts = select(
        event.id,
        event.turn_id,
        event.sequence,
        event.event_type,
        func.min(case((event.event_type.in_(_START_EVENTS), event.sequence)))
        .over(partition_by=pair).label("start_sequence"),
        func.max(case((event.event_type.in_(_TERMINAL_EVENTS), event.sequence)))
        .over(partition_by=pair).label("terminal_sequence"),
        func.count().over(partition_by=pair).label("group_size"),
        func.max(case((actual_model, 1), else_=0))
        .over(partition_by=(event.turn_id, event.attempt)).label("has_actual"),
    ).where(
        event.turn_id.in_(turn_ids),
        event.event_type.in_((*_MODEL_EVENTS, *_TOOL_EVENTS, "model_attempt")),
    ).subquery().c

    # Match the detail view: ambiguous identities and reversed events are
    # independent records, not evidence of another event's outcome.
    valid_pair = and_(facts.group_size == 2, facts.start_sequence < facts.terminal_sequence).is_(True)
    return select(
        facts.id,
        facts.turn_id,
        facts.sequence,
        case((valid_pair, facts.terminal_sequence)).label("terminal_sequence"),
        or_(facts.group_size == 1, valid_pair).label("unambiguous"),
        func.row_number().over(partition_by=facts.turn_id, order_by=facts.sequence).label("position"),
    ).where(
        or_(~facts.event_type.in_(_TERMINAL_EVENTS), ~valid_pair),
        or_(facts.event_type != "model_attempt", facts.has_actual == 0),
    ).subquery()


def _search_query_prefix() -> ColumnElement[bytes | None]:
    # The model-facing and legacy arguments are not audit-sanitized. Never
    # fall back to them if the audited capture is unavailable or incomplete.
    payload = AgentEvent.payload_json
    query_path = "$.audit_arguments.data.query"
    status_path = "$.capture_status"
    redactions_path = "$.audit_arguments.redactions"
    redactions = func.json_type(payload, redactions_path)
    complete = and_(
        func.json_extract(payload, "$.audit_arguments.capture_status") == "complete",
        or_(func.json_type(payload, status_path).is_(None), func.json_extract(payload, status_path) == "complete"),
        or_(redactions.is_(None), and_(redactions == "array", func.json_array_length(payload, redactions_path) == 0)),
    )
    return case((func.json_valid(payload) == 1, case((
        and_(complete, func.json_type(payload, query_path) == "text"),
        func.substr(cast(func.json_extract(payload, query_path), LargeBinary), 1, _QUERY_BYTES + 1),
    ))))


async def reading_call_outlines(
    db: AsyncSession, turn_statuses: Mapping[int, str],
) -> tuple[dict[int, list[CallStep]], set[int]]:
    if not turn_statuses:
        return {}, set()
    step_keys = _step_keys(list(turn_statuses))
    keys = step_keys.c
    event = AgentEvent
    terminal = aliased(AgentEvent)
    settled = event.event_type.in_(_SETTLED_EVENTS)
    tool_name = func.coalesce(func.nullif(terminal.tool_name, ""), event.tool_name)
    # Inspect only the visible invocation itself, not its result, a mismatched
    # terminal tool name, or the extra row used to detect truncation.
    search_call = and_(
        keys.position <= _CALL_STEP_LIMIT, keys.unambiguous,
        event.event_type == "assistant_tool_call", event.tool_name == "web_search", tool_name == "web_search",
    )
    # Finish pairing before limiting visible steps so paired terminal rows
    # consume no extra slots and results after the cutoff are not lost.
    rows = (await db.execute(select(
        keys.turn_id, keys.sequence, keys.position, event.event_type, event.event_ref,
        (event.execution_ref != "").label("has_identity"),
        case((settled, event.status), else_=terminal.status).label("status"),
        case((settled, event.duration_ms), else_=terminal.duration_ms).label("duration_ms"),
        func.substr(tool_name, 1, _TOOL_NAME_BYTES).label("tool_name"),
        case((search_call, _search_query_prefix())).label("query_prefix"),
    ).select_from(step_keys).join(event, event.id == keys.id).outerjoin(
        terminal, and_(terminal.turn_id == keys.turn_id, terminal.sequence == keys.terminal_sequence),
    ).where(keys.position <= _CALL_STEP_LIMIT + 1).order_by(keys.turn_id, keys.position))).all()

    steps: dict[int, list[CallStep]] = defaultdict(list)
    truncated: set[int] = set()
    model_numbers: dict[int, int] = defaultdict(int)
    for row in rows:
        if row.position > _CALL_STEP_LIMIT:
            truncated.add(row.turn_id)
            continue
        number = None
        name = ""
        kind: Literal["model", "tool", "model_response", "model_attempt"]
        if row.event_type == "model_request":
            kind = "model"
            model_numbers[row.turn_id] += 1
            number = model_numbers[row.turn_id]
        elif row.event_type == "model_response":
            kind = "model_response"
        elif row.event_type == "model_attempt":
            kind = "model_attempt"
        else:
            kind = "tool"
            name = (row.tool_name or "").encode("utf-8")[:_TOOL_NAME_BYTES].decode("utf-8", errors="ignore")
        status = row.status
        if status is None:
            live = turn_statuses[row.turn_id] == "running" and (kind == "tool" or row.has_identity)
            status = "running" if live else "not_recorded"
        step: CallStep = {
            "kind": kind, "event_ref": row.event_ref, "sequence": row.sequence,
            "number": number, "name": name, "status": status, "duration_ms": row.duration_ms,
        }
        if row.query_prefix:
            query_truncated = len(row.query_prefix) > _QUERY_BYTES
            try:
                # Retain only complete UTF-8 characters at the byte cutoff.
                query = getincrementaldecoder("utf-8")().decode(row.query_prefix[:_QUERY_BYTES], final=not query_truncated)
            except UnicodeDecodeError:
                query = ""
            if query.strip() and "\x00" not in query:
                step["query"] = query
                if query_truncated:
                    step["query_truncated"] = True
        steps[row.turn_id].append(step)
    return dict(steps), truncated
