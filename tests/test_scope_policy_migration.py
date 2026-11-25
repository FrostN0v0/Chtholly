"""Existing scopes never inherit the new-scope participation default."""

from __future__ import annotations

from pathlib import Path
from datetime import datetime, timedelta

import pytest
import pytest_asyncio
from arclet.entari.config import EntariConfig

if not hasattr(EntariConfig, "instance"):
    EntariConfig.instance = EntariConfig.load(Path(__file__).resolve().parents[1] / "entari.full.example.yml")

from sqlalchemy import inspect, select, text
from entari_plugin_database import Base
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from plugins.llm_chat.models import ChatScope, MigrationState, ReminderTask, ScopePersonaSelection
from plugins.llm_chat.legacy_companion_models import CompanionContact, CompanionMode, LegacyCompanionBase
from plugins.llm_chat.participant_exchange_models import ParticipantExchange
from plugins.llm_chat.participant_exchanges import begin_exchange, can_follow, settle_exchange
from plugins.llm_chat.scope_policy_models import ScopePolicy
from plugins.llm_chat.product_migration import initialize_product_store
from plugins.llm_chat.scope_policy_migration import MIGRATION_KEY, migrate_scope_policies
from plugins.llm_chat.scope_policy_store import ensure_scope_policy, load_scope_policy, update_scope_policy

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
async def test_pre_v1_migration_preserves_personas_and_leaves_old_modes_untouched(policy_db):
    async with policy_db() as db, db.begin():
        connection = await db.connection()
        await connection.run_sync(CompanionMode.__table__.create)
        scopes = await seed_scopes(db)
    assert await initialize_product_store("default-role", session_factory=policy_db, now=AT)
    async with policy_db() as db:
        policies = list((await db.scalars(select(ScopePolicy).order_by(ScopePolicy.scope_id))).all())
        assert [row.participation for row in policies] == ["directed", "directed", "directed"]
        assert policies[0].persona_key == "selected"
        for row in policies[1:]:
            assert row.persona_key == "prior-role"
            assert row.revision == 8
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
        db.add_all(ChatScope(platform="test", account_id="bot", channel_id=str(i)) for i in range(3))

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


@pytest.mark.asyncio
async def test_fresh_db_creates_only_live_schema_and_defaults_new_scopes_to_followup(policy_db):
    assert await initialize_product_store("default-role", session_factory=policy_db, now=AT)
    async with policy_db() as db, db.begin():
        connection = await db.connection()
        assert not await connection.run_sync(
            lambda conn: any(inspect(conn).has_table(name) for name in LegacyCompanionBase.metadata.tables)
        )
        scope = ChatScope(platform="test", account_id="bot", channel_id="new")
        db.add(scope)
        await db.flush()
        policy = await ensure_scope_policy(db, scope, "default-role", now=AT)
        assert policy.participation == "followup"
        assert policy.revision == 0
    assert not await initialize_product_store("changed", session_factory=policy_db, now=AT)
    async with policy_db() as db:
        assert await load_scope_policy(db, scope.id) == policy


@pytest.mark.asyncio
async def test_v1_cutover_preserves_explicit_choices_but_cannot_reclaim_old_sends_or_followups(policy_db):
    async with policy_db() as db, db.begin():
        connection = await db.connection()
        await connection.run_sync(CompanionContact.__table__.create)
        # The deployed v1 schema requires its old contact columns on INSERT.
        await db.execute(text("""
            CREATE TABLE chat_scope_policies (
                scope_id INTEGER PRIMARY KEY, participation TEXT NOT NULL, proactive_contact BOOLEAN NOT NULL,
                revision INTEGER NOT NULL, persona_key TEXT NOT NULL, context_revision INTEGER NOT NULL,
                next_review_at DATETIME, review_token TEXT, review_deadline DATETIME, updated_at DATETIME NOT NULL
            )
        """))
        ambient, followup, directed = scopes = [
            ChatScope(platform="test", account_id="bot", channel_id=kind)
            for kind in ("ambient", "followup", "directed")
        ]
        db.add_all(scopes)
        await db.flush()
        db.add(ScopePersonaSelection(scope_id=followup.id, persona_key="selected-role"))
        db.add_all([
            MigrationState(key="scope_policy_v1", status="completed", details_json='{"last_legacy_scope_id":3}'),
            MigrationState(key="product_domains_v1", status="completed"),
            MigrationState(key="fact_memory_v1", status="completed", details_json='{"cutover_turn_id":0}'),
        ])
        await db.execute(text("""
            INSERT INTO chat_scope_policies VALUES (:scope_id, :kind, 1, 11, 'old-role', 3, :now, 'old-lease', :now, :now)
        """), [{"scope_id": scope.id, "kind": scope.channel_id, "now": AT} for scope in scopes])
        db.add(ParticipantExchange(
            scope_id=followup.id, platform_user_id="alice", exchange_ref="old-exchange", revision=2,
            policy_revision=11, participation="followup", persona_key="selected-role", status="listening",
        ))
        db.add(CompanionContact(
            attempt_ref="old-contact", scope_id=ambient.id, persona_key="old-role", policy_revision=11,
            context_revision=3, origin_review_token="old-lease", member_ref="member", member_version=0,
            user_id="alice", platform_user_id="alice", display_name="Alice", proposal_key="old", identity="old",
            proposal_json="{}", limits_json="{}", budget_day="2026-11-06", lease_token="old-contact-lease",
            lease_deadline=AT + timedelta(hours=1), status="active", created_at=AT,
        ))
        db.add(ReminderTask(
            task_ref="delegated-reminder", account_id="bot", source_scope_id=ambient.id, unified_user_id="alice",
            origin="user", goal="Water the plants", due_at=AT + timedelta(hours=2),
        ))

    assert await initialize_product_store("default-role", session_factory=policy_db, now=AT)
    async with policy_db() as db:
        rows = [await load_scope_policy(db, scope.id) for scope in scopes]
        assert [(row.participation, row.revision, row.persona_key) for row in rows] == [
            ("directed", 12, "old-role"), ("followup", 12, "selected-role"), ("directed", 12, "old-role"),
        ]
        assert not await can_follow(db, followup.id, "alice", rows[1])
        contact = await db.get(CompanionContact, "old-contact")
        assert (contact.status, contact.lease_token, contact.lease_deadline) == (
            "active", "old-contact-lease", AT + timedelta(hours=1),
        )
        reminder = await db.scalar(select(ReminderTask).where(ReminderTask.task_ref == "delegated-reminder"))
        assert (reminder.origin, reminder.status, reminder.goal) == ("user", "active", "Water the plants")
        assert await db.scalar(text("SELECT review_token FROM chat_scope_policies WHERE scope_id = :scope"),
                               {"scope": ambient.id}) == "old-lease"

    claim = await begin_exchange(rows[1], "alice", 42, session_factory=policy_db)
    assert claim is not None and claim.exchange_ref != "old-exchange"
    await settle_exchange(claim, status="completed", confirmed=1, attempts=1, session_factory=policy_db)
    async with policy_db() as db:
        assert await can_follow(db, followup.id, "alice", rows[1])
        assert not await can_follow(db, followup.id, "bob", rows[1])
    updated = await update_scope_policy(
        ambient.id, expected_revision=rows[0].revision, participation="followup", persona_key="old-role",
        session_factory=policy_db, now=AT,
    )
    assert updated.revision == 13
    assert not await initialize_product_store("changed", session_factory=policy_db, now=AT)
    async with policy_db() as db:
        assert await load_scope_policy(db, ambient.id) == updated
        assert await can_follow(db, followup.id, "alice", rows[1])
