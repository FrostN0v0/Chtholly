"""Migrate existing scope permissions without broadening historical access."""

from __future__ import annotations

import json
from datetime import datetime

from sqlalchemy import case, column, func, insert, inspect, literal, select, table
from sqlalchemy.ext.asyncio import AsyncSession

from .models import ChatScope, MigrationState, ScopePersonaSelection
from .legacy_companion_models import CompanionMode
from .scope_policy_models import ScopePolicy

MIGRATION_KEY = "scope_policy_v2"
_V1 = table("chat_scope_policies", *(column(name) for name in ("scope_id", "participation", "revision", "persona_key")))


async def migrate_scope_policies(db: AsyncSession, *, now: datetime, default_persona: str) -> int:
    """Participate in the caller's migration transaction; never commit independently."""

    state = await db.get(MigrationState, MIGRATION_KEY)
    if state is not None and state.status == "completed":
        return 0
    connection = await db.connection()
    has_v1, has_companion = await connection.run_sync(
        lambda conn: (inspect(conn).has_table(_V1.name), inspect(conn).has_table(CompanionMode.__tablename__))
    )
    missing_policy = ~select(ScopePolicy.scope_id).where(ScopePolicy.scope_id == ChatScope.id).exists()
    count = int(await db.scalar(select(func.count()).select_from(ChatScope).where(missing_policy)) or 0)
    high_water = int(await db.scalar(select(func.max(ChatScope.id))) or 0)
    sources = ChatScope.__table__.outerjoin(ScopePersonaSelection.__table__, ScopePersonaSelection.scope_id == ChatScope.id)
    participation = literal("directed")
    revisions = []
    personas = [ScopePersonaSelection.persona_key]
    if has_v1:
        sources = sources.outerjoin(_V1, _V1.c.scope_id == ChatScope.id)
        participation = case((_V1.c.participation == "followup", "followup"), else_="directed")
        revisions.append(_V1.c.revision)
        personas.append(_V1.c.persona_key)
    if has_companion:
        sources = sources.outerjoin(CompanionMode.__table__, CompanionMode.scope_id == ChatScope.id)
        revisions.append(CompanionMode.revision)
        personas.append(CompanionMode.persona_key)

    # No exchange from before the cutover can continue under the migrated epoch.
    revision = func.coalesce(*revisions, 0) + 1 if revisions else literal(1)
    source = select(
        ChatScope.id, participation, revision, func.coalesce(*personas, default_persona), literal(now)
    ).select_from(sources).where(missing_policy)
    await db.execute(insert(ScopePolicy).from_select(
        ("scope_id", "participation", "revision", "persona_key", "updated_at"), source, include_defaults=False
    ))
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
