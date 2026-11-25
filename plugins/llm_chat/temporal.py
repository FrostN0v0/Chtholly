"""Trusted clocks and bounded, per-message source chronology (never action authority)."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from zoneinfo import ZoneInfo

from sqlalchemy import JSON, case, func, select, literal, type_coerce
from sqlalchemy.orm import load_only

_POLICY_ZONE = ZoneInfo("Asia/Shanghai")
_MAX_SOURCES_PER_TURN = 64


def utc_iso(value: object, *, naive_utc: bool = False) -> str | None:
    """Normalize trusted timestamps; never guess a timezone for external naive values."""
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
    if not isinstance(value, datetime):
        return None
    if value.tzinfo is None:
        if not naive_utc:
            return None
        value = value.replace(tzinfo=UTC)
    return value.astimezone(UTC).isoformat()


def clock_context(now: datetime | None = None) -> dict[str, object]:
    current = now if now is not None else datetime.now(UTC)
    if current.tzinfo is None or current.utcoffset() is None:
        raise ValueError("The current clock requires an aware datetime")
    current = current.astimezone(UTC)
    return {
        "now_utc": current.isoformat(),
        "policy_timezone": "Asia/Shanghai",
        "policy_local_time": current.astimezone(_POLICY_ZONE).isoformat(),
        "member_timezone": None,
    }


def input_time_context(session: object, *, observed_at: datetime | None = None) -> dict[str, object]:
    """Capture host metadata, separately from any timestamp typed inside message text."""
    event = getattr(session, "event", None)
    event_at = utc_iso(getattr(event, "timestamp", None))
    return {
        "event_at": event_at,
        "observed_at": utc_iso(observed_at or datetime.now(UTC), naive_utc=True),
        "timestamp_source": "native_event_timestamp" if event_at else "host_observation",
    }


def model_time_evidence(source: Mapping[str, object]) -> dict[str, object]:
    """Expose chronology and an opaque source anchor, never host identity or audit bindings."""
    return {key: source.get(key) for key in (
        "source_ref", "event_at", "observed_at", "applied_at", "timestamp_source",
    )}


async def turn_time_evidence(db, turn_ids: Sequence[int]) -> dict[int, list[dict[str, object]]]:
    """Read exact input-version associations, without reading message bodies or granting access.

    Stored journal creation dates historically defaulted to observation time, so
    they are not proof of an original event date. Only explicit native metadata
    supplies event_at. Identity and version bindings are host-only; model consumers
    must use model_time_evidence after enforcing their own scope/author rules.
    """
    from .canonical_identity import resolve_canonical_owners
    from .conversation_journal.models import JournalMessage, JournalMessageVersion, JournalTurnSource
    from .models import AgentEvent, AgentTurn, ChatScope, ContextSession

    identifiers = list(dict.fromkeys(value for value in turn_ids if type(value) is int and value > 0))
    result: dict[int, list[dict[str, object]]] = {value: [] for value in identifiers}
    for offset in range(0, len(identifiers), 64):
        chunk = identifiers[offset : offset + 64]
        ranked = select(
            AgentEvent.id.label("id"),
            JournalTurnSource.id.label("source_id"),
            func.row_number().over(
                partition_by=AgentEvent.turn_id, order_by=(AgentEvent.sequence, JournalTurnSource.id)
            ).label("position"),
        ).select_from(AgentEvent).outerjoin(
            JournalTurnSource,
            (JournalTurnSource.event_id == AgentEvent.id) & (JournalTurnSource.turn_id == AgentEvent.turn_id)
            & (JournalTurnSource.relation == "input"),
        ).where(
            AgentEvent.turn_id.in_(chunk), AgentEvent.event_type == "user_input", AgentEvent.model_visible.is_(True),
        ).subquery()
        raw = case((func.json_valid(AgentEvent.payload_json) == 1, AgentEvent.payload_json), else_=literal("{}"))
        payload = type_coerce(raw, JSON)
        rows = (await db.execute(
            select(
                AgentEvent, AgentTurn, ChatScope.channel_id, JournalMessage, JournalMessageVersion,
                payload["host_author"], payload["source_time"],
                payload["received_at"].as_string(), payload["applied_at"].as_string(),
                func.json_type(raw, "$.host_author"),
            )
            .select_from(AgentEvent)
            .join(ranked, ranked.c.id == AgentEvent.id)
            .join(AgentTurn, AgentTurn.id == AgentEvent.turn_id)
            .join(ContextSession, ContextSession.id == AgentTurn.session_id)
            .join(ChatScope, ChatScope.id == ContextSession.scope_id)
            .outerjoin(JournalTurnSource, JournalTurnSource.id == ranked.c.source_id)
            .outerjoin(JournalMessage, (JournalMessage.id == JournalTurnSource.message_id)
                       & (JournalMessage.scope_id == ChatScope.id))
            .outerjoin(JournalMessageVersion, (JournalMessageVersion.id == JournalTurnSource.version_id)
                       & (JournalMessageVersion.message_id == JournalMessage.id))
            .where(ranked.c.position <= _MAX_SOURCES_PER_TURN)
            .options(
                load_only(AgentEvent.id, AgentEvent.event_ref, AgentEvent.created_at),
                load_only(AgentTurn.id, AgentTurn.user_id, AgentTurn.trigger_kind, AgentTurn.created_at),
                load_only(JournalMessage.id, JournalMessage.message_ref, JournalMessage.native_message_id),
                load_only(JournalMessageVersion.id, JournalMessageVersion.version,
                          JournalMessageVersion.fingerprint, JournalMessageVersion.observed_at),
            )
            .order_by(AgentTurn.id, AgentEvent.sequence, JournalTurnSource.id)
        )).all()
        owners: dict[str, set[str]] = {}
        parsed = []
        for event, turn, channel, message, version, host, timing, received, applied, host_type in rows:
            payload = {"source_time": timing, "received_at": received, "applied_at": applied}
            if host_type is not None:
                payload["host_author"] = host
            author = host.get("user_id") if (
                isinstance(host, Mapping) and type(host.get("version")) is int and host.get("version") == 1
            ) else (turn.user_id if turn.trigger_kind == "message" and host_type is None else None)
            author = author if isinstance(author, str) and author else None
            if author:
                owners.setdefault(channel, set()).add(author)
            parsed.append((event, turn, channel, message, version, payload, author))
        canonical = {channel: await resolve_canonical_owners(db, values, channel) for channel, values in owners.items()}
        seen: set[tuple[int, str]] = set()
        for event, turn, channel, message, version, payload, author in parsed:
            timing = payload.get("source_time")
            timing = timing if isinstance(timing, Mapping) else {}
            event_at = utc_iso(timing.get("event_at"))
            observed = utc_iso(timing.get("observed_at")) or utc_iso(payload.get("received_at"), naive_utc=True)
            if observed is None and version is not None:
                observed = utc_iso(version.observed_at, naive_utc=True)
            source_ref = (f"{message.message_ref}:v{version.version}" if version is not None else message.message_ref
                          ) if message is not None else event.event_ref
            key = (turn.id, source_ref)
            if key in seen:
                continue
            seen.add(key)
            host = payload.get("host_author")
            source_message_id = message.native_message_id if message is not None else (
                host.get("source_message_id", "") if isinstance(host, Mapping) else ""
            )
            result[turn.id].append({
                "author_id": canonical.get(channel, {}).get(author, author),
                "source_ref": source_ref,
                "source_fingerprint": version.fingerprint if version is not None else None,
                "event_ref": event.event_ref,
                "source_message_id": source_message_id,
                "event_at": event_at,
                "observed_at": observed,
                "applied_at": utc_iso(payload.get("applied_at"), naive_utc=True)
                or utc_iso(event.created_at, naive_utc=True),
                "timestamp_source": "native_event_timestamp" if event_at else (
                    "journal_version_observation" if version is not None else "host_observation" if observed else "unknown"
                ),
                "turn_created_at": utc_iso(turn.created_at, naive_utc=True),
            })
    return result
