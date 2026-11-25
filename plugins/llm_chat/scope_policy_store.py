"""Read-only snapshots and CAS mutations for independent scope permissions."""
from __future__ import annotations

import json
from datetime import UTC, datetime
from sqlalchemy import update

from .models import MigrationState, ScopePersonaSelection
from .scope_policy_models import ScopePolicy
from .scope_policy_migration import MIGRATION_KEY
from .companion.persistence import policy_snapshot, transaction, naive, invalidate
from .companion.types import ScopePolicySnapshot, CompanionConflict


def _now(now):
    return naive(now or datetime.now(UTC))


async def load_scope_policy(db, scope_id: int) -> ScopePolicySnapshot | None:
    row = await db.get(ScopePolicy, scope_id)
    return policy_snapshot(row, scope_id) if row is not None else None


async def ensure_scope_policy(db, scope, persona_key: str, *, default_mode: str = "followup", now=None) -> ScopePolicySnapshot:
    if default_mode not in {"directed", "followup", "ambient"}:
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
    row = ScopePolicy(scope_id=scope.id, participation=default_mode, proactive_contact=False,
                      revision=0, persona_key=persona_key, context_revision=0, updated_at=_now(now))
    db.add(row)
    await db.flush()
    return policy_snapshot(row, scope.id)


async def invalidate_scope_participation(scope_id: int, *, session_factory=None) -> None:
    """Fence before awaiting any old receipts; no database lock spans settlement."""
    from .channel_turns import fence_participant_scope
    from .companion.runtime import current_companion_service
    from .participant_exchanges import close_scope_exchanges

    fence_participant_scope(scope_id)
    runtime = current_companion_service()
    if runtime is not None:
        await runtime.cancel_scope(scope_id)
    await close_scope_exchanges(scope_id, session_factory=session_factory)


async def _update_scope_policy(scope_id: int, *, expected_revision: int, participation: str,
                              proactive_contact: bool, persona_key: str, now=None,
                              session_factory=None, explicit_persona: bool = False) -> ScopePolicySnapshot:
    if participation not in {"directed", "followup", "ambient"} or type(proactive_contact) is not bool or not persona_key:
        raise ValueError("Invalid scope policy")
    async with transaction(session_factory) as db:
        row = await db.get(ScopePolicy, scope_id)
        if row is None or row.revision != expected_revision:
            raise CompanionConflict("Scope policy revision changed")
        current = policy_snapshot(row, scope_id)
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
        if not selection_changed and (current.participation, current.proactive_contact, current.persona_key) == (participation, proactive_contact, persona_key):
            return current
        await invalidate(db, row, _now(now), "scope_policy_changed")
        result = await db.execute(update(ScopePolicy).where(
            ScopePolicy.scope_id == scope_id, ScopePolicy.revision == expected_revision
        ).values(participation=participation, proactive_contact=proactive_contact, persona_key=persona_key,
                 revision=expected_revision + 1, context_revision=ScopePolicy.context_revision + 1,
                 next_review_at=(_now(now) if proactive_contact and not current.proactive_contact
                                 and current.next_review_at is None else
                                 (naive(current.next_review_at) if current.next_review_at is not None else None)),
                 review_token=None, review_deadline=None, updated_at=_now(now)))
        if result.rowcount != 1:
            raise CompanionConflict("Scope policy revision changed")
        await db.flush()
        db.expire_all()
        snapshot = await load_scope_policy(db, scope_id)
    await invalidate_scope_participation(scope_id, session_factory=session_factory)
    return snapshot


async def update_scope_policy(scope_id: int, *, expected_revision: int, participation: str,
                              proactive_contact: bool, persona_key: str, now=None,
                              session_factory=None, explicit_persona: bool = False) -> ScopePolicySnapshot:
    from .personality import persona_scope_lock
    async with persona_scope_lock(scope_id):
        return await _update_scope_policy(scope_id, expected_revision=expected_revision,
            participation=participation, proactive_contact=proactive_contact, persona_key=persona_key,
            now=now, session_factory=session_factory, explicit_persona=explicit_persona)


async def rebind_scope_persona(scope_id: int, persona_key: str, *, now=None, session_factory=None,
                               explicit_persona: bool = False) -> ScopePolicySnapshot:
    from .companion.persistence import session
    async with session(session_factory) as db:
        current = await load_scope_policy(db, scope_id)
    if current is None:
        raise ValueError("Scope policy does not exist")
    return await update_scope_policy(scope_id, expected_revision=current.revision,
                                    participation=current.participation, proactive_contact=current.proactive_contact,
                                    persona_key=persona_key, now=now, session_factory=session_factory,
                                    explicit_persona=explicit_persona)
