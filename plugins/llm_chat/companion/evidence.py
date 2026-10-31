"""Host-attributed member evidence shared by storage, reflection and admin readers."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence

from sqlalchemy import JSON, case, func, select, type_coerce
from sqlalchemy.ext.asyncio import AsyncSession

from ..models import AgentTurn, AgentEvent, RelationshipIdentity
from ..agent_events import load_event_payload
from ..scheduled_chat_context import _own_input_text


def _host_input_key(payload: Mapping[str, object]) -> tuple[str, str, str] | None:
    author = payload.get("host_author")
    if not isinstance(author, Mapping) or type(author.get("version")) is not int or author.get("version") != 1:
        return None
    subject, speaker, source = author.get("user_id"), author.get("speaker_id"), author.get("source_message_id")
    if not all(isinstance(value, str) for value in (subject, speaker, source)) or not subject or not speaker:
        return None
    return subject, speaker, source


def confirmed_engaged_inputs(events: Sequence[AgentEvent]) -> frozenset[tuple[str, str, str]]:
    """Validate exact finalized sources against real authors and confirmed receipt evidence."""
    authors: set[tuple[str, str, str]] = set()
    participation = []
    confirmed = False
    for event in events:
        payload = load_event_payload(event)
        if not isinstance(payload, Mapping):
            continue
        if event.event_type == "user_input" and event.model_visible:
            key = _host_input_key(payload)
            if key is not None:
                authors.add(key)
        elif event.event_type == "companion_participation" and not event.model_visible:
            if type(payload.get("version")) is int and payload.get("version") == 1 and payload.get("confirmed") is True:
                participants = payload.get("participants")
                if isinstance(participants, list) and len(participants) <= 64:
                    participation.extend(participants)
        elif event.event_type == "assistant_output" and event.model_visible and event.status == "confirmed":
            confirmed = True
        elif event.event_type == "response_decision" and not event.model_visible:
            delivery = payload.get("actual_delivery")
            count = delivery.get("confirmed_deliveries") if isinstance(delivery, Mapping) else None
            if type(count) is int and count > 0:
                confirmed = True
    if not confirmed:
        return frozenset()
    sources = set()
    for item in participation:
        if not isinstance(item, Mapping) or not isinstance(item.get("source_message_ids"), list):
            continue
        subject, speaker = item.get("user_id"), item.get("speaker_id")
        if not isinstance(subject, str) or not isinstance(speaker, str):
            continue
        selected = item["source_message_ids"]
        if selected and all(isinstance(source, str) and (subject, speaker, source) in authors for source in selected):
            sources.update((subject, speaker, source) for source in selected)
    return frozenset(sources)


def attributed_input_owner(
    payload: Mapping[str, object],
    fallback_user_id: str,
    *,
    engaged_inputs: frozenset[tuple[str, str, str]] = frozenset(),
) -> str | None:
    """Legacy turns have one owner; companion inputs have an exact eligible host author."""
    if "host_author" not in payload:
        return fallback_user_id or None
    key = _host_input_key(payload)
    if key is None:
        return None
    author = payload["host_author"]
    directed = author.get("directed") is True and author.get("evidence_eligible") is True
    return key[0] if directed or key in engaged_inputs else None


def eligible_member_inputs(
    events: Sequence[AgentEvent], fallback_user_id: str
) -> list[tuple[Mapping[str, object], str]]:
    """Never let an unattributed sibling become root evidence in a companion turn."""
    parsed = [(event, load_event_payload(event)) for event in events if event.event_type == "user_input"]
    companion = any(isinstance(payload, Mapping) and "host_author" in payload for _, payload in parsed)
    engaged = confirmed_engaged_inputs(events)
    result = []
    for event, payload in parsed:
        if not event.model_visible or not isinstance(payload, Mapping) or (companion and "host_author" not in payload):
            continue
        owner = attributed_input_owner(payload, fallback_user_id, engaged_inputs=engaged)
        if owner is not None:
            result.append((payload, owner))
    return result


def member_input_text(payload: Mapping[str, object]) -> str | None:
    """Use captured own words; older native events retain their structured-text reader."""
    if "host_author" in payload and "own_text" in payload:
        own_text = payload["own_text"]
        return own_text if isinstance(own_text, str) else None
    return _own_input_text(payload)


async def member_input_events(db: AsyncSession, turn_id: int) -> list[AgentEvent]:
    return list(
        (
            await db.scalars(
                select(AgentEvent)
                .where(
                    AgentEvent.turn_id == turn_id,
                    AgentEvent.event_type.in_(
                        ("user_input", "companion_participation", "assistant_output", "response_decision")
                    ),
                )
                .order_by(AgentEvent.sequence)
            )
        ).all()
    )


async def has_member_inputs(
    db: AsyncSession,
    requests: Sequence[tuple[AgentTurn, str, str]],
    *,
    channel_id: str,
    events_by_turn: Mapping[int, Sequence[AgentEvent]] | None = None,
) -> dict[tuple[int, str, str], bool]:
    """Apply the native evidence rules with batched event and alias reads."""
    turns = {turn.id: turn for turn, _, _ in requests}
    if not turns:
        return {}
    grouped: dict[int, list[AgentEvent]] = {turn_id: list((events_by_turn or {}).get(turn_id, ())) for turn_id in turns}
    safe = case((func.json_valid(AgentEvent.payload_json) == 1, AgentEvent.payload_json), else_="{}")
    payload = type_coerce(safe, JSON)
    ids = [turn_id for turn_id in turns if turn_id not in (events_by_turn or {})]
    for offset in range(0, len(ids), 100):
        rows = (
            await db.execute(
                select(
                    AgentEvent.turn_id,
                    AgentEvent.event_type,
                    AgentEvent.model_visible,
                    AgentEvent.status,
                    case(
                        (AgentEvent.event_type.in_(("user_input", "companion_participation")), AgentEvent.payload_json),
                        else_="{}",
                    ),
                    case((AgentEvent.event_type == "response_decision", payload["actual_delivery"])),
                )
                .where(
                    AgentEvent.turn_id.in_(ids[offset : offset + 100]),
                    AgentEvent.event_type.in_(
                        ("user_input", "companion_participation", "assistant_output", "response_decision")
                    ),
                )
                .order_by(AgentEvent.turn_id, AgentEvent.sequence)
            )
        ).all()
        for turn_id, kind, visible, status, raw, delivery in rows:
            if kind == "response_decision":
                raw = json.dumps({"actual_delivery": delivery})
            grouped[turn_id].append(
                AgentEvent(turn_id=turn_id, event_type=kind, model_visible=visible, status=status, payload_json=raw)
            )
    subjects: dict[int, set[str]] = {}
    identifiers = {value for _, user, platform_user in requests for value in (user, platform_user) if value}
    for turn_id, turn in turns.items():
        events = grouped[turn_id]
        if not any(event.event_type == "user_input" for event in events):
            subjects[turn_id] = {turn.user_id} if turn.user_id and turn.trigger_kind == "message" else set()
        else:
            subjects[turn_id] = {
                owner
                for value, owner in eligible_member_inputs(
                    events, turn.user_id if turn.trigger_kind == "message" else ""
                )
                if member_input_text(value) is not None
            }
        identifiers.update(subjects[turn_id])
    # Native identity resolution permits at most sixteen links, including the root.
    aliases: dict[str, str] = {}
    queried: set[str] = set()
    pending = identifiers
    for _ in range(16):
        unknown = pending - queried
        if not unknown:
            break
        queried.update(unknown)
        rows = []
        ordered = sorted(unknown)
        for offset in range(0, len(ordered), 100):
            rows.extend(
                (
                    await db.execute(
                        select(RelationshipIdentity.source_user_id, RelationshipIdentity.target_user_id).where(
                            RelationshipIdentity.channel_id == channel_id,
                            RelationshipIdentity.source_user_id.in_(ordered[offset : offset + 100]),
                        )
                    )
                ).all()
            )
        aliases.update(rows)
        pending = {target for _, target in rows}
    canonical: dict[str, str] = {}
    for value in identifiers:
        current, seen = value, set()
        while current not in seen and len(seen) < 16:
            seen.add(current)
            if current not in aliases:
                canonical[value] = current
                break
            current = aliases[current]
        else:
            raise ValueError("Relationship identity mapping contains a cycle or excessive depth")
    result = {}
    for turn, user, platform_user in requests:
        owners = {canonical[value] for value in (user, platform_user) if value}
        result[(turn.id, user, platform_user)] = any(canonical[value] in owners for value in subjects[turn.id])
    return result


async def has_member_input(
    db: AsyncSession,
    turn: AgentTurn,
    *,
    user_id: str,
    platform_user_id: str,
    channel_id: str,
) -> bool:
    result = await has_member_inputs(db, [(turn, user_id, platform_user_id)], channel_id=channel_id)
    return result[(turn.id, user_id, platform_user_id)]
