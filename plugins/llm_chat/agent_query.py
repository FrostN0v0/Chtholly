"""Scope-safe query service for persisted context sessions and AgentEvent payloads."""

from __future__ import annotations

import json
from collections.abc import Mapping, Iterator

from sqlalchemy import select
from entari_plugin_database import get_session

from .models import AgentTurn, AgentEvent, ContextSession
from .agent_events import get_event_by_ref
from .agent_context import ContextReadGrant, AgentAccessContext
from .context_reads import payload_digest, public_payload_path, model_readable_payload
from .session_manager import (
    pin_event,
    get_session_by_ref,
    load_model_handoff,
    model_history_filter,
)
from .core.model_audit import ADMIN_ONLY_EVENT_TYPES


class AgentQueryError(ValueError):
    pass


def _require_scope(access: AgentAccessContext | None) -> AgentAccessContext:
    if access is None:
        raise AgentQueryError("Agent history access is not allowed outside llm_chat generation")
    return access


async def _event_owner(event_id: int) -> tuple[ContextSession, str] | None:
    async with get_session() as db:
        row = (
            await db.execute(
                select(ContextSession, AgentTurn.user_id)
                .join(AgentTurn, AgentTurn.session_id == ContextSession.id)
                .join(AgentEvent, AgentEvent.turn_id == AgentTurn.id)
                .where(AgentEvent.id == event_id, model_history_filter())
            )
        ).one_or_none()
    return (row[0], row[1]) if row is not None else None


def _authorize_session(access: AgentAccessContext, context_session: ContextSession) -> None:
    if context_session.scope_id != access.scope_id:
        raise AgentQueryError("Session is outside llm_chat scope and is not allowed")
    if context_session.status == "sealed":
        raise AgentQueryError("Sealed session access is not allowed")
    if access.trigger_kind == "scheduled" and context_session.id != access.session_id:
        raise AgentQueryError("Archived session access requires a participant turn")


def _own_chat_turns(access: AgentAccessContext):
    return AgentTurn.user_id == access.user_id, AgentTurn.trigger_kind == "message"


def _own_payload(access: AgentAccessContext, context_session: ContextSession, user_id: str) -> bool:
    return access.trigger_kind in {"message", "question_answer"} and context_session.purpose == "chat" and user_id == access.user_id


async def _require_session_history(access: AgentAccessContext, context_session: ContextSession) -> None:
    _authorize_session(access, context_session)
    if context_session.id == access.session_id:
        return
    async with get_session() as db:
        own_turns = select(AgentTurn.id).where(AgentTurn.session_id == context_session.id, *_own_chat_turns(access))
        if context_session.purpose != "chat" or not await db.scalar(select(own_turns.exists())):
            raise AgentQueryError("This session has no history for the current participant")


async def list_sessions_payload(
    access: AgentAccessContext | None,
    *,
    limit: int,
    before_session_ref: str = "",
) -> dict[str, object]:
    current = _require_scope(access)
    if current.trigger_kind not in {"message", "question_answer"}:
        raise AgentQueryError("Archived session access requires a participant turn")
    own_turns = select(AgentTurn.id).where(AgentTurn.session_id == ContextSession.id, *_own_chat_turns(current))
    visible = (
        ContextSession.scope_id == current.scope_id,
        ContextSession.status != "sealed",
        ContextSession.purpose == "chat",
        own_turns.exists(),
    )
    statement = select(ContextSession).where(*visible).order_by(ContextSession.sequence.desc()).limit(limit + 1)
    async with get_session() as db:
        if before := before_session_ref.strip():
            sequence = await db.scalar(select(ContextSession.sequence).where(*visible, ContextSession.session_ref == before))
            if sequence is None:
                raise AgentQueryError("The session cursor is not available to the current participant")
            statement = statement.where(ContextSession.sequence < sequence)
        sessions = (await db.scalars(statement)).all()
    return {
        "sessions": [
            {
                "session_ref": item.session_ref,
                "sequence": item.sequence,
                "status": item.status,
                "start_reason": item.start_reason,
                "close_reason": item.close_reason,
                "created_at": item.created_at.isoformat(),
                "closed_at": item.closed_at.isoformat() if item.closed_at else None,
            }
            for item in sessions[:limit]
        ],
        "next_session_ref": sessions[limit - 1].session_ref if len(sessions) > limit else "",
    }


async def read_session_handoff_payload(
    access: AgentAccessContext | None,
    session_ref: str,
) -> dict[str, object]:
    current = _require_scope(access)
    context_session = await get_session_by_ref(session_ref.strip())
    if context_session is None:
        raise AgentQueryError("Unknown session_ref")
    await _require_session_history(current, context_session)
    return {
        "session_ref": context_session.session_ref,
        "status": context_session.status,
        "start_reason": context_session.start_reason,
        "close_reason": context_session.close_reason,
        "handoff": await load_model_handoff(
            context_session, session_factory=get_session,
            user_id=current.user_id if current.trigger_kind != "scheduled" else None,
        ),
    }


async def list_tool_executions_payload(
    access: AgentAccessContext | None,
    *,
    session_ref: str = "",
    limit: int = 20,
) -> dict[str, object]:
    current = _require_scope(access)
    context_session = await get_session_by_ref(session_ref.strip()) if session_ref.strip() else None
    async with get_session() as db:
        if not session_ref.strip():
            context_session = await db.get(ContextSession, current.session_id)
        if context_session is None:
            raise AgentQueryError("Unknown session_ref")
        await _require_session_history(current, context_session)
        owner = (AgentTurn.user_id == current.user_id,) if current.trigger_kind == "scheduled" else _own_chat_turns(current)
        rows = list(
            (
                await db.execute(
                    select(AgentEvent)
                    .join(AgentTurn, AgentTurn.id == AgentEvent.turn_id)
                    .join(ContextSession, ContextSession.id == AgentTurn.session_id)
                    .where(
                        AgentTurn.session_id == context_session.id,
                        *owner,
                        AgentEvent.event_type == "tool_result",
                        model_history_filter(),
                    )
                    .order_by(AgentEvent.created_at.desc(), AgentEvent.sequence.desc())
                    .limit(max(1, limit))
                )
            )
            .scalars()
            .all()
        )
    return {
        "executions": [
            {
                "event_ref": event.event_ref,
                "execution_ref": event.execution_ref,
                "tool": event.tool_name,
                "status": event.status,
                "effect": event.effect,
                "duration_ms": event.duration_ms,
                "created_at": event.created_at.isoformat(),
            }
            for event in rows
        ]
    }


def _bounded_payload(value: object, *, max_chars: int, offset: int) -> dict[str, object]:
    if isinstance(value, str):
        start = max(0, offset)
        end = min(len(value), start + max_chars)
        return {
            "data": value[start:end],
            "offset": start,
            "next_offset": end if end < len(value) else None,
            "total_chars": len(value),
        }
    serialized = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    if len(serialized) <= max_chars:
        return {"data": value, "offset": 0, "next_offset": None, "total_chars": len(serialized)}
    return {
        "stored": True,
        "chars": len(serialized),
        "error": "Payload is too large; select a narrower path",
    }


async def _readable_event(
    access: AgentAccessContext,
    event: AgentEvent,
) -> tuple[ContextSession, str, dict[str, object]]:
    if event.event_type in ADMIN_ONLY_EVENT_TYPES or not event.model_visible:
        raise AgentQueryError("Private audit events are not model-readable")
    owner = await _event_owner(event.id)
    if owner is None:
        raise AgentQueryError("Event is not in model-readable history")
    context_session, user_id = owner
    if context_session.scope_id != access.scope_id or context_session.status == "sealed":
        raise AgentQueryError("Event session is sealed or outside llm_chat scope")
    if context_session.id != access.session_id:
        async with get_session() as db:
            generation_session = await db.get(ContextSession, access.session_id)
            if (
                generation_session is None
                or generation_session.scope_id != access.scope_id
                or generation_session.status == "sealed"
            ):
                raise AgentQueryError("Generation session is sealed or outside llm_chat scope")
    return context_session, user_id, model_readable_payload(event)


def _matching_grants(
    access: AgentAccessContext,
    event: AgentEvent,
    context_session: ContextSession,
    payload: Mapping[str, object],
    *,
    path: str,
) -> Iterator[ContextReadGrant]:
    for grant in access.context_read_grants:
        if (
            grant.scope_id != access.scope_id
            or grant.session_id != context_session.id
            or grant.generation_session_id != access.session_id
            or grant.generation_turn_id != access.turn_id
            or grant.event_ref != event.event_ref
            or grant.execution_ref != event.execution_ref
            or (path and path != grant.path and not path.startswith(grant.path + "."))
        ):
            continue
        try:
            if payload_digest(public_payload_path(payload, grant.path)) == grant.sha256:
                yield grant
        except KeyError:
            continue


def _authorized_payload(
    access: AgentAccessContext,
    event: AgentEvent,
    context_session: ContextSession,
    user_id: str,
    payload: Mapping[str, object],
    *,
    path: str,
    offset: int,
    max_chars: int,
) -> dict[str, object]:
    own = _own_payload(access, context_session, user_id)
    if path:
        try:
            selected = public_payload_path(payload, path)
        except KeyError as exc:
            raise AgentQueryError("Unknown or private event payload path is not model-readable") from exc
        if not own and next(_matching_grants(access, event, context_session, payload, path=path), None) is None:
            raise AgentQueryError("Stored payload requires participant ownership or an exact context reference")
        return _bounded_payload(selected, max_chars=max_chars, offset=offset)
    if own or (access.trigger_kind == "scheduled" and context_session.id == access.session_id and user_id == access.user_id):
        return _bounded_payload(model_readable_payload(event, compact=True), max_chars=max_chars, offset=0)
    compact = _granted_references(_matching_grants(access, event, context_session, payload, path=""))
    return _bounded_payload(compact, max_chars=max_chars, offset=0)


def _granted_references(grants: Iterator[ContextReadGrant]) -> dict[str, object]:
    references = [
        {"event_ref": grant.event_ref, "path": grant.path, "sha256": grant.sha256, "stored": True}
        for grant in grants
    ]
    if not references:
        raise AgentQueryError("Stored payload requires participant ownership or an exact context reference")
    return {"references": references}


async def read_event_payload(
    access: AgentAccessContext | None,
    *,
    event_ref: str,
    path: str = "",
    offset: int = 0,
    max_chars: int,
) -> dict[str, object]:
    current = _require_scope(access)
    event = await get_event_by_ref(event_ref.strip())
    if event is None:
        raise AgentQueryError("Unknown event_ref")
    context_session, user_id, payload = await _readable_event(current, event)
    data = _authorized_payload(
        current,
        event,
        context_session,
        user_id,
        payload,
        path=path,
        offset=offset,
        max_chars=max_chars,
    )
    return {
        "event_ref": event.event_ref,
        "event_type": event.event_type,
        "tool": event.tool_name,
        "status": event.status,
        "effect": event.effect,
        "path": path,
        **data,
    }


async def read_tool_execution_payload(
    access: AgentAccessContext | None,
    *,
    execution_ref: str,
    path: str = "",
    offset: int = 0,
    max_chars: int,
) -> dict[str, object]:
    current = _require_scope(access)
    async with get_session() as db:
        events = list(
            (
                await db.execute(
                    select(AgentEvent)
                    .where(
                        AgentEvent.execution_ref == execution_ref.strip(),
                        AgentEvent.event_type.in_(("assistant_tool_call", "tool_result")),
                        AgentEvent.model_visible.is_(True),
                    )
                    .order_by(AgentEvent.sequence.asc())
                )
            )
            .scalars()
            .all()
        )
    call_event = next((event for event in events if event.event_type == "assistant_tool_call"), None)
    result_event = next((event for event in events if event.event_type == "tool_result"), None)
    if call_event is None or result_event is None:
        raise AgentQueryError("Unknown execution_ref")
    call_session, call_user, call_payload = await _readable_event(current, call_event)
    result_session, result_user, result_payload = await _readable_event(current, result_event)
    if (
        call_event.turn_id != result_event.turn_id
        or call_event.attempt != result_event.attempt
        or call_session.id != result_session.id
    ):
        raise AgentQueryError("Execution events do not belong to the same turn")
    if path:
        root = path.split(".", 1)[0]
        if root not in {"arguments", "result"}:
            raise AgentQueryError("Unknown or private event payload path")
        target, owner, user_id, payload = (
            (call_event, call_session, call_user, call_payload)
            if root == "arguments"
            else (result_event, result_session, result_user, result_payload)
        )
        data = _authorized_payload(
            current,
            target,
            owner,
            user_id,
            payload,
            path=path,
            offset=offset,
            max_chars=max_chars,
        )
    else:
        if _own_payload(current, result_session, result_user) or (
            current.trigger_kind == "scheduled" and result_session.id == current.session_id and result_user == current.user_id
        ):
            compact = {
                "arguments": model_readable_payload(call_event, compact=True).get("arguments", {}),
                "result": model_readable_payload(result_event, compact=True).get("result", {}),
            }
        else:
            compact = _granted_references(
                grant
                for event, owner, payload in (
                    (call_event, call_session, call_payload),
                    (result_event, result_session, result_payload),
                )
                for grant in _matching_grants(current, event, owner, payload, path="")
            )
        data = _bounded_payload(compact, max_chars=max_chars, offset=0)
    return {
        "execution_ref": result_event.execution_ref,
        "call_event_ref": call_event.event_ref,
        "result_event_ref": result_event.event_ref,
        "tool": result_event.tool_name,
        "status": result_event.status,
        "effect": result_event.effect,
        "path": path,
        **data,
    }


async def pin_context_payload(
    access: AgentAccessContext | None,
    *,
    event_ref: str,
    label: str,
) -> dict[str, object]:
    current = _require_scope(access)
    if current.trigger_kind not in {"message", "question_answer"}:
        raise AgentQueryError("Context pinning requires a participant turn")
    event = await get_event_by_ref(event_ref.strip())
    if event is None:
        raise AgentQueryError("Unknown event_ref")
    if event.event_type in ADMIN_ONLY_EVENT_TYPES or not event.model_visible:
        raise AgentQueryError("Private audit events cannot be pinned")
    context_session, user_id, _payload = await _readable_event(current, event)
    if not _own_payload(current, context_session, user_id):
        raise AgentQueryError("Only context from the current participant can be pinned")
    anchor = await pin_event(
        current.scope_id,
        event.id,
        label=label.strip() or "Pinned context",
        created_by_user_id=current.user_id,
    )
    return {"pinned": True, "event_ref": event.event_ref, "label": anchor.label}
