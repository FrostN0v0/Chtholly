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
from sqlalchemy.orm import defer, load_only
from entari_plugin_database import get_session
from entari_plugin_llm.exception import ModelNotFoundError

from . import channel_turns
from .config import LLMChatConfig
from .chat_models import ChatModels
from .models import (
    AgentTurn,
    ChatScope,
    AgentEvent,
    ContextSession,
    RelationshipEvidence,
    ScopePersonaSelection,
    SessionPersonaSnapshot,
    MigrationState,
)
from .questions import store as question_store
from .personality import session_persona, persona_scope_lock, resolve_scope_persona, remember_session_persona
from .agent_events import load_event_payload, select_payload_path
from .context_builder import build_baseline_fingerprint
from .session_handoff import generate_session_handoff
from .session_manager import (
    pin_event,
    unpin_event,
    create_session,
    get_active_session,
    get_scope_by_ref,
    rollover_session,
    clean_channel_name,
    load_scope_anchors,
    seal_scope_sessions,
)
from .activity_changes import activity_revisions
from .agent_event_view import serialize_event_view, project_relationship_views, turn_relationship_style
from .core.personality import ResolvedPersona, resolve_persona
from .session_activity import conversation_activity
from .session_reading import reading_tool_calls, reading_model_calls, reading_turn_events
from .session_call_detail import reading_call_detail
from .agent_attachments import (
    is_agent_attachment,
    resolve_agent_attachment,
    event_attachment_metadata,
)
from .participant_evidence import has_member_inputs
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
from .canonical_identity import resolve_canonical_owners
from .scope_policy_store import (
    policy_baseline, load_scope_policy, ScopePolicyConflict, ensure_scope_policy, update_scope_policy,
    PARTICIPATION_LABELS, invalidate_scope_participation,
)
from .companion_admin_queries import companion_reviews, companion_review_detail
from .companion_admin_projection import CompanionAdminError, project_companion
from .session_activity_companion import review_activity_sources_many
from .session_search import SessionFilters, message_candidates, candidate_summary, display_summary
from .scope_policy_migration import MIGRATION_KEY as POLICY_MIGRATION_KEY
from .core.self_reference import resolve_self_reference_image
from .scope_policy_models import ScopeChannelKind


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
        async with get_session() as db, db.begin():
            policy = await ensure_scope_policy(db, scope, persona.key, default_mode=self.config.participation.default_mode)
        try:
            model_name = ChatModels(self.config).name(policy.model_name)
        except ModelNotFoundError as exc:
            raise AgentAdminError("没有可用的聊天模型", code="invalid_model") from exc
        baseline = build_baseline_fingerprint(
            model_name=model_name, persona=persona.baseline_text, tool_schemas=self.tool_schemas,
        )
        return policy_baseline(baseline, policy.participation)

    async def list_scopes(self, limit: int = 40, *, cursor: str = "", search: str = "") -> dict[str, object]:
        maximum = max(1, min(100, limit))
        search = search.strip()
        if len(search) > 200:
            raise AgentAdminError("频道搜索过长")
        owner = sha256(search.encode()).hexdigest()[:24] if search else ""
        position = self._nav_position(cursor, "scopes", owner)
        statement = select(ChatScope, ScopePersonaSelection.persona_key).outerjoin(
            ScopePersonaSelection, ScopePersonaSelection.scope_id == ChatScope.id
        )
        if search:
            statement = statement.where(
                ChatScope.display_name.icontains(search, autoescape=True)
                | ChatScope.channel_id.icontains(search, autoescape=True)
                | ChatScope.platform.icontains(search, autoescape=True)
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
            persona = resolve_persona(self.config.persona, key if key in self.config.persona.personas else None)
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
            "next_cursor": self._nav_cursor("scopes", owner, [boundary.updated_at.isoformat(), boundary.id])
            if boundary
            else None,
        }

    async def list_sessions(
        self, scope_ref: str, limit: int = 40, *, purpose: str = "", cursor: str = "",
        text: str = "", member: str = "", start: str = "", end: str = "",
    ) -> dict[str, object]:
        if purpose and purpose not in {"chat", "reminder", "companion", "companion_reflection"}:
            raise AgentAdminError("Unknown context session purpose", code="invalid_purpose")
        scope = await self._scope(scope_ref)
        try:
            filters = SessionFilters(text, member, start, end)
        except ValueError as exc:
            raise AgentAdminError(str(exc), code="invalid_filter") from exc
        owner = f"{scope.scope_ref}:{purpose}:{filters.fingerprint}"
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
        if filters.active:
            candidates = message_candidates(scope.id, ContextSession.id)
            hits = select(candidates).where(candidates.c.session_id == ContextSession.id, *filters.conditions(candidates))
            first_hit = hits.with_only_columns(candidate_summary(candidates)).order_by(
                candidates.c.at, candidates.c.key, candidates.c.event_ref,
            ).limit(1).correlate(ContextSession).scalar_subquery()
            statement = statement.add_columns(first_hit).where(hits.correlate(ContextSession).exists())
        else:
            # Navigation needs only session metadata. Do not open the message or event archive for a title.
            statement = statement.add_columns(type_coerce(None, JSON))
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
        items = []
        for item, key, name, appearance, image, match_value in rows[:maximum]:
            match = display_summary(match_value)
            items.append({
                **self._serialize_session(item),
                "persona": {"key": key, "name": name, "appearance": appearance, "has_reference_image": bool(image)}
                if key is not None
                else None,
                "title": match["content"][:120] if match else "",
                "match": match,
            })
        boundary = rows[maximum - 1][0] if len(rows) > maximum else None
        return {
            "items": items,
            "next_cursor": self._nav_cursor("sessions", owner, [boundary.sequence, boundary.id]) if boundary else None,
        }

    async def scope_settings(self, scope_ref: str) -> dict[str, object]:
        from utils.llm_model_core.provider import requests_fast_tier

        scope = await self._scope(scope_ref)
        async with persona_scope_lock(scope.id):
            persona = await resolve_scope_persona(self.config, scope.id)
            async with get_session() as db:
                policy = await load_scope_policy(db, scope.id)
                selection = await db.get(ScopePersonaSelection, scope.id)
                channel_kind = await db.get(ScopeChannelKind, scope.id)
                if policy is None:
                    marker = await db.get(MigrationState, POLICY_MIGRATION_KEY)
                    details = self._json_object(marker.details_json) if marker else {}
                    high_water = details.get("last_legacy_scope_id")
                    if (marker is None or marker.status != "completed" or type(high_water) is not int
                            or high_water < 0 or scope.id <= high_water):
                        raise AgentAdminError("范围策略尚未完成迁移，不能修改", code="policy_unavailable", status=409)
            revision = policy.revision if policy else 0
            participation = policy.participation if policy else self.config.participation.default_mode
            models = ChatModels(self.config)
            selected = policy.model_name if policy else ""
            effective = models.effective(selected)
            model = effective.name if effective else None
            choices = [{"name": entry.name, "label": entry.label} for entry in models.options.values()]
            default = models.default.name if models.default else None
            fingerprint = sha256(json.dumps([
                scope.scope_ref, revision, participation, persona.baseline_text,
                selection.persona_key if selection else None, selected, choices, default,
            ], ensure_ascii=False).encode()).hexdigest()[:24]
            return {
                "scope_ref": scope.scope_ref, "persona_key": persona.key,
                "persona_inherited": selection is None, "participation": participation,
                "revision": revision,
                "channel_kind": channel_kind.kind if channel_kind is not None else "unknown",
                "etag": f'"{scope.scope_ref}:{revision}:{fingerprint}"',
                "personas": [{"key": key, "name": definition.name} for key, definition in self.config.persona.personas.items()],
                "model": model,
                "model_override": selected, "model_default": default, "model_options": choices,
                "fast_requested": requests_fast_tier(model),
            }

    async def preview_group_trigger(self, scope_ref: str, sample: Mapping[str, object]) -> dict[str, object]:
        """Bind an administrator's sample to an already observed public channel."""
        from pydantic import ValidationError

        from .triggering import TriggerProbe, trigger_runtime

        scope = await self._scope(scope_ref)
        async with get_session() as db:
            kind = await db.get(ScopeChannelKind, scope.id)
        if kind is None or kind.kind != "text":
            raise AgentAdminError("只能在公开频道试跑群聊规则", code="not_public_channel", status=400)
        try:
            probe = TriggerProbe.model_validate({
                **dict(sample),
                "platform": scope.platform,
                "account_id": scope.account_id,
                "channel_id": scope.channel_id,
                "guild_id": scope.guild_id,
            })
        except ValidationError as exc:
            raise AgentAdminError("无效的规则试跑样本", code="invalid_trigger_sample", status=400) from exc
        decision = trigger_runtime.evaluate(self.config.participation.triggers, probe, dry_run=True)
        return {"status": decision.status, "rule": decision.rule, "retry_after_seconds": decision.retry_after_seconds}

    async def update_scope_settings(self, scope_ref: str, payload: dict[str, object], *, etag: str) -> dict[str, object]:
        if set(payload) - {"persona_key", "participation", "model_override"} or "participation" not in payload:
            raise AgentAdminError("设置字段无效", code="invalid_settings")
        if not isinstance(payload["participation"], str) or payload["participation"] not in PARTICIPATION_LABELS:
            raise AgentAdminError("参与方式无效", code="invalid_settings")
        explicit = "persona_key" in payload
        if explicit and (not isinstance(payload["persona_key"], str) or payload["persona_key"] not in self.config.persona.personas):
            raise AgentAdminError("角色不存在", code="invalid_persona")
        scope = await self._scope(scope_ref)
        async with persona_scope_lock(scope.id):
            before = await self.scope_settings(scope_ref)
            if etag != before["etag"]:
                raise AgentAdminError("频道设置已被其他操作修改，请重新读取后保存", code="settings_conflict", status=409)
            model_name = payload.get("model_override", before["model_override"])
            if not isinstance(model_name, str):
                raise AgentAdminError("请选择可用的聊天模型", code="invalid_model")
            models = ChatModels(self.config)
            if "model_override" in payload and (
                model_name not in models.options if model_name else models.default is None
            ):
                raise AgentAdminError("请选择可用的聊天模型", code="invalid_model")
            persona = resolve_persona(self.config.persona, payload["persona_key"] if explicit else before["persona_key"])
            persona_changed = persona.key != before["persona_key"]
            if persona_changed and persona.reference_image and resolve_self_reference_image(persona.reference_image) is None:
                raise AgentAdminError("角色参考图当前不可用，未保存", code="invalid_persona")
            baseline = None
            if persona_changed:
                try:
                    baseline = build_baseline_fingerprint(
                        model_name=models.name(model_name),
                        persona=persona.baseline_text, tool_schemas=self.tool_schemas,
                    )
                except (ValueError, ModelNotFoundError) as exc:
                    raise AgentAdminError("模型配置无效，无法切换角色", code="invalid_model") from exc
            async with get_session() as db, db.begin():
                await ensure_scope_policy(db, scope, before["persona_key"], default_mode=self.config.participation.default_mode)
            try:
                policy = await update_scope_policy(
                    scope.id, expected_revision=before["revision"], participation=payload["participation"],
                    persona_key=persona.key,
                    model_name=model_name if "model_override" in payload else None,
                    explicit_persona=explicit, session_factory=get_session,
                )
            except ScopePolicyConflict as exc:
                raise AgentAdminError("频道设置已被其他操作修改，请重新读取后保存", code="settings_conflict", status=409) from exc
            if persona_changed:
                baseline = policy_baseline(baseline, policy.participation)
                current = await get_active_session(scope.id)
                if current is None:
                    created = await create_session(scope.id, baseline, start_reason="persona_change")
                else:
                    created = await rollover_session(scope, current, baseline, reason="persona_change", handoff_json="{}", carry_handoff=False)
                await remember_session_persona(created.id, persona)
                await question_store.cancel_questions(scope_id=scope.id, reason="persona_changed", session_factory=get_session)
        if persona_changed:
            await channel_turns.cancel_resumed_participant_turns(scope.id)
        return await self.scope_settings(scope_ref)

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
                    item["revision"] = sha256(json.dumps(item, sort_keys=True, ensure_ascii=False).encode()).hexdigest()[:24]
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
        self, session_ref: str, *, limit: int = 50, cursor: str = "", after: str = "", view: str = "activity"
    ) -> dict[str, object]:
        try:
            if view == "conversation":
                from .session_activity_reading import conversation_reading_activity

                return await conversation_reading_activity(
                    session_ref, limit=limit, cursor=cursor, after=after, session_factory=get_session
                )
            if view != "activity":
                raise AgentAdminError("Unknown activity view", code="invalid_view")
            context_session = await self._session(session_ref)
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

    async def turn_bundle(
        self, turn_ref: str, *, view: str = "diagnostic", event_ref: str = ""
    ) -> dict[str, object]:
        if view == "call":
            if not event_ref:
                raise AgentAdminError("A call event_ref is required", code="missing_event_ref")
            item = await reading_call_detail(turn_ref, event_ref, session_factory=get_session)
            if item is None:
                raise AgentAdminError("Call not found in this turn", code="event_not_found", status=404)
            return {"view": view, "item": item}
        if event_ref:
            raise AgentAdminError("event_ref requires the call view", code="invalid_view")
        if view not in {"reading", "diagnostic"}:
            raise AgentAdminError("Unknown turn view", code="invalid_view")
        turn = await self._turn(turn_ref)
        if view == "reading":
            events, paths = await reading_turn_events(turn.id, session_factory=get_session)
            inspection = await self._inspect_turn(turn, events, reading_paths=paths)
        else:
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
        digest.update(view.encode())
        if view == "reading":
            digest.update(json.dumps(inspection, sort_keys=True, default=str).encode())
        for event in events:
            digest.update(f"{event.event_ref}:{event.status}:{event.effect}:{event.duration_ms}:".encode())
            digest.update(event.payload_json.encode())
        return {
            "view": view,
            "inspection": inspection,
            "events": [
                self._serialize_event(event) for event in events
                if view != "reading" or event.event_type != "persona_state"
            ],
            "revision": digest.hexdigest(),
        }

    async def _inspect_turn(
        self, turn: AgentTurn, events: list[AgentEvent], *, reading_paths: dict[str, tuple[str, str]] | None = None
    ) -> dict[str, object]:
        context_session = await self._session_id(turn.session_id)
        coverage = (
            await journal_store.message_directions_for_turns(
                context_session, [turn.turn_ref], session_factory=get_session
            )
        ).get(turn.turn_ref, {})
        model_calls = (
            project_model_calls(events, turn_status=turn.status)
            if reading_paths is None else reading_model_calls(events, turn_status=turn.status)
        )
        result = {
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
            "usage": summarize_usage(events),
            "model_calls": model_calls,
            "outputs": project_outputs(events),
        }
        if reading_paths is not None:
            return {
                **result,
                "persona": None,
                "context": None,
                "relationship_style": turn_relationship_style(events) if turn.trigger_kind == "message" else [],
                "tool_calls": reading_tool_calls(events, reading_paths, turn_status=turn.status),
                "evidence_turns": [],
            }
        relationship = project_relationship_views(events)
        persona = await self._historical_persona(turn.session_id)
        companion = project_companion(events)
        companion["review"] = await self._turn_companion_review(turn, context_session, events, persona)
        return {
            **result,
            "persona": persona,
            "context": project_context(events),
            "tool_calls": project_tool_calls(events, turn_status=turn.status),
            **relationship,
            "companion": companion,
            "evidence_turns": await self._relationship_evidence_turns(turn, relationship, events=events),
        }

    async def message_detail(
        self, session_ref: str, message_ref: str, *, view: str = "diagnostic"
    ) -> dict[str, object]:
        if view not in {"diagnostic", "conversation"}:
            raise AgentAdminError("Unknown message view", code="invalid_view")
        source = await self._session(session_ref, membership_only=view == "conversation")
        if view == "conversation" and (source.purpose != "chat" or source.reminder_task_ref):
            raise AgentAdminError("Message reading requires an ordinary session", code="invalid_activity_session")
        try:
            return await journal_store.message_detail(
                source, message_ref, session_factory=get_session, reading=view == "conversation"
            )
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

            def collect(owner_id: str, ids: object) -> None:
                if isinstance(ids, list):
                    for value in ids:
                        if isinstance(value, int) and not isinstance(value, bool) and value > 0:
                            requested.setdefault(value, set()).add(owner_id)

            def snapshot_refs(owner_id: str, snapshot: object) -> None:
                if isinstance(snapshot, dict) and isinstance(snapshot.get("emotions"), list):
                    for emotion in snapshot["emotions"]:
                        if isinstance(emotion, dict):
                            collect(owner_id, emotion.get("evidence_turn_ids"))

            snapshot_refs(turn.user_id, views.get("relationship"))
            for evaluation in evaluations:
                if not isinstance(evaluation, dict):
                    continue
                owner = evaluation.get("owner_user_id", turn.user_id)
                if not isinstance(owner, str) or not owner:
                    continue
                collect(owner, evaluation.get("evidence_turn_ids"))
                snapshot_refs(owner, evaluation.get("before"))
                snapshot_refs(owner, evaluation.get("after"))
            if not requested:
                return []
            # Historical evidence is immutable. Select referenced turns in this
            # exact scope first, then resolve only their captured identity bindings.
            rows = []
            ids = sorted(requested)
            for offset in range(0, len(ids), 100):
                rows.extend(
                    (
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
                                AgentTurn.id.in_(ids[offset : offset + 100]),
                                ContextSession.scope_id == context_session.scope_id,
                                RelationshipEvidence.channel_id == scope.channel_id,
                            )
                            .order_by(AgentTurn.id, RelationshipEvidence.subject_user_id)
                        )
                    ).all()
                )
            canonical = await resolve_canonical_owners(
                db,
                {owner for owners in requested.values() for owner in owners}
                | {identifier for _, _, owner, subject in rows for identifier in (owner, subject)},
                scope.channel_id,
            )
            requested = {turn_id: {canonical[owner] for owner in owners} for turn_id, owners in requested.items()}
            rows = [
                (source, session_ref, canonical[owner], subject)
                for source, session_ref, owner, subject in rows
                if canonical[owner] in requested[source.id] and canonical[subject] == canonical[owner]
            ]
            links = []
            authorized = await has_member_inputs(
                db,
                [(source, subject, subject) for source, _, _, subject in rows],
                channel_id=scope.channel_id,
                events_by_turn={turn.id: events},
            )
            for source, session_ref, owner, subject in rows:
                if not authorized.get((source.id, subject, subject), False):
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
                "max_input_tokens": self.config.context.max_input_tokens,
                "output_reserve_tokens": self.config.context.output_reserve_tokens,
                "rollover_ratio": self.config.context.rollover_ratio,
                "minimum_recent_turns": self.config.context.min_recent_turns,
                "inline_event_chars": self.config.context.inline_event_chars,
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
            if not carry_handoff:
                await invalidate_scope_participation(scope.id, session_factory=get_session)
            persona = await resolve_scope_persona(self.config, scope.id)
            baseline = await self._baseline(scope, persona)
            handoff = "{}"
            reason = "webui_new"
            if carry_handoff:
                reason = "webui_rollover"
                handoff = await generate_session_handoff(
                    context_session,
                    scope=scope,
                    model_name=baseline.model_name,
                    timeout=self.config.context.handoff.timeout,
                    source_max_chars=self.config.context.handoff.source_max_chars,
                    output_max_chars=self.config.context.handoff.max_chars,
                )
            created = await rollover_session(
                scope,
                context_session,
                baseline,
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
            await invalidate_scope_participation(scope.id, session_factory=get_session)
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
        owner = await self._event_owner(event.id)
        if owner is None or owner[0] != scope.id:
            raise AgentAdminError("Event does not belong to scope", code="scope_mismatch", status=409)
        _, purpose, trigger = owner
        if (
            purpose in {"companion", "companion_reflection"}
            or trigger in {"autonomous", "reflection"}
            or event.event_type.startswith("companion_")
            or event.event_type in {"conversation_mode", "engagement_decision", "response_decision"}
        ):
            raise AgentAdminError("Historical audit events are read-only", code="unsupported_purpose", status=409)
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
    async def _session(session_ref: str, *, membership_only: bool = False) -> ContextSession:
        lookup = select(ContextSession).where(ContextSession.session_ref == session_ref.strip())
        if membership_only:
            lookup = lookup.options(load_only(
                ContextSession.id, ContextSession.scope_id, ContextSession.session_ref,
                ContextSession.purpose, ContextSession.reminder_task_ref,
            ))
        async with get_session() as db:
            context_session = await db.scalar(lookup)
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
    async def _event_owner(event_id: int) -> tuple[int, str, str] | None:
        async with get_session() as db:
            owner = (await db.execute(
                select(ContextSession.scope_id, ContextSession.purpose, AgentTurn.trigger_kind)
                .join(AgentTurn, AgentTurn.session_id == ContextSession.id)
                .join(AgentEvent, AgentEvent.turn_id == AgentTurn.id)
                .where(AgentEvent.id == event_id)
            )).one_or_none()
        return (owner.scope_id, owner.purpose, owner.trigger_kind) if owner is not None else None
