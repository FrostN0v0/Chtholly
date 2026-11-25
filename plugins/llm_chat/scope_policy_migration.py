"""Migrate existing scope permissions without broadening historical access."""

from __future__ import annotations

import json
from datetime import datetime

from sqlalchemy import case, func, insert, select, literal
from sqlalchemy.ext.asyncio import AsyncSession

from .models import ChatScope, MigrationState, ScopePersonaSelection
from .companion.models import CompanionMode
from .scope_policy_models import ScopePolicy

MIGRATION_KEY = "scope_policy_v1"


async def migrate_scope_policies(db: AsyncSession, *, now: datetime, default_persona: str) -> int:
    """Participate in the caller's migration transaction; never commit independently."""

    state = await db.get(MigrationState, MIGRATION_KEY)
    if state is not None and state.status == "completed":
        return 0
    invalid_scope = await db.scalar(
        select(CompanionMode.scope_id)
        .join(ChatScope, ChatScope.id == CompanionMode.scope_id)
        .where(CompanionMode.mode.not_in(("normal", "companion")))
        .limit(1)
    )
    if invalid_scope is not None:
        raise ValueError("Cannot migrate an unrecognized historical scope mode")

    missing_policy = ~select(ScopePolicy.scope_id).where(ScopePolicy.scope_id == ChatScope.id).exists()
    count = int(await db.scalar(select(func.count()).select_from(ChatScope).where(missing_policy)) or 0)
    high_water = int(await db.scalar(select(func.max(ChatScope.id))) or 0)
    companion = CompanionMode.mode == "companion"
    source = (
        select(
            ChatScope.id,
            case((companion, "ambient"), else_="directed"),
            case((companion, True), else_=False),
            func.coalesce(CompanionMode.revision, 0) + 1,
            func.coalesce(CompanionMode.persona_key, ScopePersonaSelection.persona_key, default_persona),
            func.coalesce(CompanionMode.context_revision, 0),
            CompanionMode.next_review_at,
            literal(None),
            literal(None),
            literal(now),
        )
        .select_from(ChatScope)
        .outerjoin(CompanionMode, CompanionMode.scope_id == ChatScope.id)
        .outerjoin(ScopePersonaSelection, ScopePersonaSelection.scope_id == ChatScope.id)
        .where(missing_policy)
    )
    await db.execute(
        insert(ScopePolicy).from_select(
            (
                "scope_id",
                "participation",
                "proactive_contact",
                "revision",
                "persona_key",
                "context_revision",
                "next_review_at",
                "review_token",
                "review_deadline",
                "updated_at",
            ),
            source,
            include_defaults=False,
        )
    )
    if state is None:
        state = MigrationState(key=MIGRATION_KEY)
        db.add(state)
    state.status = "completed"
    state.details_json = json.dumps(
        {"scopes": count, "last_legacy_scope_id": high_water}, separators=(",", ":")
    )
    state.updated_at = now
    await db.flush()
    return count
