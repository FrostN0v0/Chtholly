"""Authenticated administration service for AgentEvent sessions and context inspection."""

from __future__ import annotations

import json
import base64
from hashlib import sha256
from pathlib import Path
import binascii
from datetime import datetime
from collections import OrderedDict
from dataclasses import field, dataclass

from sqlalchemy import JSON, case, func, select, type_coerce
from sqlalchemy.orm import defer
from entari_plugin_database import get_session
from entari_plugin_llm.config import get_model_config

from . import channel_turns
from .config import LLMChatConfig
from .models import (
    AgentTurn,
    ChatScope,
    AgentEvent,
    ContextSession,
    RelationshipEvidence,
    ScopePersonaSelection,
    SessionPersonaSnapshot,
)
from .companion import store as companion_store
from .questions import store as question_store
from .personality import session_persona, persona_scope_lock, resolve_scope_persona, remember_session_persona
from .agent_events import load_event_payload, select_payload_path
from .context_builder import build_baseline_fingerprint
from .session_handoff import generate_session_handoff
from .session_manager import (
    pin_event,
    unpin_event,
    create_session,
    get_scope_by_ref,
    rollover_session,
    clean_channel_name,
    load_scope_anchors,
    seal_scope_sessions,
)
from .activity_changes import activity_revisions
from .agent_event_view import serialize_event_view, project_relationship_views
from .core.personality import ResolvedPersona, resolve_persona
from .session_activity import conversation_activity
from .agent_attachments import (
    is_agent_attachment,
    resolve_agent_attachment,
    event_attachment_metadata,
)
from .companion.context import mode_baseline
from .companion.evidence import has_member_inputs
from .session_inspection import (
    turn_events,
    session_usage,
    project_context,
    project_outputs,
    summarize_usage,
    project_tool_calls,
    project_model_calls,
    project_turn_timing,
    turn_list_summaries,
    summarize_turn_events,
    session_context_summary,
)
from .conversation_journal import store as journal_store
from .message_images.runtime import MessageImageReader
from .relationships.identity import resolve_relationship_owner
from .companion_admin_queries import companion_reviews, companion_review_detail
from .companion_admin_overview import companion_overview
from .companion_admin_projection import CompanionAdminError, project_companion
from .session_activity_companion import review_activity_sources_many


class AgentAdminError(ValueError):
    def __init__(self, message: str, *, code: str = "invalid_request", status: int = 400):
        super().__init__(message)
        self.code = code
        self.status = status


@dataclass(frozen=True, slots=True)
class AgentAttachment:
    path: Path
    mime: str


@dataclass(slots=True)
class AgentAdminService:
    config: LLMChatConfig
    tool_schemas: list[dict[str, str]]
    attachment_root: Path | None = None
    message_images: MessageImageReader | None = None
    _payload_cache: OrderedDict = field(default_factory=OrderedDict, init=False, repr=False)
    _closed: bool = field(default=False, init=False, repr=False)

    @staticmethod
    def _nav_cursor(kind: str, owner: str, position: list[object]) -> str:
        raw = json.dumps([1, kind, owner, position], separators=(",", ":")).encode()
        return base64.urlsafe_b64encode(raw).decode().rstrip("=")

    @staticmethod
    def _nav_position(cursor: str, kind: str, owner: str) -> list[object] | None:
        if not cursor:
            return None
        try:
            value = json.loads(
                base64.b64decode(cursor.encode("ascii") + b"=" * (-len(cursor) % 4), altchars=b"-_", validate=True)
            )
            if not isinstance(value, list) or len(value) != 4 or value[:3] != [1, kind, owner]:
                raise ValueError
            position = value[3]
            if not isinstance(position, list) or len(position) != 2 or type(position[1]) is not int:
                raise ValueError
            return position
        except (ValueError, TypeError, UnicodeError, binascii.Error):
            raise AgentAdminError("Invalid navigation cursor", code="invalid_cursor") from None

    async def _baseline(self, scope: ChatScope, persona: ResolvedPersona):
        model_name = get_model_config(self.config.model, scope.channel_id).name
        baseline = build_baseline_fingerprint(
            model_name=model_name,
            persona=persona.baseline_text,
            tool_schemas=self.tool_schemas,
        )
        mode = await companion_store.get_mode(scope.id, session_factory=get_session)
        return mode_baseline(baseline, mode.mode)

    async def list_scopes(self, limit: int = 40, *, cursor: str = "") -> dict[str, object]:
        maximum = max(1, min(100, limit))
        position = self._nav_position(cursor, "scopes", "")
        statement = select(ChatScope, ScopePersonaSelection.persona_key).outerjoin(
            ScopePersonaSelection, ScopePersonaSelection.scope_id == ChatScope.id
        )
        if position:
            try:
                stamp = datetime.fromisoformat(position[0])
            except (ValueError, TypeError):
                raise AgentAdminError("Invalid navigation cursor", code="invalid_cursor") from None
            statement = statement.where(
                (ChatScope.updated_at < stamp) | ((ChatScope.updated_at == stamp) & (ChatScope.id < position[1]))
            )
        async with get_session() as db:
            rows = (
                await db.execute(
                    statement.order_by(ChatScope.updated_at.desc(), ChatScope.id.desc()).limit(maximum + 1)
                )
            ).all()
        items = []
        for scope, key in rows[:maximum]:
            persona = resolve_persona(self.config, key if key in self.config.personas else None)
            items.append(
                {
                    "scope_ref": scope.scope_ref,
                    "platform": scope.platform,
                    "account_id": scope.account_id,
                    "guild_id": scope.guild_id,
                    "channel_id": scope.channel_id,
                    "display_name": scope.display_name,
                    "channel_name": self._channel_name(scope),
                    "persona": self._persona_summary(persona),
                    "created_at": scope.created_at.isoformat(),
                    "updated_at": scope.updated_at.isoformat(),
                }
            )
        boundary = rows[maximum - 1][0] if len(rows) > maximum else None
        return {
            "items": items,
            "next_cursor": self._nav_cursor("scopes", "", [boundary.updated_at.isoformat(), boundary.id])
            if boundary
            else None,
        }

    async def list_sessions(
        self, scope_ref: str, limit: int = 40, *, purpose: str = "", cursor: str = ""
    ) -> dict[str, object]:
        if purpose and purpose not in {"chat", "reminder", "companion", "companion_reflection"}:
            raise AgentAdminError("Unknown context session purpose", code="invalid_purpose")
        scope = await self._scope(scope_ref)
        owner = f"{scope.scope_ref}:{purpose}"
        position = self._nav_position(cursor, "sessions", owner)
        payload = type_coerce(
            case(
                (func.json_valid(SessionPersonaSnapshot.snapshot_json) == 1, SessionPersonaSnapshot.snapshot_json),
                else_="{}",
            ),
            JSON,
        )
        statement = (
            select(
                ContextSession,
                payload["key"].as_string(),
                payload["name"].as_string(),
                func.substr(payload["appearance"].as_string(), 1, 1200),
                func.length(payload["reference_image"].as_string()) > 0,
            )
            .outerjoin(SessionPersonaSnapshot, SessionPersonaSnapshot.session_id == ContextSession.id)
            .where(ContextSession.scope_id == scope.id)
            .options(defer(ContextSession.handoff_json))
        )
        if purpose:
            statement = statement.where(ContextSession.purpose == purpose)
            if purpose == "chat":
                statement = statement.where(ContextSession.reminder_task_ref == "")
        if position:
            if type(position[0]) is not int:
                raise AgentAdminError("Invalid navigation cursor", code="invalid_cursor")
            statement = statement.where(ContextSession.sequence < position[0])
        maximum = max(1, min(100, limit))
        async with get_session() as db:
            rows = (await db.execute(statement.order_by(ContextSession.sequence.desc()).limit(maximum + 1))).all()
        items = [
            {
                **self._serialize_session(item),
                "persona": {"key": key, "name": name, "appearance": appearance, "has_reference_image": bool(image)}
                if key is not None
                else None,
            }
            for item, key, name, appearance, image in rows[:maximum]
        ]
        boundary = rows[maximum - 1][0] if len(rows) > maximum else None
        return {
            "items": items,
            "next_cursor": self._nav_cursor("sessions", owner, [boundary.sequence, boundary.id]) if boundary else None,
        }

    async def companion_overview(self, scope_ref: str) -> dict[str, object]:
        try:
            return await companion_overview(self.config, scope_ref, session_factory=get_session)
        except CompanionAdminError as exc:
            raise AgentAdminError(str(exc), code=exc.code, status=exc.status) from exc

    async def companion_reviews(
        self, scope_ref: str, *, limit: int = 30, cursor: str = "", persona_key: str = "", status: str = ""
    ) -> dict[str, object]:
        try:
            page = await companion_reviews(
                scope_ref,
                limit=limit,
                cursor=cursor,
                persona_key=persona_key,
                status=status,
                session_factory=get_session,
            )
            scope = await self._scope(scope_ref)
            async with get_session() as db:
                event_max, turn_max = (
                    await db.execute(
                        select(
                            select(func.coalesce(func.max(AgentEvent.id), 0)).scalar_subquery(),
                            select(func.coalesce(func.max(AgentTurn.id), 0)).scalar_subquery(),
                        )
                    )
                ).one()
                associations = await review_activity_sources_many(
                    db, scope.id, [item["review_ref"] for item in page["items"]], event_max=event_max, turn_max=turn_max
                )
                for item in page["items"]:
                    refs = associations[item["review_ref"]]
                    item["activity_session_refs"] = refs
                    item["activity_association"] = "assigned" if refs else "unassigned"
            return page
        except CompanionAdminError as exc:
            raise AgentAdminError(str(exc), code=exc.code, status=exc.status) from exc

    async def companion_review_detail(
        self, scope_ref: str, review_ref: str, *, preloaded_events: list[AgentEvent] | None = None
    ) -> dict[str, object]:
        try:
            return await companion_review_detail(
                scope_ref, review_ref, session_factory=get_session, preloaded_events=preloaded_events
            )
        except CompanionAdminError as exc:
            raise AgentAdminError(str(exc), code=exc.code, status=exc.status) from exc

    async def session_detail(self, session_ref: str) -> dict[str, object]:
        context_session = await self._session(session_ref)
        scope = await self._scope_id(context_session.scope_id)
        anchors = await load_scope_anchors(scope.id)
        return {
            **await self._session_summary(context_session),
            "usage": await session_usage(context_session.id),
            "context": await session_context_summary(context_session.id),
            "scope": {
                "scope_ref": scope.scope_ref,
                "platform": scope.platform,
                "channel_id": scope.channel_id,
                "display_name": scope.display_name,
                "channel_name": self._channel_name(scope),
                "persona": self._persona_summary(await resolve_scope_persona(self.config, scope.id)),
            },
            "handoff": self._json_object(context_session.handoff_json),
            "anchors": [
                {
                    "event_ref": event.event_ref,
                    "label": anchor.label,
                    "created_by_user_id": anchor.created_by_user_id,
                    "created_at": anchor.created_at.isoformat(),
                }
                for anchor, event in anchors
            ],
        }

    async def list_turns(self, session_ref: str, limit: int = 200) -> list[dict[str, object]]:
        context_session = await self._session(session_ref)
        async with get_session() as db:
            turns = list(
                (
                    await db.execute(
                        select(AgentTurn)
                        .options(defer(AgentTurn.final_text))
                        .where(AgentTurn.session_id == context_session.id)
                        .order_by(AgentTurn.sequence.desc())
                        .limit(max(1, min(100, limit)))
                    )
                )
                .scalars()
                .all()
            )
        turns.reverse()
        summaries = await turn_list_summaries(turns)
        affect = await self._turn_relationship_summaries(turns)
        return [
            {**self._serialize_turn(turn), "purpose": context_session.purpose, **summaries[turn.id], **affect[turn.id]}
            for turn in turns
        ]

    async def list_activity(
        self, session_ref: str, *, limit: int = 50, cursor: str = "", after: str = ""
    ) -> dict[str, object]:
        context_session = await self._session(session_ref)
        try:
            page = await conversation_activity(
                context_session, limit=limit, cursor=cursor, after=after, session_factory=get_session
            )
        except CompanionAdminError as exc:
            raise AgentAdminError(str(exc), code=exc.code, status=exc.status) from exc
        natives = page.pop("_turns")
        turns = [turn for turn, _ in natives.values()]
        summaries = await turn_list_summaries(turns)
        affect = await self._turn_relationship_summaries(turns)
        message_refs = await journal_store.messages_for_turns(
            context_session, [turn.turn_ref for turn in turns], session_factory=get_session
        )
        message_coverage = await journal_store.message_directions_for_turns(
            context_session, [turn.turn_ref for turn in turns], session_factory=get_session
        )
        for item in page["items"]:
            turn_id = item.pop("_turn_id", None)
            if turn_id is not None:
                turn, session = natives[turn_id]
                coverage = message_coverage.get(turn.turn_ref, {})
                directions = {
                    "incoming": coverage.get("incoming") is True,
                    "outgoing": coverage.get("outgoing") is True,
                }
                item["turn"] = {
                    **self._serialize_turn(turn),
                    "purpose": session.purpose,
                    **summaries[turn.id],
                    **affect[turn.id],
                    "message_directions_in_timeline": directions,
                    "message_event_refs": {
                        "incoming": coverage.get("incoming_event_refs", []),
                        "outgoing": coverage.get("outgoing_event_refs", []),
                    },
                    "message_refs": message_refs.get(turn.turn_ref, []),
                    "recording_status": "native_messages"
                    if all(directions.values())
                    else "partial_native_messages"
                    if message_refs.get(turn.turn_ref)
                    else "legacy_turn_only",
                }
        return page

    async def list_events(self, turn_ref: str) -> list[dict[str, object]]:
        return (await self.turn_bundle(turn_ref))["events"]

    async def turn_inspection(self, turn_ref: str) -> dict[str, object]:
        return (await self.turn_bundle(turn_ref))["inspection"]

    async def turn_bundle(self, turn_ref: str) -> dict[str, object]:
        turn = await self._turn(turn_ref)
        events = await turn_events(turn.id)
        inspection = await self._inspect_turn(turn, events)
        digest = sha256()
        digest.update(json.dumps(self._serialize_turn(turn, full=True), sort_keys=True, default=str).encode())
        digest.update(
            json.dumps(
                {key: inspection["turn"][key] for key in ("message_directions_in_timeline", "message_event_refs")},
                sort_keys=True,
            ).encode()
        )
        for event in events:
            digest.update(f"{event.event_ref}:{event.status}:{event.effect}:{event.duration_ms}:".encode())
            digest.update(event.payload_json.encode())
        return {
            "inspection": inspection,
            "events": [self._serialize_event(event) for event in events],
            "revision": digest.hexdigest(),
        }

    async def _inspect_turn(self, turn: AgentTurn, events: list[AgentEvent]) -> dict[str, object]:
        context_session = await self._session_id(turn.session_id)
        coverage = (
            await journal_store.message_directions_for_turns(
                context_session, [turn.turn_ref], session_factory=get_session
            )
        ).get(turn.turn_ref, {})
        relationship = project_relationship_views(events)
        persona = await self._historical_persona(turn.session_id)
        companion = project_companion(events)
        companion["review"] = await self._turn_companion_review(turn, context_session, events, persona)
        return {
            "turn": {
                **self._serialize_turn(turn, full=True),
                "purpose": context_session.purpose,
                **summarize_turn_events(events),
                **project_turn_timing(turn, events),
                "message_directions_in_timeline": {
                    "incoming": coverage.get("incoming") is True,
                    "outgoing": coverage.get("outgoing") is True,
                },
                "message_event_refs": {
                    "incoming": coverage.get("incoming_event_refs", []),
                    "outgoing": coverage.get("outgoing_event_refs", []),
                },
            },
            "persona": persona,
            "usage": summarize_usage(events),
            "context": project_context(events),
            "model_calls": project_model_calls(events, turn_status=turn.status),
            "tool_calls": project_tool_calls(events, turn_status=turn.status),
            "outputs": project_outputs(events),
            **relationship,
            "companion": companion,
            "evidence_turns": await self._relationship_evidence_turns(turn, relationship, events=events),
        }

    async def message_detail(self, session_ref: str, message_ref: str) -> dict[str, object]:
        source = await self._session(session_ref)
        try:
            return await journal_store.message_detail(source, message_ref, session_factory=get_session)
        except CompanionAdminError as exc:
            raise AgentAdminError(str(exc), code=exc.code, status=exc.status) from exc

    async def question_detail(self, session_ref: str, question_ref: str) -> dict[str, object]:
        source = await self._session(session_ref)
        try:
            item = await question_store.question_detail(source, question_ref, session_factory=get_session)
        except CompanionAdminError as exc:
            raise AgentAdminError(str(exc), code=exc.code, status=exc.status) from exc
        if item is None:
            raise AgentAdminError("Question not found", code="question_not_found", status=404)
        return item

    async def read_message_image(
        self, scope_ref: str, message_ref: str, index: int, revision: int
    ) -> tuple[bytes, str]:
        scope = await self._scope(scope_ref)
        if self._closed:
            raise AgentAdminError("Message image unavailable", code="attachment_not_found", status=404)
        if self.message_images is None:
            self.message_images = MessageImageReader(session_factory=get_session)
        result = await self.message_images.read(scope.id, message_ref, index, revision)
        if result is None:
            raise AgentAdminError("Message image unavailable", code="attachment_not_found", status=404)
        return result

    async def aclose(self) -> None:
        self._closed = True
        if self.message_images is not None:
            await self.message_images.aclose()

    async def _turn_companion_review(
        self,
        turn: AgentTurn,
        context_session: ContextSession,
        events: list[AgentEvent],
        persona: dict[str, object] | None,
    ) -> dict[str, object] | None:
        """Attach only a uniquely owned historical review, never current companion state."""
        if context_session.purpose != "companion_reflection" or turn.trigger_kind != "reflection":
            return None
        starts = [
            event
            for event in events
            if event.event_type == "companion_reflection" and event.status == "started" and not event.model_visible
        ]
        if len(starts) != 1:
            return None
        review_ref = load_event_payload(starts[0]).get("lease_token")
        persona_key = persona.get("key") if persona else None
        if not isinstance(review_ref, str) or not 1 <= len(review_ref) <= 200:
            return None
        if not isinstance(persona_key, str) or not persona_key:
            return None
        scope = await self._scope_id(context_session.scope_id)
        try:
            detail = await self.companion_review_detail(scope.scope_ref, review_ref, preloaded_events=events)
        except AgentAdminError as exc:
            if exc.status == 404:
                return None
            raise
        native = detail.get("native_turn")
        if (
            detail.get("review_ref") != review_ref
            or detail.get("persona_key") != persona_key
            or not isinstance(native, dict)
            or native.get("turn_ref") != turn.turn_ref
            or native.get("session_ref") != context_session.session_ref
        ):
            return None
        return detail

    @staticmethod
    async def _turn_relationship_summaries(turns: list[AgentTurn]) -> dict[int, dict[str, object]]:
        """Fetch bounded affect records without loading context or persona memory payloads."""
        grouped: dict[int, list[AgentEvent]] = {turn.id: [] for turn in turns}
        if not grouped:
            return {}
        payload = type_coerce(AgentEvent.payload_json, JSON)
        async with get_session() as db:
            rows = (
                await db.execute(
                    select(
                        AgentEvent.turn_id,
                        AgentEvent.event_ref,
                        AgentEvent.event_type,
                        AgentEvent.status,
                        payload["relationship"],
                        case((AgentEvent.event_type != "persona_state", AgentEvent.payload_json)),
                    )
                    .where(
                        AgentEvent.turn_id.in_(grouped),
                        AgentEvent.event_type.in_(
                            ("persona_state", "relationship_evaluation", "response_decision", "engagement_decision")
                        ),
                    )
                    .order_by(AgentEvent.turn_id.asc(), AgentEvent.sequence.asc())
                )
            ).all()
        for turn_id, event_ref, event_type, status, relationship, raw in rows:
            grouped[turn_id].append(
                AgentEvent(
                    turn_id=turn_id,
                    event_ref=event_ref,
                    event_type=event_type,
                    status=status,
                    payload_json=json.dumps({"relationship": relationship}) if event_type == "persona_state" else raw,
                )
            )
        return {turn_id: project_relationship_views(events, compact=True) for turn_id, events in grouped.items()}

    async def _relationship_evidence_turns(
        self, turn: AgentTurn, views: dict[str, object], *, events: list[AgentEvent]
    ) -> list[dict[str, object]]:
        """Resolve each evaluation's references only within its own member and scope."""
        context_session = await self._session_id(turn.session_id)
        plural = views.get("relationship_evaluations")
        evaluations = plural if isinstance(plural, list) else [views.get("relationship_evaluation")]
        async with get_session() as db:
            scope = await db.get(ChatScope, context_session.scope_id)
            if scope is None:
                raise AgentAdminError("Scope not found", code="not_found", status=404)
            requested: dict[int, set[str]] = {}

            async def collect(owner_id: str, ids: object) -> None:
                owner = await resolve_relationship_owner(db, owner_id, scope.channel_id)
                if isinstance(ids, list):
                    for value in ids:
                        if isinstance(value, int) and not isinstance(value, bool) and value > 0:
                            requested.setdefault(value, set()).add(owner)

            async def snapshot_refs(owner_id: str, snapshot: object) -> None:
                if isinstance(snapshot, dict) and isinstance(snapshot.get("emotions"), list):
                    for emotion in snapshot["emotions"]:
                        if isinstance(emotion, dict):
                            await collect(owner_id, emotion.get("evidence_turn_ids"))

            await snapshot_refs(turn.user_id, views.get("relationship"))
            for evaluation in evaluations:
                if not isinstance(evaluation, dict):
                    continue
                owner = evaluation.get("owner_user_id", turn.user_id)
                if not isinstance(owner, str) or not owner:
                    continue
                await collect(owner, evaluation.get("evidence_turn_ids"))
                await snapshot_refs(owner, evaluation.get("before"))
                await snapshot_refs(owner, evaluation.get("after"))
            if not requested:
                return []
            rows = (
                await db.execute(
                    select(
                        AgentTurn,
                        ContextSession.session_ref,
                        RelationshipEvidence.user_id,
                        RelationshipEvidence.subject_user_id,
                    )
                    .options(defer(AgentTurn.final_text))
                    .join(ContextSession, AgentTurn.session_id == ContextSession.id)
                    .join(RelationshipEvidence, RelationshipEvidence.turn_id == AgentTurn.id)
                    .where(
                        AgentTurn.id.in_(requested),
                        ContextSession.scope_id == context_session.scope_id,
                        RelationshipEvidence.user_id.in_(set().union(*requested.values())),
                        RelationshipEvidence.channel_id == scope.channel_id,
                    )
                )
            ).all()
            links = []
            authorized = await has_member_inputs(
                db,
                [(source, subject, subject) for source, _, _, subject in rows],
                channel_id=scope.channel_id,
                events_by_turn={turn.id: events},
            )
            for source, session_ref, owner, subject in rows:
                if owner not in requested[source.id] or not authorized.get((source.id, subject, subject), False):
                    continue
                links.append(
                    {
                        "turn_id": source.id,
                        "turn_ref": source.turn_ref,
                        "sequence": source.sequence,
                        "session_ref": session_ref,
                        **({"owner_user_id": owner, "subject_user_id": subject} if isinstance(plural, list) else {}),
                    }
                )
            return links

    async def read_event_payload(
        self,
        event_ref: str,
        *,
        path: str = "",
        offset: int = 0,
        limit: int = 16000,
        digest: str = "",
    ) -> dict[str, object]:
        # Check lightweight durable revisions, not the provider payload, on every chunk.
        async with get_session() as db:
            metadata = (
                await db.execute(
                    select(
                        ContextSession, AgentTurn.turn_ref, AgentEvent.status, AgentEvent.effect, AgentEvent.duration_ms
                    )
                    .select_from(AgentEvent)
                    .join(AgentTurn, AgentTurn.id == AgentEvent.turn_id)
                    .join(ContextSession, ContextSession.id == AgentTurn.session_id)
                    .where(AgentEvent.event_ref == event_ref)
                )
            ).one_or_none()
        if metadata is None:
            raise AgentAdminError("Unknown event_ref", code="event_not_found", status=404)
        source, turn_ref, status, effect, duration = metadata
        revisions = await activity_revisions(source, refs={"turn": [turn_ref]}, session_factory=get_session)
        revision = (revisions.get(("turn", turn_ref), 0), status, effect, duration)
        key = (event_ref, path)
        cached = self._payload_cache.get(key)
        if cached is None or cached[0] != revision:
            event = await self._event(event_ref)
            payload: object = load_event_payload(event)
            if path:
                try:
                    payload = select_payload_path(payload, path)
                except KeyError as exc:
                    raise AgentAdminError("Unknown event payload path", code="unknown_path", status=404) from exc
            serialized = (
                payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
            )
            content_digest = sha256((event_ref + "\0" + path + "\0" + serialized).encode()).hexdigest()
            cached = (
                revision,
                serialized,
                (payload,) if not isinstance(payload, str) and len(serialized) <= 100_000 else None,
                content_digest,
            )
            self._payload_cache[key] = cached
            # Retain one large active snapshot, but never multiply large snapshots in the LRU.
            while len(self._payload_cache) > 1 and (
                len(self._payload_cache) > 16 or sum(len(item[1]) for item in self._payload_cache.values()) > 8_000_000
            ):
                self._payload_cache.popitem(last=False)
        self._payload_cache.move_to_end(key)
        _, serialized, payload, content_digest = cached
        if digest and digest != content_digest:
            raise AgentAdminError(
                "Event payload changed; restart from offset zero", code="payload_revision_changed", status=409
            )
        maximum = max(256, min(100_000, limit))
        start = min(len(serialized), max(0, offset))
        end = min(len(serialized), start + maximum)
        whole_json = payload is not None and start == 0 and len(serialized) <= maximum
        return {
            "event_ref": event_ref,
            "path": path,
            "digest": content_digest,
            "revision": revision[0],
            "data": payload[0] if whole_json else serialized[start:end],
            "format": "json" if whole_json else "text",
            "offset": start,
            "next_offset": end if end < len(serialized) else None,
            "total_chars": len(serialized),
        }

    async def read_event_attachment(self, event_ref: str, attachment_ref: str) -> AgentAttachment:
        """Resolve one private image only when the event payload authorizes it."""

        event = await self._event(event_ref)
        payload = load_event_payload(event)
        for raw in event_attachment_metadata(payload):
            if raw.get("attachment_ref") != attachment_ref:
                continue
            mime = raw.get("mime")
            if not is_agent_attachment(attachment_ref, mime):
                break
            try:
                path = resolve_agent_attachment(
                    attachment_ref,
                    str(mime),
                    root=self.attachment_root,
                )
            except ValueError:
                break
            if path.is_file():
                return AgentAttachment(path=path, mime=str(mime))
            break
        raise AgentAdminError("Event image attachment is unavailable", code="attachment_not_found", status=404)

    async def context_inspector(self, turn_ref: str) -> dict[str, object]:
        bundle = await self.turn_bundle(turn_ref)
        turn = await self._turn(turn_ref)
        context = bundle["inspection"]["context"]
        context_session = await self._session_id(turn.session_id)
        return {
            "turn_ref": turn.turn_ref,
            "session_ref": context_session.session_ref,
            "baseline": {
                "model": context_session.model_name,
                "persona_hash": context_session.persona_hash,
                "system_version": context_session.system_version,
                "tool_schema_hash": context_session.tool_schema_hash,
                "policy_version": context_session.policy_version,
            },
            **context,
            "current_limits": {
                "max_input_tokens": self.config.max_input_tokens,
                "output_reserve_tokens": self.config.output_reserve_tokens,
                "rollover_ratio": self.config.context_rollover_ratio,
                "minimum_recent_turns": self.config.context_min_recent_turns,
                "inline_event_chars": self.config.context_inline_event_chars,
            },
        }

    async def rollover(self, scope_ref: str, session_ref: str, *, carry_handoff: bool) -> dict[str, object]:
        scope = await self._scope(scope_ref)
        async with persona_scope_lock(scope.id):
            context_session = await self._session(session_ref)
            if context_session.scope_id != scope.id:
                raise AgentAdminError("Session does not belong to scope", code="scope_mismatch", status=409)
            if context_session.purpose != "chat":
                raise AgentAdminError("Internal sessions are read-only", code="unsupported_purpose", status=409)
            if context_session.status != "active":
                raise AgentAdminError("Only the active session can be rolled over", code="not_active", status=409)
            persona = await resolve_scope_persona(self.config, scope.id)
            handoff = "{}"
            reason = "webui_new"
            if carry_handoff:
                reason = "webui_rollover"
                handoff = await generate_session_handoff(
                    context_session,
                    scope=scope,
                    model_name=self.config.model,
                    timeout=self.config.session_handoff_timeout,
                    source_max_chars=self.config.session_handoff_source_max_chars,
                    output_max_chars=self.config.session_handoff_max_chars,
                )
            created = await rollover_session(
                scope,
                context_session,
                await self._baseline(scope, persona),
                reason=reason,
                handoff_json=handoff,
                carry_handoff=carry_handoff,
            )
            if not carry_handoff:
                await question_store.cancel_questions(scope_id=scope.id, reason="reset", session_factory=get_session)
            await remember_session_persona(created.id, persona)
        if not carry_handoff:
            await channel_turns.cancel_resumed_participant_turns(scope.id)
        return await self._session_summary(created)

    async def hard_reset(self, scope_ref: str) -> dict[str, object]:
        scope = await self._scope(scope_ref)
        async with persona_scope_lock(scope.id):
            persona = await resolve_scope_persona(self.config, scope.id)
            baseline = await self._baseline(scope, persona)
            await seal_scope_sessions(scope.id)
            await question_store.cancel_questions(scope_id=scope.id, reason="reset", session_factory=get_session)
            created = await create_session(scope.id, baseline, start_reason="webui_hard_reset")
            await remember_session_persona(created.id, persona)
        await channel_turns.cancel_resumed_participant_turns(scope.id)
        return await self._session_summary(created)

    async def pin(self, scope_ref: str, event_ref: str, label: str) -> dict[str, object]:
        scope = await self._scope(scope_ref)
        event = await self._event(event_ref)
        event_scope = await self._event_scope(event.id)
        if event_scope != scope.id:
            raise AgentAdminError("Event does not belong to scope", code="scope_mismatch", status=409)
        anchor = await pin_event(scope.id, event.id, label=label, created_by_user_id="webui")
        return {"event_ref": event.event_ref, "label": anchor.label, "active": True}

    async def unpin(self, scope_ref: str, event_ref: str) -> dict[str, object]:
        scope = await self._scope(scope_ref)
        event = await self._event(event_ref)
        changed = await unpin_event(scope.id, event.id)
        return {"event_ref": event.event_ref, "active": not changed}

    @staticmethod
    def _persona_summary(persona: ResolvedPersona) -> dict[str, object]:
        return {
            "key": persona.key,
            "name": persona.name,
            "appearance": persona.appearance,
            "has_reference_image": bool(persona.reference_image),
        }

    @staticmethod
    async def _historical_persona(session_id: int) -> dict[str, object] | None:
        persona = await session_persona(session_id)
        if persona is None:
            return None
        summary: dict[str, object] = {
            key: persona[key] for key in ("key", "name", "prompt", "appearance") if key in persona
        }
        summary["has_reference_image"] = bool(persona.get("reference_image"))
        return summary

    async def _session_summary(self, item: ContextSession) -> dict[str, object]:
        payload = type_coerce(
            case(
                (func.json_valid(SessionPersonaSnapshot.snapshot_json) == 1, SessionPersonaSnapshot.snapshot_json),
                else_="{}",
            ),
            JSON,
        )
        async with get_session() as db:
            row = (
                await db.execute(
                    select(
                        payload["key"].as_string(),
                        payload["name"].as_string(),
                        func.substr(payload["appearance"].as_string(), 1, 1200),
                        func.length(payload["reference_image"].as_string()) > 0,
                    ).where(SessionPersonaSnapshot.session_id == item.id)
                )
            ).one_or_none()
        persona = (
            {"key": row[0], "name": row[1], "appearance": row[2], "has_reference_image": bool(row[3])} if row else None
        )
        return {**self._serialize_session(item), "persona": persona}

    @staticmethod
    def _serialize_turn(turn: AgentTurn, *, full: bool = False) -> dict[str, object]:
        return {
            "turn_ref": turn.turn_ref,
            "sequence": turn.sequence,
            "user_id": turn.user_id,
            "user_name": turn.user_name,
            "status": turn.status,
            "fresh_context": turn.fresh_context,
            "trigger_kind": turn.trigger_kind,
            **({"final_text": turn.final_text} if full else {}),
            "created_at": turn.created_at.isoformat() if turn.created_at else None,
            "finished_at": turn.finished_at.isoformat() if turn.finished_at else None,
        }

    @staticmethod
    def _channel_name(scope: ChatScope) -> str:
        """Return the sanitized channel name, never the raw platform ID."""

        name = clean_channel_name(scope.display_name)
        return "" if name == scope.channel_id.strip() else name

    @staticmethod
    def _serialize_session(item: ContextSession) -> dict[str, object]:
        return {
            "session_ref": item.session_ref,
            "sequence": item.sequence,
            "status": item.status,
            "start_reason": item.start_reason,
            "purpose": item.purpose,
            "close_reason": item.close_reason,
            "model": item.model_name,
            "turn_count": item.turn_count,
            "created_at": item.created_at.isoformat(),
            "last_turn_at": item.last_turn_at.isoformat() if item.last_turn_at else None,
            "closed_at": item.closed_at.isoformat() if item.closed_at else None,
        }

    @staticmethod
    def _serialize_event(event: AgentEvent) -> dict[str, object]:
        payload = load_event_payload(event)
        return {
            "event_ref": event.event_ref,
            "sequence": event.sequence,
            "attempt": event.attempt,
            "event_type": event.event_type,
            "role": event.role,
            "execution_ref": event.execution_ref,
            "tool": event.tool_name,
            "status": event.status,
            "effect": event.effect,
            "duration_ms": event.duration_ms,
            "model_visible": event.model_visible,
            "payload_keys": list(payload),
            "created_at": event.created_at.isoformat(),
            **serialize_event_view(event, payload),
        }

    @staticmethod
    def _json_object(value: str) -> dict[str, object]:
        try:
            payload = json.loads(value)
        except ValueError:
            return {}
        return payload if isinstance(payload, dict) else {}

    @staticmethod
    async def _scope(scope_ref: str) -> ChatScope:
        scope = await get_scope_by_ref(scope_ref.strip())
        if scope is None:
            raise AgentAdminError("Unknown scope_ref", code="scope_not_found", status=404)
        return scope

    @staticmethod
    async def _scope_id(scope_id: int) -> ChatScope:
        async with get_session() as db:
            scope = await db.get(ChatScope, scope_id)
        if scope is None:
            raise AgentAdminError("Unknown scope", code="scope_not_found", status=404)
        return scope

    @staticmethod
    async def _session(session_ref: str) -> ContextSession:
        async with get_session() as db:
            context_session = await db.scalar(
                select(ContextSession).where(ContextSession.session_ref == session_ref.strip())
            )
        if context_session is None:
            raise AgentAdminError("Unknown session_ref", code="session_not_found", status=404)
        return context_session

    @staticmethod
    async def _session_id(session_id: int) -> ContextSession:
        async with get_session() as db:
            context_session = await db.get(ContextSession, session_id)
        if context_session is None:
            raise AgentAdminError("Unknown session", code="session_not_found", status=404)
        return context_session

    @staticmethod
    async def _turn(turn_ref: str) -> AgentTurn:
        async with get_session() as db:
            turn = (
                await db.execute(select(AgentTurn).where(AgentTurn.turn_ref == turn_ref.strip()))
            ).scalar_one_or_none()
        if turn is None:
            raise AgentAdminError("Unknown turn_ref", code="turn_not_found", status=404)
        return turn

    @staticmethod
    async def _event(event_ref: str) -> AgentEvent:
        async with get_session() as db:
            event = (
                await db.execute(select(AgentEvent).where(AgentEvent.event_ref == event_ref.strip()))
            ).scalar_one_or_none()
        if event is None:
            raise AgentAdminError("Unknown event_ref", code="event_not_found", status=404)
        return event

    @staticmethod
    async def _event_scope(event_id: int) -> int | None:
        async with get_session() as db:
            return await db.scalar(
                select(ContextSession.scope_id)
                .join(AgentTurn, AgentTurn.session_id == ContextSession.id)
                .join(AgentEvent, AgentEvent.turn_id == AgentTurn.id)
                .where(AgentEvent.id == event_id)
            )
