"""One transaction owns factual-memory and passive scope-policy cutover."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from collections.abc import Callable

from sqlalchemy.ext.asyncio import AsyncSession
from entari_plugin_database import Base

from .models import MigrationState
from .memory.models import OWNED_TABLES as MEMORY_TABLES
from .memory.migration import migrate_memory_evidence
from .db import transaction
from .scope_policy_models import ScopePolicy, ScopeChannelKind, ScopeModelSelection
from .legacy_evidence_schema import migrate_evidence_identity
from .scope_policy_migration import migrate_scope_policies
from .participant_exchanges import initialize_exchanges

MIGRATION_KEY = "product_domains_v2"
_TABLES = (*MEMORY_TABLES, ScopePolicy.__table__, ScopeChannelKind.__table__, ScopeModelSelection.__table__)


async def migrate_product_state(db: AsyncSession, *, now: datetime, default_persona: str) -> bool:
    """The caller owns the transaction and serializes startup against live writers."""

    marker = await db.get(MigrationState, MIGRATION_KEY)
    if marker is not None and marker.status != "completed":
        raise RuntimeError("Product state migration has an incomplete marker")
    moment = now.replace(tzinfo=UTC) if now.tzinfo is None else now.astimezone(UTC)
    stored_at = moment.replace(tzinfo=None)
    scopes = await migrate_scope_policies(db, now=stored_at, default_persona=default_persona)
    if marker is not None:
        return bool(scopes)
    evidence = await migrate_memory_evidence(db, stored_at)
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

    moment = now or datetime.now(UTC)
    async with transaction(session_factory) as db:
        connection = await db.connection()
        await connection.run_sync(migrate_evidence_identity)
        await connection.run_sync(lambda sync: Base.metadata.create_all(sync, tables=list(_TABLES), checkfirst=True))
        migrated = await migrate_product_state(db, now=moment, default_persona=default_persona)
        await initialize_exchanges(db, now=moment)
        return migrated
