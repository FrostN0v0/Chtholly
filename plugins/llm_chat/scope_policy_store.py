"""Read-only policy snapshots and CAS mutations for passive participation."""
from __future__ import annotations

import json
from dataclasses import field, replace, dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from satori import Channel, ChannelType
from sqlalchemy import select, update

from .db import session, transaction
from .models import ChatScope, MigrationState, ScopePersonaSelection
from .scope_policy_models import ScopePolicy, ScopeChannelKind, ScopeModelSelection
from .scope_policy_migration import MIGRATION_KEY

if TYPE_CHECKING:
    from .session_manager import BaselineFingerprint

PARTICIPATION_LABELS = {"directed": "仅点名回应", "followup": "连续对话", "ambient": "自然参与"}


@dataclass(frozen=True, slots=True)
class ScopePolicySnapshot:
    scope_id: int
    participation: str
    revision: int
    persona_key: str
    # Changing the next model must not invalidate live Steer or follow-up rights.
    model_name: str = field(default="", compare=False)

    @property
    def allows_followup(self) -> bool:
        return self.participation in ("followup", "ambient")


class ScopePolicyConflict(RuntimeError):
    """A native scope or its policy changed before a mutation."""


def policy_baseline(baseline: BaselineFingerprint, participation: str) -> BaselineFingerprint:
    if participation not in PARTICIPATION_LABELS:
        raise ValueError("Unknown participation policy")
    return replace(baseline, policy_version=f"{baseline.policy_version}:participation:{participation}:v2")


def _snapshot(row: ScopePolicy, model_name: str = "") -> ScopePolicySnapshot:
    return ScopePolicySnapshot(row.scope_id, row.participation, row.revision, row.persona_key, model_name)


def _now(now):
    value = now or datetime.now(UTC)
    return value.astimezone(UTC).replace(tzinfo=None) if value.tzinfo is not None else value


async def load_scope_policy(db, scope_id: int) -> ScopePolicySnapshot | None:
    row = (await db.execute(
        select(ScopePolicy, ScopeModelSelection.model_name)
        .outerjoin(ScopeModelSelection, ScopeModelSelection.scope_id == ScopePolicy.scope_id)
        .where(ScopePolicy.scope_id == scope_id)
    )).one_or_none()
    return _snapshot(row[0], row[1] or "") if row else None


async def ensure_scope_policy(db, scope, persona_key: str, *, default_mode: str = "followup", now=None) -> ScopePolicySnapshot:
    if default_mode not in PARTICIPATION_LABELS:
        raise ValueError("Invalid default participation")
    existing = await load_scope_policy(db, scope.id)
    if existing is not None:
        return existing
    marker = await db.get(MigrationState, MIGRATION_KEY)
    if marker is None or marker.status != "completed":
        raise RuntimeError("Scope policy migration must complete before admitting input")
    try:
        details = json.loads(marker.details_json)
        high_water = details["last_legacy_scope_id"]
    except (ValueError, TypeError, KeyError) as exc:
        raise RuntimeError("Scope policy migration boundary is invalid") from exc
    if not isinstance(details, dict) or type(high_water) is not int or high_water < 0:
        raise RuntimeError("Scope policy migration boundary is invalid")
    if scope.id <= high_water:
        raise RuntimeError("Historical scope is missing its migrated policy")
    row = ScopePolicy(scope_id=scope.id, participation=default_mode, revision=0, persona_key=persona_key,
                      updated_at=_now(now))
    db.add(row)
    await db.flush()
    return _snapshot(row)


async def invalidate_scope_participation(scope_id: int, *, session_factory=None) -> None:
    """Fence the live owner and clear durable continuation for a reset or policy change."""
    from .channel_turns import fence_participant_scope
    from .participant_exchanges import close_scope_exchanges

    fence_participant_scope(scope_id)
    await close_scope_exchanges(scope_id, session_factory=session_factory)


async def _update_scope_policy(scope_id: int, *, expected_revision: int, participation: str,
                              persona_key: str, now=None, session_factory=None,
                              explicit_persona: bool = False, model_name: str | None = None) -> ScopePolicySnapshot:
    if participation not in PARTICIPATION_LABELS or not persona_key:
        raise ValueError("Invalid scope policy")
    async with transaction(session_factory) as db:
        row = await db.get(ScopePolicy, scope_id)
        if row is None or row.revision != expected_revision:
            raise ScopePolicyConflict("Scope policy revision changed")
        selected = await db.get(ScopeModelSelection, scope_id)
        if model_name is not None:
            if not model_name and selected is not None:
                await db.delete(selected)
            elif model_name and selected is None:
                db.add(ScopeModelSelection(scope_id=scope_id, model_name=model_name))
            elif selected is not None:
                selected.model_name = model_name
        else:
            model_name = selected.model_name if selected else ""
        current = _snapshot(row, model_name)
        selection_changed = False
        if explicit_persona:
            selection = await db.get(ScopePersonaSelection, scope_id)
            selection_changed = selection is None or selection.persona_key != persona_key
            if selection is None:
                selection = ScopePersonaSelection(scope_id=scope_id, persona_key=persona_key)
                db.add(selection)
            elif selection_changed:
                selection.persona_key = persona_key
                selection.updated_at = _now(now)
        if not selection_changed and (current.participation, current.persona_key) == (participation, persona_key):
            return current
        result = await db.execute(update(ScopePolicy).where(
            ScopePolicy.scope_id == scope_id, ScopePolicy.revision == expected_revision
        ).values(participation=participation, persona_key=persona_key, revision=expected_revision + 1,
                 updated_at=_now(now)))
        if result.rowcount != 1:
            raise ScopePolicyConflict("Scope policy revision changed")
    await invalidate_scope_participation(scope_id, session_factory=session_factory)
    return ScopePolicySnapshot(scope_id, participation, expected_revision + 1, persona_key, model_name)


async def update_scope_policy(scope_id: int, *, expected_revision: int, participation: str,
                              persona_key: str, now=None, session_factory=None,
                              explicit_persona: bool = False, model_name: str | None = None) -> ScopePolicySnapshot:
    from .personality import persona_scope_lock
    async with persona_scope_lock(scope_id):
        return await _update_scope_policy(scope_id, expected_revision=expected_revision,
            participation=participation, persona_key=persona_key,
            now=now, session_factory=session_factory, explicit_persona=explicit_persona, model_name=model_name)


async def rebind_scope_persona(scope_id: int, persona_key: str, *, now=None, session_factory=None,
                               explicit_persona: bool = False) -> ScopePolicySnapshot:
    async with session(session_factory) as db:
        current = await load_scope_policy(db, scope_id)
    if current is None:
        raise ValueError("Scope policy does not exist")
    return await update_scope_policy(scope_id, expected_revision=current.revision,
                                    participation=current.participation,
                                    persona_key=persona_key, now=now, session_factory=session_factory,
                                    explicit_persona=explicit_persona)


async def bind_scope_channel(scope: ChatScope, channel: Channel, *, session_factory=None) -> None:
    """Remember a channel kind only from its matching native channel observation."""
    if not isinstance(channel, Channel) or channel.id != scope.channel_id:
        raise ScopePolicyConflict("Native channel does not match its scope")
    if channel.type not in {ChannelType.TEXT, ChannelType.DIRECT}:
        raise ScopePolicyConflict("Scope requires a native text or direct channel")
    kind = "direct" if channel.type == ChannelType.DIRECT else "text"
    query = (
        select(ChatScope.platform, ChatScope.account_id, ChatScope.channel_id, ScopeChannelKind.kind)
        .outerjoin(ScopeChannelKind, ScopeChannelKind.scope_id == ChatScope.id)
        .where(ChatScope.id == scope.id)
    )

    async def already_bound(db) -> bool:
        row = (await db.execute(query)).one_or_none()
        if row is None or (row.platform, row.account_id, row.channel_id) != (
            scope.platform, scope.account_id, scope.channel_id
        ):
            raise ScopePolicyConflict("Native channel scope changed before binding")
        if row.kind is not None and row.kind != kind:
            raise ScopePolicyConflict("Native channel kind changed")
        return row.kind is not None

    async with session(session_factory) as db:
        if await already_bound(db):
            return
    async with transaction(session_factory) as db:
        if not await already_bound(db):
            db.add(ScopeChannelKind(scope_id=scope.id, kind=kind))
