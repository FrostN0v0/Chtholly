"""Existing scopes never inherit the new-scope participation default."""

from __future__ import annotations

from pathlib import Path
from datetime import datetime, timedelta

import pytest
import pytest_asyncio
from arclet.entari.config import EntariConfig

if not hasattr(EntariConfig, "instance"):
    EntariConfig.instance = EntariConfig.load(Path(__file__).resolve().parents[1] / "entari.full.example.yml")

from sqlalchemy import select
from entari_plugin_database import Base
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from plugins.llm_chat.models import ChatScope, MigrationState, ScopePersonaSelection
from plugins.llm_chat.companion.models import CompanionMode
from plugins.llm_chat.scope_policy_models import ScopePolicy
from plugins.llm_chat.product_migration import initialize_product_store
from plugins.llm_chat.scope_policy_migration import MIGRATION_KEY, migrate_scope_policies

AT = datetime(2026, 11, 6, 12)


@pytest_asyncio.fixture
async def policy_db():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    try:
        yield factory
    finally:
        await engine.dispose()


async def seed_scopes(db):
    scopes = [
        ChatScope(platform="test", account_id="bot", channel_id=name)
        for name in ("missing", "normal", "companion")
    ]
    db.add_all(scopes)
    await db.flush()
    db.add(ScopePersonaSelection(scope_id=scopes[0].id, persona_key="selected"))
    for scope, mode in zip(scopes[1:], ("normal", "companion"), strict=True):
        db.add(
            CompanionMode(
                scope_id=scope.id,
                mode=mode,
                revision=7,
                persona_key="prior-role",
                context_revision=4,
                next_review_at=AT + timedelta(hours=2),
                review_token="old-lease-" + mode,
                review_deadline=AT + timedelta(minutes=1),
                updated_at=AT - timedelta(days=1),
            )
        )
    await db.flush()
    return scopes


@pytest.mark.asyncio
async def test_product_migration_preserves_permissions_role_schedule_and_invalidates_old_leases(policy_db):
    async with policy_db() as db, db.begin():
        scopes = await seed_scopes(db)
    assert await initialize_product_store("default-role", session_factory=policy_db, now=AT)
    async with policy_db() as db:
        policies = list((await db.scalars(select(ScopePolicy).order_by(ScopePolicy.scope_id))).all())
        assert [(row.participation, row.proactive_contact) for row in policies] == [
            ("directed", False), ("directed", False), ("ambient", True)
        ]
        assert policies[0].persona_key == "selected"
        for row in policies[1:]:
            assert row.persona_key == "prior-role"
            assert row.revision == 8
            assert row.context_revision == 4
            assert row.next_review_at == AT + timedelta(hours=2)
            assert row.review_token is None
            assert row.review_deadline is None
        historical = await db.get(CompanionMode, scopes[2].id)
        assert historical is not None
        assert historical.revision == 7
        assert historical.review_token == "old-lease-companion"
        assert historical.updated_at == AT - timedelta(days=1)

    async with policy_db() as db, db.begin():
        existing = await db.get(ScopePolicy, scopes[0].id)
        assert existing is not None
        existing.participation = "followup"
        existing.revision += 1
        new_scope = ChatScope(platform="test", account_id="bot", channel_id="created-after-migration")
        db.add(new_scope)
        await db.flush()
        assert await migrate_scope_policies(db, now=AT + timedelta(days=1), default_persona="changed") == 0
    async with policy_db() as db:
        existing = await db.get(ScopePolicy, scopes[0].id)
        assert existing is not None
        assert existing.participation == "followup"
        assert await db.get(ScopePolicy, new_scope.id) is None


@pytest.mark.asyncio
async def test_scope_migration_rolls_back_with_the_owning_product_transaction(policy_db):
    async with policy_db() as db, db.begin():
        await seed_scopes(db)
    async def fail_later():
        async with policy_db() as db, db.begin():
            await migrate_scope_policies(db, now=AT, default_persona="default-role")
            raise RuntimeError("later migration failed")

    with pytest.raises(RuntimeError, match="later migration failed"):
        await fail_later()
    async with policy_db() as db:
        assert (await db.scalars(select(ScopePolicy))).all() == []
        assert await db.get(MigrationState, MIGRATION_KEY) is None
    async with policy_db() as db, db.begin():
        assert await migrate_scope_policies(db, now=AT, default_persona="default-role") == 3
