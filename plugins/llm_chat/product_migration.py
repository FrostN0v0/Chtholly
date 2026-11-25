"""One transaction owns factual-memory, scope-policy and contact cutover."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from collections.abc import Callable

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession
from entari_plugin_database import Base, get_session

from .models import MigrationState
from .memory.models import OWNED_TABLES as MEMORY_TABLES
from .memory.migration import migrate_memory_evidence
from .companion.models import ContactReview
from .companion.migration import migrate_contact_state
from .scope_policy_models import ScopePolicy
from .legacy_evidence_schema import migrate_evidence_identity
from .scope_policy_migration import migrate_scope_policies
from .participant_exchanges import initialize_exchanges

MIGRATION_KEY = "product_domains_v1"
_TABLES = (*MEMORY_TABLES, ScopePolicy.__table__, ContactReview.__table__)


async def migrate_product_state(db: AsyncSession, *, now: datetime, default_persona: str) -> bool:
    """The caller owns the transaction and serializes startup against live writers."""

    marker = await db.get(MigrationState, MIGRATION_KEY)
    if marker is not None:
        if marker.status != "completed":
            raise RuntimeError("Product state migration has an incomplete marker")
        return False
    moment = now.replace(tzinfo=UTC) if now.tzinfo is None else now.astimezone(UTC)
    stored_at = moment.replace(tzinfo=None)
    scopes = await migrate_scope_policies(db, now=stored_at, default_persona=default_persona)
    evidence = await migrate_memory_evidence(db, stored_at)
    await migrate_contact_state(db, moment)
    db.add(
        MigrationState(
            key=MIGRATION_KEY,
            status="completed",
            details_json=json.dumps({"scopes": scopes, "memory_evidence": evidence}, separators=(",", ":")),
            updated_at=stored_at,
        )
    )
    await db.flush()
    return True


async def initialize_product_store(
    default_persona: str,
    *,
    session_factory: Callable[[], AsyncSession] | None = None,
    now: datetime | None = None,
) -> bool:
    """Run after native schema readiness and before admitting any chat or worker."""

    factory = session_factory or get_session
    moment = now or datetime.now(UTC)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    async with factory() as db, db.begin():
        if db.get_bind().dialect.name == "sqlite":
            await db.execute(text("BEGIN IMMEDIATE"))
        connection = await db.connection()
        await connection.run_sync(migrate_evidence_identity)
        await connection.run_sync(lambda sync: Base.metadata.create_all(sync, tables=list(_TABLES), checkfirst=True))
        migrated = await migrate_product_state(db, now=moment, default_persona=default_persona)
        await initialize_exchanges(db, now=moment)
        return migrated
