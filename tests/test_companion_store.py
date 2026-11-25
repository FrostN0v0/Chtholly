"""Deterministic actual-SQLite invariants for autonomous companion persistence."""

from __future__ import annotations

from types import SimpleNamespace
import asyncio
import json
from pathlib import Path
from datetime import datetime, timezone, timedelta
from hashlib import sha256
from dataclasses import asdict, replace

import pytest
from sqlalchemy import func, select
from arclet.entari.config import EntariConfig
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from companion_helpers import set_policy

if not hasattr(EntariConfig, "instance"):
    EntariConfig.instance = EntariConfig.load(Path(__file__).resolve().parents[1] / "entari.full.example.yml")

from entari_plugin_database import Base

from utils.companion_core import (
    AttentionUpdate,
    CompanionLimits,
    ContactProposal,
    ReflectionProposal,
)
from plugins.llm_chat.models import (
    AgentTurn,
    ChatScope,
    ReminderTask,
    UserRelation,
    ContextSession,
    ReminderPreference,
    ScopePersonaSelection,
)
from plugins.llm_chat.companion import store
from plugins.llm_chat.scope_policy_models import ScopePolicy
from plugins.llm_chat.companion.migration import migrate_contact_state
from plugins.llm_chat.companion.types import ReviewClaim, CommittedReview, CompanionConflict, CompanionCorruptState
from plugins.llm_chat.companion.models import (
    CompanionLife,
    CompanionLifeRecord,
    CompanionMode,
    CompanionReview,
    CompanionContact,
    CompanionAttention,
    ContactReview,
    CompanionChatEvidence,
)

UTC = timezone.utc
NOW = datetime(2026, 10, 10, 2, 0, tzinfo=UTC)
LIMITS = CompanionLimits()


@pytest.fixture
async def companion_db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'companion.db'}", connect_args={"timeout": 15})
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with engine.begin() as connection:
        tables = [table for table in Base.metadata.sorted_tables if not table.name.startswith("chat_companion_")]
        await connection.run_sync(lambda conn: Base.metadata.create_all(conn, tables=tables))
    monkeypatch.setattr(store, "get_session", factory)
    async with factory() as db, db.begin():
        db.add_all(
            [
                ChatScope(id=1, platform="qq", account_id="bot", channel_id="group1"),
                ChatScope(id=2, platform="qq", account_id="bot", channel_id="group2"),
                ScopePersonaSelection(scope_id=1, persona_key="alice"),
                ScopePersonaSelection(scope_id=2, persona_key="alice"),
                ReminderTask(
                    task_ref="existing-reminder",
                    account_id="bot",
                    unified_user_id="explicit-user",
                    goal="Existing explicit reminder",
                    due_at=NOW.replace(tzinfo=None),
                ),
                ReminderPreference(account_id="bot", unified_user_id="explicit-user", enabled=False),
                UserRelation(user_id="u1", channel_id="group1", affection=42.0, trust=53.0),
            ]
        )
    await store.initialize_store(now=NOW)
    try:
        yield SimpleNamespace(engine=engine, factory=factory)
    finally:
        await engine.dispose()


async def turn(database, *, scope=1, user="u1", at=NOW, purpose="chat", trigger="message", status="completed"):
    async with database.factory() as db, db.begin():
        sequence = (
            await db.scalar(select(func.max(ContextSession.sequence)).where(ContextSession.scope_id == scope)) or 0
        ) + 1
        session = ContextSession(scope_id=scope, sequence=sequence, purpose=purpose)
        db.add(session)
        await db.flush()
        row = AgentTurn(
            session_id=session.id,
            sequence=1,
            user_id=user,
            user_name=user,
            trigger_kind=trigger,
            status=status,
            created_at=(at - timedelta(seconds=1)).replace(tzinfo=None),
            finished_at=at.replace(tzinfo=None) if status != "running" else None,
        )
        db.add(row)
        await db.flush()
        return row.id


async def enable_member(database, *, scope=1, user="u1", platform_user="p1", at=NOW - timedelta(minutes=10), real=True):
    await set_policy(scope, persona_key="alice", now=at)
    if not real:
        return await store.register_member(
            scope,
            "alice",
            user_id=user,
            platform_user_id=platform_user,
            display_name=user,
            now=at,
        )
    turn_id = await turn(database, scope=scope, user=user, at=at)
    return await store.record_chat(
        scope,
        "alice",
        user_id=user,
        platform_user_id=platform_user,
        display_name=user,
        turn_id=turn_id,
        now=at,
    )


def proposal(member, key="chat-1", *, purpose="free_chat", evidence=(), topic="A quiet conversation"):
    return ContactProposal(
        member_ref=member.member_ref,
        key=key,
        purpose=purpose,
        topic=topic,
        reason="A natural opportunity to talk",
        evidence_turn_ids=list(evidence),
    )


async def review_for_contact(database, member, p, *, at=NOW):
    async with database.factory() as db, db.begin():
        policy = await db.get(ScopePolicy, member.scope_id)
        if policy is None or not policy.proactive_contact or policy.persona_key != member.persona_key:
            return None
        active = await db.get(ContactReview, policy.review_token) if policy.review_token else None
        if active is not None and active.status == "active" and active.lease_deadline > at.replace(tzinfo=None):
            claim = ReviewClaim(
                active.scope_id,
                active.persona_key,
                active.policy_revision,
                active.context_revision,
                active.lease_token,
                active.lease_deadline.replace(tzinfo=UTC),
            )
        else:
            claim = None
            policy.next_review_at = at.replace(tzinfo=None)
    if claim is None:
        claim = await store.claim_review(member.scope_id, member.persona_key, now=at, daily_limit=48)
    assert claim is not None
    committed = await store.finish_review(
        claim,
        ReflectionProposal(contact=p),
        now=at,
        next_review_at=at + timedelta(hours=1),
    )
    assert isinstance(committed, CommittedReview)
    assert committed.review_ref != claim.lease_token
    return committed


async def contact(
    database, member, *, at=NOW, key="chat-1", topic="A quiet conversation", limits=LIMITS, lease_seconds=300
):
    p = proposal(member, key, topic=topic)
    origin = await review_for_contact(database, member, p, at=at)
    if origin is None:
        return None
    claim = await store.claim_contact(
        member.scope_id,
        member.persona_key,
        member.member_ref,
        p,
        origin=origin,
        now=at,
        limits=limits,
        lease_seconds=lease_seconds,
    )
    if claim is not None:
        native_id = await turn(
            database,
            scope=member.scope_id,
            user=member.user_id,
            at=at,
            purpose="companion",
            trigger="autonomous",
            status="running",
        )
        assert await store.bind_contact_turn(claim, native_id, now=at)
    return claim


@pytest.mark.asyncio
async def test_normal_reads_do_not_create_state_or_seed_evidence(companion_db):
    mode = await store.get_scope_policy(1, session_factory=companion_db.factory)
    assert mode.participation == "followup"
    assert not mode.proactive_contact
    assert mode.revision == 0
    assert await store.read_companion_context(1, "alice", "u1", session_factory=companion_db.factory) is None
    assert (
        await store.register_member(1, "alice", user_id="u1", platform_user_id="p1", display_name="One", now=NOW)
        is None
    )
    assert (
        await store.record_chat(
            1, "alice", user_id="u1", platform_user_id="p1", display_name="One", turn_id=999, now=NOW
        )
        is None
    )
    assert await store.due_scopes(now=NOW) == ()
    async with companion_db.factory() as db:
        assert await db.scalar(select(func.count()).select_from(ScopePolicy)) == 0
        assert await db.scalar(select(func.count()).select_from(CompanionLife)) == 0
        assert (
            await db.get(ReminderTask, (await db.scalar(select(ReminderTask.id))))
        ).goal == "Existing explicit reminder"
        assert (await db.get(ReminderPreference, ("bot", "explicit-user"))).enabled is False


@pytest.mark.asyncio
async def test_policy_noop_and_off_invalidate_without_erasing_attention(companion_db):
    member = await enable_member(companion_db)
    first = await store.get_scope_policy(1)
    review = await store.claim_review(1, "alice", now=NOW)
    assert review is not None
    same = await set_policy(1, persona_key="alice", now=NOW + timedelta(seconds=1))
    assert same == first
    concern = AttentionUpdate(
        member_ref=member.member_ref, key="exam", kind="concern", summary="Awaiting an exam result",
        status="open", evidence_turn_ids=[member.last_turn_id],
    )
    assert await store.finish_review(
        review, ReflectionProposal(attention=[concern]), now=NOW, next_review_at=NOW + timedelta(hours=1)
    )
    claim = await contact(companion_db, member)
    assert claim is not None
    before_off = await store.get_scope_policy(1)
    off = await set_policy(
        1, proactive_contact=False, persona_key="alice", now=NOW + timedelta(seconds=2),
        expected_revision=first.revision,
    )
    assert off.revision == first.revision + 1
    assert not off.proactive_contact
    assert await store.due_scopes(now=NOW + timedelta(days=1)) == ()
    assert not await store.record_transport_started(claim, now=NOW + timedelta(seconds=3))
    assert (await store.read_contact_history(1, "alice"))[0]["status"] == "cancelled"
    assert await store.read_companion_context(1, "alice", "u1") is None
    restored = await set_policy(1, persona_key="alice", now=NOW + timedelta(minutes=20))
    assert restored.proactive_contact
    assert restored.next_review_at == before_off.next_review_at
    context = await store.read_companion_context(1, "alice", "u1")
    assert context["attention"] == [concern.model_dump(mode="json")]
    assert "life" not in context
    assert await store.finish_review(review, ReflectionProposal(), now=NOW, next_review_at=NOW) is None
    with pytest.raises(CompanionConflict):
        await set_policy(1, persona_key="alice", now=NOW, expected_revision=first.revision)


@pytest.mark.asyncio
async def test_scope_and_persona_attention_are_private_and_policy_switch_fences(companion_db):
    member = await enable_member(companion_db)
    review = await store.claim_review(1, "alice", now=NOW)
    concern = AttentionUpdate(
        member_ref=member.member_ref, key="exam", kind="concern", summary="Alice's private topic",
        status="open", evidence_turn_ids=[member.last_turn_id],
    )
    assert await store.finish_review(
        review, ReflectionProposal(attention=[concern]), now=NOW, next_review_at=NOW + timedelta(minutes=10)
    )
    later = NOW + timedelta(minutes=10)
    stale = await store.claim_review(1, "alice", now=later)
    assert stale is not None
    async with companion_db.factory() as db, db.begin():
        (await db.get(ScopePersonaSelection, 1)).persona_key = "bob"
    rebound = await set_policy(1, persona_key="bob", now=later)
    assert rebound.revision > stale.policy_revision
    assert await store.finish_review(stale, ReflectionProposal(), now=later, next_review_at=later) is None
    bob = await store.claim_review(1, "bob", now=later)
    assert bob is not None
    assert await store.finish_review(bob, ReflectionProposal(), now=later, next_review_at=later)
    assert await store.read_companion_context(2, "bob", "u1") is None
    assert await store.read_companion_context(1, "alice", "u1") is None
    assert (await store.read_companion_context(1, "bob", "u1"))["attention"] == []
    async with companion_db.factory() as db:
        retained = await db.get(CompanionAttention, (1, "alice", member.member_ref, "exam"))
        assert json.loads(retained.state_json) == concern.model_dump(mode="json")
    await set_policy(2, persona_key="bob", now=NOW)
    assert await store.claim_review(2, "bob", now=NOW) is None


@pytest.mark.asyncio
async def test_real_chat_is_idempotent_neutral_feedback_and_late_review_loses(companion_db):
    member = await enable_member(companion_db)
    before = await store.get_scope_policy(1)
    review = await store.claim_review(1, "alice", now=NOW)
    native_id = await turn(companion_db, at=NOW)
    changed = await store.record_chat(
        1,
        "alice",
        user_id="u1",
        platform_user_id="p1",
        display_name="Updated",
        turn_id=native_id,
        now=NOW,
    )
    after = await store.get_scope_policy(1)
    replay = await store.record_chat(
        1,
        "alice",
        user_id="u1",
        platform_user_id="p1",
        display_name="Ignored replay",
        turn_id=native_id,
        now=NOW + timedelta(minutes=1),
    )
    assert changed == replay
    assert changed.version == member.version + 1
    assert changed.last_turn_id == native_id
    assert changed.last_user_at == NOW
    assert after.context_revision == before.context_revision + 1
    assert await store.get_scope_policy(1) == after
    assert not await store.finish_review(
        review, ReflectionProposal(), now=NOW, next_review_at=NOW
    )
    assert not await store.fail_review(review, now=NOW, retry_at=NOW + timedelta(minutes=1), reason="late_interruption")
    grace_due = NOW + timedelta(minutes=5)
    before_grace = grace_due - timedelta(seconds=1)
    assert await store.due_scopes(now=before_grace) == ()
    assert await store.claim_review(1, "alice", now=before_grace) is None
    assert tuple(mode.scope_id for mode in await store.due_scopes(now=grace_due)) == (1,)
    replacement = await store.claim_review(1, "alice", now=grace_due)
    assert replacement is not None
    snapshot = await store.load_reflection(replacement, now=grace_due)
    assert snapshot.members == (changed,)
    assert set(snapshot.member_turn_ids[changed.member_ref]) == {native_id, member.last_turn_id}
    async with companion_db.factory() as db:
        relation = await db.get(UserRelation, ("u1", "group1"))
        assert (relation.affection, relation.trust) == (42.0, 53.0)
        assert await db.scalar(select(func.count()).select_from(CompanionChatEvidence)) == 2
        assert (await db.get(ContactReview, review.lease_token)).status == "cancelled"


@pytest.mark.asyncio
@pytest.mark.parametrize("scheduled_minutes", [60, 180])
async def test_completed_chats_preserve_later_review_without_spending_reservations(companion_db, scheduled_minutes):
    member = await enable_member(companion_db)
    first = await store.claim_review(1, "alice", now=NOW)
    scheduled_at = NOW + timedelta(minutes=scheduled_minutes)
    assert await store.finish_review(first, ReflectionProposal(), now=NOW, next_review_at=scheduled_at)
    before = await store.get_scope_policy(1)
    turn_ids = [member.last_turn_id]
    for minute in (1, 10, 30):
        chatted_at = NOW + timedelta(minutes=minute)
        native_id = await turn(companion_db, at=chatted_at)
        turn_ids.append(native_id)
        updated = await store.record_chat(
            1, "alice", user_id="u1", platform_user_id="p1", display_name="One", turn_id=native_id, now=chatted_at
        )
        assert updated.last_turn_id == native_id
        assert (await store.get_scope_policy(1)).next_review_at == scheduled_at
        quiet_at = chatted_at + timedelta(minutes=5)
        assert await store.due_scopes(now=quiet_at) == ()
        assert await store.claim_review(1, "alice", now=quiet_at) is None
    after = await store.get_scope_policy(1)
    assert after.context_revision == before.context_revision + 3
    assert updated.version == member.version + 3
    assert tuple(mode.scope_id for mode in await store.due_scopes(now=scheduled_at)) == (1,)
    next_claim = await store.claim_review(1, "alice", now=scheduled_at)
    assert next_claim is not None
    snapshot = await store.load_reflection(next_claim, now=scheduled_at)
    assert set(snapshot.member_turn_ids[member.member_ref]) == set(turn_ids)
    async with companion_db.factory() as db:
        assert await db.scalar(select(func.count()).select_from(ContactReview)) == 2
        assert await db.scalar(select(func.count()).select_from(CompanionChatEvidence)) == 4


@pytest.mark.asyncio
@pytest.mark.parametrize("scheduled_minutes", [None, -30, 0, 2])
async def test_completed_chat_defers_unscheduled_or_near_due_review_through_quiet_grace(
    companion_db, scheduled_minutes
):
    await enable_member(companion_db)
    async with companion_db.factory() as db, db.begin():
        mode = await db.get(ScopePolicy, 1)
        mode.next_review_at = (
            (NOW + timedelta(minutes=scheduled_minutes)).replace(tzinfo=None) if scheduled_minutes is not None else None
        )
    native_id = await turn(companion_db)
    await store.record_chat(
        1, "alice", user_id="u1", platform_user_id="p1", display_name="One", turn_id=native_id, now=NOW
    )
    grace_due = NOW + timedelta(minutes=5)
    before_grace = grace_due - timedelta(seconds=1)
    assert await store.due_scopes(now=before_grace) == ()
    assert await store.claim_review(1, "alice", now=before_grace) is None
    assert tuple(mode.scope_id for mode in await store.due_scopes(now=grace_due)) == (1,)
    assert await store.claim_review(1, "alice", now=grace_due) is not None


@pytest.mark.asyncio
async def test_registered_actor_has_no_fabricated_completed_turn(companion_db):
    member = await enable_member(companion_db, real=False)
    assert member.last_turn_id == 0
    assert member.version == 0
    claim = await store.claim_review(1, "alice", now=NOW)
    snapshot = await store.load_reflection(claim, now=NOW)
    assert snapshot.member_turn_ids[member.member_ref] == ()
    with pytest.raises(TypeError):
        snapshot.member_turn_ids["new"] = (1,)
    with pytest.raises(CompanionConflict):
        await store.finish_review(
            claim,
            ReflectionProposal(contact=proposal(member, purpose="check_in")),
            now=NOW,
            next_review_at=NOW + timedelta(hours=1),
        )
    assert await contact(companion_db, member) is not None


@pytest.mark.asyncio
async def test_review_contention_budget_and_sparse_rearm_without_contact(companion_db):
    await set_policy(1, persona_key="alice", now=NOW)
    claims = await asyncio.gather(*[store.claim_review(1, "alice", now=NOW, daily_limit=1) for _ in range(4)])
    winners = [claim for claim in claims if claim is not None]
    assert len(winners) == 1
    assert await store.finish_review(
        winners[0], ReflectionProposal(), now=NOW, next_review_at=NOW + timedelta(hours=2)
    )
    assert (await store.get_scope_policy(1)).next_review_at == NOW + timedelta(hours=2)
    assert await store.claim_review(1, "alice", now=NOW + timedelta(hours=2), daily_limit=1) is None
    mode = await store.get_scope_policy(1)
    assert mode.proactive_contact
    assert mode.next_review_at == datetime(2026, 10, 10, 16, tzinfo=UTC)
    for hour in (3, 6):
        chatted_at = NOW + timedelta(hours=hour)
        native_id = await turn(companion_db, at=chatted_at)
        await store.record_chat(
            1, "alice", user_id="u1", platform_user_id="p1", display_name="One", turn_id=native_id, now=chatted_at
        )
        assert (await store.get_scope_policy(1)).next_review_at == mode.next_review_at
        quiet_at = chatted_at + timedelta(minutes=5)
        assert await store.due_scopes(now=quiet_at) == ()
        assert await store.claim_review(1, "alice", now=quiet_at, daily_limit=1) is None
    async with companion_db.factory() as db:
        assert await db.scalar(select(func.count()).select_from(ContactReview)) == 1
        assert await db.scalar(select(func.count()).select_from(CompanionChatEvidence)) == 2
    next_claim = await store.claim_review(1, "alice", now=mode.next_review_at, daily_limit=1)
    assert next_claim is not None
    assert await store.fail_review(
        next_claim,
        now=mode.next_review_at,
        retry_at=mode.next_review_at + timedelta(minutes=5),
        reason="provider_failed",
    )
    assert (await store.get_scope_policy(1)).proactive_contact


@pytest.mark.asyncio
@pytest.mark.parametrize("scheduled_minutes", [1, 2880])
async def test_configured_review_values_reach_store_without_clamping(companion_db, scheduled_minutes):
    member = await enable_member(companion_db, at=NOW - timedelta(days=364))
    members = await store.read_members(1, "alice", now=NOW, member_idle_days=365)
    assert [item.member_ref for item in members] == [member.member_ref]
    claim = await store.claim_review(1, "alice", now=NOW, lease_seconds=7200, daily_limit=100)
    assert claim is not None
    assert claim.lease_deadline == NOW + timedelta(seconds=7200)
    snapshot = await store.load_reflection(claim, now=NOW, member_idle_days=365)
    assert [item.member_ref for item in snapshot.members] == [member.member_ref]
    due = NOW + timedelta(minutes=scheduled_minutes)
    assert await store.finish_review(claim, ReflectionProposal(), now=NOW, next_review_at=due)
    assert (await store.get_scope_policy(1)).next_review_at == due
    assert await store.due_scopes(now=due - timedelta(microseconds=1)) == ()
    assert [item.scope_id for item in await store.due_scopes(now=due)] == [1]
    retry_claim = await store.claim_review(1, "alice", now=due, daily_limit=100)
    assert retry_claim is not None
    retry_at = due + timedelta(minutes=2880)
    assert await store.fail_review(retry_claim, now=due, retry_at=retry_at, reason="provider_failed")
    assert (await store.get_scope_policy(1)).next_review_at == retry_at


@pytest.mark.asyncio
async def test_configured_contact_limits_and_long_leases_round_trip_and_remain_enforced(companion_db):
    member = await enable_member(companion_db, at=NOW - timedelta(days=364))
    limits = CompanionLimits(
        request_timeout=600,
        reflection_interval_minutes=2880,
        daily_reflections=100,
        daily_contacts=100,
        contact_interval_minutes=1,
        member_idle_days=365,
        input_chars=200000,
        output_tokens=32768,
    )
    claim = await contact(companion_db, member, limits=limits, lease_seconds=7200)
    assert claim is not None
    assert claim.lease_deadline == NOW + timedelta(seconds=7200)
    assert await store.renew_contact(claim, now=NOW, lease_seconds=10800)
    async with companion_db.factory() as db:
        row = await db.get(CompanionContact, claim.attempt_ref)
        assert row.lease_deadline == (NOW + timedelta(seconds=10800)).replace(tzinfo=None)
        assert json.loads(row.limits_json) == asdict(limits)
    assert await store.record_transport_started(claim, now=NOW)
    await store.record_receipts(claim, ["configured-contact"], now=NOW)
    assert await store.finish_contact(claim, status="delivered", now=NOW)
    assert await contact(companion_db, member, at=NOW + timedelta(seconds=59), key="too-soon", limits=limits) is None
    assert await contact(
        companion_db,
        member,
        at=NOW + timedelta(minutes=1),
        key="new-topic",
        topic="A new shared song",
        limits=limits,
    ) is not None


@pytest.mark.asyncio
async def test_contact_contention_exact_targets_and_preferences(companion_db):
    member = await enable_member(companion_db)
    p = proposal(member)
    origin = await review_for_contact(companion_db, member, p)
    claims = await asyncio.gather(
        *[
            store.claim_contact(1, "alice", member.member_ref, p, origin=origin, now=NOW, limits=LIMITS)
            for _ in range(3)
        ]
    )
    assert len([claim for claim in claims if claim is not None]) == 1
    winner = next(claim for claim in claims if claim)
    assert winner.user_id == "u1"
    assert winner.platform_user_id == "p1"
    assert not await store.contact_valid(replace(winner, platform_user_id="p2"), now=NOW)
    assert await store.finish_contact(winner, status="cancelled", now=NOW)
    async with companion_db.factory() as db, db.begin():
        db.add(ReminderPreference(account_id="bot", unified_user_id="u1", enabled=False))
    assert await store.read_members(1, "alice", now=NOW) == ()
    with pytest.raises(CompanionConflict):
        await review_for_contact(companion_db, member, proposal(member, "other"))
    async with companion_db.factory() as db:
        assert (
            await db.scalar(select(ReminderTask).where(ReminderTask.task_ref == "existing-reminder"))
        ).status == "active"


@pytest.mark.asyncio
async def test_quiet_grace_idle_and_active_day_budget(companion_db):
    member = await enable_member(companion_db)
    assert await contact(companion_db, member, at=NOW + timedelta(hours=13)) is None
    assert await contact(companion_db, member, at=member.last_user_at + timedelta(minutes=4)) is None
    assert await contact(companion_db, member, at=NOW + timedelta(days=15)) is None
    claim = await contact(companion_db, member, limits=replace(LIMITS, daily_contacts=1))
    assert claim is not None
    second = await enable_member(companion_db, user="u2", platform_user="p2")
    # Invalidating an unstarted reservation releases budget; a genuinely new topic can reserve it.
    first = await contact(
        companion_db, member, key="reserved", topic="A new shared album", limits=replace(LIMITS, daily_contacts=1)
    )
    assert first is not None
    assert await contact(companion_db, second, key="second", limits=replace(LIMITS, daily_contacts=1)) is not None
    assert await contact(companion_db, member, key="same-user", limits=replace(LIMITS, daily_contacts=1)) is None


@pytest.mark.asyncio
async def test_off_during_transport_keeps_receipts_and_cannot_send_again(companion_db):
    member = await enable_member(companion_db)
    claim = await contact(companion_db, member)
    assert await store.record_transport_started(claim, now=NOW)
    await set_policy(1, proactive_contact=False, persona_key="alice", now=NOW + timedelta(seconds=1))
    assert not await store.record_transport_started(claim, now=NOW + timedelta(seconds=2))
    await store.record_receipts(claim, ["real-1", "real-2"], now=NOW + timedelta(seconds=3))
    await store.record_receipts(claim, ["real-1", "real-2"], now=NOW + timedelta(seconds=4))
    assert await store.finish_contact(claim, status="delivered", now=NOW + timedelta(seconds=5))
    history = await store.read_contact_history(1, "alice")
    assert history[0]["receipts"] == ("real-1", "real-2")
    assert history[0]["status"] == "delivered"
    with pytest.raises(TypeError):
        history[0]["status"] = "failed"
    try:
        await store.record_receipts(claim, [""], now=NOW)
    except ValueError:
        pass
    else:
        pytest.fail("An empty protocol receipt was accepted")


@pytest.mark.asyncio
async def test_unknown_prefix_recovery_is_terminal_and_unknown_key_never_replayed(companion_db):
    member = await enable_member(companion_db)
    claim = await contact(companion_db, member, lease_seconds=60)
    assert await store.record_transport_started(claim, now=NOW)
    await store.record_receipts(claim, ["first"], now=NOW + timedelta(seconds=1))
    assert await store.record_transport_started(claim, now=NOW + timedelta(seconds=2))
    assert await store.recover_stale(now=NOW + timedelta(minutes=2)) == 1
    history = await store.read_contact_history(1, "alice")
    assert history[0]["status"] == "unknown"
    assert history[0]["receipts"] == ("first",)
    await store.initialize_store(now=NOW + timedelta(minutes=3))
    assert not await store.record_transport_started(claim, now=NOW + timedelta(minutes=3))
    review_at = NOW + timedelta(hours=1)
    review = await store.claim_review(1, "alice", now=review_at)
    assert review is not None
    assert await store.finish_review(
        review,
        ReflectionProposal(),
        now=review_at,
        next_review_at=review_at + timedelta(hours=1),
    )
    # No review epoch, model key, or new topic authorizes another send to an unknown recipient.
    assert await contact(companion_db, member, at=NOW + timedelta(days=1), key="chat-1") is None
    assert await contact(
        companion_db, member, at=NOW + timedelta(days=1), key="renamed", topic="A genuinely different topic"
    ) is None


@pytest.mark.asyncio
async def test_fixed_contact_debounce_and_actual_new_chat_reset(companion_db):
    member = await enable_member(companion_db)
    first = await contact(companion_db, member)
    assert await store.record_transport_started(first, now=NOW)
    await store.record_receipts(first, ["real"], now=NOW)
    assert await store.finish_contact(first, status="delivered", now=NOW)
    assert await contact(companion_db, member, at=NOW + timedelta(minutes=4), key="too-soon") is None
    second = await contact(
        companion_db, member, at=NOW + timedelta(minutes=5), key="different", topic="A new shared song"
    )
    assert second is not None
    assert await store.record_transport_started(second, now=NOW + timedelta(minutes=5))
    await store.record_receipts(second, ["real-2"], now=NOW + timedelta(minutes=5))
    assert await store.finish_contact(second, status="delivered", now=NOW + timedelta(minutes=5))
    chat_time = NOW + timedelta(hours=6, minutes=1)
    native = await turn(companion_db, at=chat_time)
    updated = await store.record_chat(
        1, "alice", user_id="u1", platform_user_id="p1", display_name="u1", turn_id=native, now=chat_time
    )
    assert await contact(companion_db, updated, at=chat_time + timedelta(minutes=5), key="after-real-chat") is not None


@pytest.mark.asyncio
async def test_attention_grounding_and_confirmed_contact_waits_for_real_reply(companion_db):
    member = await enable_member(companion_db)
    other = await enable_member(companion_db, user="u2", platform_user="p2")
    review = await store.claim_review(1, "alice", now=NOW)
    cross_member = ReflectionProposal(
        attention=[
            AttentionUpdate(
                member_ref=member.member_ref,
                key="concern",
                kind="concern",
                summary="An ongoing concern",
                status="open",
                evidence_turn_ids=[other.last_turn_id],
            )
        ],
    )
    with pytest.raises(CompanionConflict):
        await store.finish_review(review, cross_member, now=NOW, next_review_at=NOW)
    assert (await store.load_reflection(review, now=NOW)).attention == ()
    p = proposal(member, "concern", purpose="check_in", evidence=[member.last_turn_id])
    grounded = ReflectionProposal(
        attention=[
            AttentionUpdate(
                member_ref=member.member_ref,
                key="concern",
                kind="concern",
                summary="An ongoing concern",
                status="open",
                evidence_turn_ids=[member.last_turn_id],
            )
        ],
        contact=p,
    )
    committed = await store.finish_review(review, grounded, now=NOW, next_review_at=NOW + timedelta(minutes=10))
    assert committed is not None
    check_in = await store.claim_contact(1, "alice", member.member_ref, p, origin=committed, now=NOW, limits=LIMITS)
    native = await turn(companion_db, purpose="companion", trigger="autonomous", status="running")
    assert await store.bind_contact_turn(check_in, native, now=NOW)
    assert await store.record_transport_started(check_in, now=NOW)
    await store.record_receipts(check_in, ["confirmed"], now=NOW)
    assert await store.finish_contact(check_in, status="delivered", now=NOW)
    own = await store.read_companion_context(1, "alice", "u1")
    assert own["attention"][0]["status"] == "waiting_reply"
    assert (await store.read_companion_context(1, "alice", "u2"))["attention"] == []
    native_reply = await turn(companion_db, at=NOW + timedelta(minutes=1))
    await store.record_chat(
        1,
        "alice",
        user_id="u1",
        platform_user_id="p1",
        display_name="u1",
        turn_id=native_reply,
        now=NOW + timedelta(minutes=1),
    )
    assert (await store.read_companion_context(1, "alice", "u1"))["attention"][0]["status"] == "waiting_reply"


@pytest.mark.asyncio
async def test_reflection_attention_is_a_merge_so_omitted_items_stay_unchanged(companion_db):
    # The reflection prompt asks for attention changes only; replacing state would erase concerns.
    member = await enable_member(companion_db)
    concern = AttentionUpdate(
        member_ref=member.member_ref,
        key="exam",
        kind="concern",
        summary="Preparing for an exam",
        status="open",
        evidence_turn_ids=[member.last_turn_id],
    )
    first = await store.claim_review(1, "alice", now=NOW)
    assert await store.finish_review(
        first,
        ReflectionProposal(attention=[concern]),
        now=NOW,
        next_review_at=NOW + timedelta(minutes=10),
    )
    later = NOW + timedelta(minutes=10)
    second = await store.claim_review(1, "alice", now=later)
    topic = concern.model_copy(update={"key": "music", "kind": "topic", "summary": "Shares new songs"})
    assert await store.finish_review(
        second,
        ReflectionProposal(attention=[topic]),
        now=later,
        next_review_at=later + timedelta(minutes=10),
    )

    attention = {item["key"]: item for item in (await store.read_companion_context(1, "alice", "u1"))["attention"]}
    assert attention["exam"]["status"] == "open"
    assert attention["exam"]["summary"] == "Preparing for an exam"
    assert attention["music"]["kind"] == "topic"


@pytest.mark.asyncio
async def test_corrupt_attention_is_explicit_and_failed_write_rolls_back(companion_db):
    member = await enable_member(companion_db)
    async with companion_db.factory() as db, db.begin():
        db.add(
            CompanionAttention(
                scope_id=1, persona_key="alice", member_ref=member.member_ref, key="exam",
                version=1, state_json='{"unexpected":true}', updated_at=NOW.replace(tzinfo=None),
            )
        )
    with pytest.raises(CompanionCorruptState):
        await store.read_companion_context(1, "alice", "u1")
    claim = await store.claim_review(1, "alice", now=NOW)
    assert claim is not None
    with pytest.raises(CompanionCorruptState):
        await store.load_reflection(claim, now=NOW)
    concern = AttentionUpdate(
        member_ref=member.member_ref, key="exam", kind="concern", summary="An actual concern",
        status="open", evidence_turn_ids=[member.last_turn_id],
    )
    with pytest.raises(CompanionCorruptState):
        await store.finish_review(claim, ReflectionProposal(attention=[concern]), now=NOW, next_review_at=NOW)
    with pytest.raises(CompanionConflict):
        await store.register_member(1, "alice", user_id="other", platform_user_id="p1", display_name="Other", now=NOW)
    async with companion_db.factory() as db:
        row = await db.get(ContactReview, claim.lease_token)
        assert row.status == "active"
        assert row.committed_ref is row.proposal_json is row.proposal_digest is None
        assert (await db.get(CompanionAttention, (1, "alice", member.member_ref, "exam"))).state_json == '{"unexpected":true}'
        assert (await db.get(ScopePolicy, 1)).context_revision == 1
        assert (await store.read_members(1, "alice", now=NOW))[0].member_ref == member.member_ref


@pytest.mark.asyncio
async def test_same_normalized_motive_requires_real_member_state_change_not_review_or_model_key(companion_db):
    member = await enable_member(companion_db)
    claim = await contact(companion_db, member)
    assert await store.record_transport_started(claim, now=NOW)
    await store.record_receipts(claim, ["initial"], now=NOW)
    assert await store.finish_contact(claim, status="delivered", now=NOW)
    later = NOW + timedelta(days=1)
    review = await store.claim_review(1, "alice", now=later)
    assert await store.finish_review(
        review, ReflectionProposal(decision_summary="A new planning decision, not new human evidence"),
        now=later, next_review_at=later + timedelta(minutes=10),
    )
    assert await contact(companion_db, member, at=later) is None
    assert await contact(
        companion_db, member, at=later, key="renamed-by-model", topic="  A QUIET    conversation  "
    ) is None
    changed_at = later + timedelta(hours=1)
    native = await turn(companion_db, at=changed_at)
    changed = await store.record_chat(
        1, "alice", user_id="u1", platform_user_id="p1", display_name="u1", turn_id=native, now=changed_at
    )
    assert changed.version == member.version + 1
    assert await contact(companion_db, changed, at=changed_at + timedelta(minutes=5)) is not None


@pytest.mark.asyncio
@pytest.mark.parametrize("legacy_json", ['{"focus":"An old fictional walk","plans":[]}', '{"unexpected":true}'])
async def test_legacy_life_and_review_history_remain_byte_unchanged_and_absent_from_planning(companion_db, legacy_json):
    await set_policy(1, persona_key="alice", now=NOW)
    moment = (NOW - timedelta(days=1)).replace(tzinfo=None)
    historical_models = (CompanionLife, CompanionLifeRecord, CompanionReview, CompanionMode)
    async with companion_db.factory() as db, db.begin():
        db.add_all([
            CompanionLife(scope_id=1, persona_key="alice", version=17, state_json=legacy_json, updated_at=moment),
            CompanionLifeRecord(scope_id=1, persona_key="alice", kind="event", key="walk", state_json=legacy_json, updated_at=moment),
            CompanionReview(
                lease_token="legacy-completed", scope_id=1, persona_key="alice", mode_revision=7, context_revision=8,
                life_version=16, lease_deadline=moment, budget_day="2026-10-09", status="completed", reason="old-review",
                started_at=moment, finished_at=moment, committed_life_version=17, contact_proposal_json='{"old":"proposal"}',
            ),
            CompanionMode(scope_id=1, mode="companion", revision=7, persona_key="alice", context_revision=8, updated_at=moment),
        ])
    async with companion_db.factory() as db:
        before = {model: list((await db.execute(select(model.__table__))).mappings()) for model in historical_models}
    first = await store.claim_review(1, "alice", now=NOW)
    snapshot = await store.load_reflection(first, now=NOW)
    assert not hasattr(snapshot, "life")
    assert snapshot.policy.proactive_contact
    assert snapshot.attention == ()
    assert await store.finish_review(first, ReflectionProposal(), now=NOW, next_review_at=NOW + timedelta(minutes=10))
    later = NOW + timedelta(minutes=10)
    second = await store.claim_review(1, "alice", now=later)
    assert await store.finish_review(second, ReflectionProposal(contact=None), now=later, next_review_at=later)
    assert "life" not in (await store.read_companion_context(1, "alice", "u1"))
    async with companion_db.factory() as db:
        after = {model: list((await db.execute(select(model.__table__))).mappings()) for model in historical_models}
        assert after == before
        current = (await db.scalars(select(ContactReview))).all()
        assert len(current) == 2
        assert all("life" not in json.loads(row.proposal_json) for row in current)
        assert all(json.loads(row.proposal_json)["contact"] is None for row in current)


@pytest.mark.asyncio
async def test_unknown_started_contact_consumes_only_its_user_budget_after_restart(companion_db):
    member = await enable_member(companion_db)
    claim = await contact(companion_db, member, limits=replace(LIMITS, daily_contacts=1), lease_seconds=60)
    assert await store.record_transport_started(claim, now=NOW)
    await store.initialize_store(now=NOW + timedelta(minutes=2))
    second = await enable_member(companion_db, user="u2", platform_user="p2", at=NOW + timedelta(minutes=3))
    assert (
        await contact(
            companion_db,
            second,
            at=NOW + timedelta(minutes=10),
            limits=replace(LIMITS, daily_contacts=1),
            key="new-user",
        )
        is not None
    )
    assert (
        await contact(
            companion_db,
            member,
            at=NOW + timedelta(minutes=10),
            limits=replace(LIMITS, daily_contacts=1),
            key="same-user",
        )
        is None
    )
    assert (await store.read_contact_history(1, "alice", member_ref=member.member_ref))[0]["status"] == "unknown"


@pytest.mark.asyncio
async def test_native_turn_scope_sender_and_purpose_are_not_fabricated(companion_db):
    member = await enable_member(companion_db)
    foreign = await turn(companion_db, scope=2, user="u1")
    with pytest.raises(CompanionConflict):
        await store.record_chat(
            1, "alice", user_id="u1", platform_user_id="p1", display_name="u1", turn_id=foreign, now=NOW
        )
    scheduled = await turn(companion_db, purpose="companion", trigger="autonomous", status="completed")
    with pytest.raises(CompanionConflict):
        await store.record_chat(
            1, "alice", user_id="u1", platform_user_id="p1", display_name="u1", turn_id=scheduled, now=NOW
        )
    p = proposal(member)
    origin = await review_for_contact(companion_db, member, p)
    claim = await store.claim_contact(1, "alice", member.member_ref, p, origin=origin, now=NOW, limits=LIMITS)
    with pytest.raises(CompanionConflict):
        await store.bind_contact_turn(claim, foreign, now=NOW)
    wrong_sender = await turn(companion_db, user="u2", purpose="companion", trigger="autonomous", status="running")
    with pytest.raises(CompanionConflict):
        await store.bind_contact_turn(claim, wrong_sender, now=NOW)
    with pytest.raises(CompanionConflict):
        await store.record_transport_started(claim, now=NOW)


@pytest.mark.asyncio
async def test_renewal_and_each_send_recheck_preferences_and_revisions(companion_db):
    member = await enable_member(companion_db)
    claim = await contact(companion_db, member, lease_seconds=30)
    assert await store.renew_contact(claim, now=NOW + timedelta(seconds=20), lease_seconds=300)
    assert await store.record_transport_started(claim, now=NOW + timedelta(seconds=40))
    await store.record_receipts(claim, ["prefix"], now=NOW + timedelta(seconds=41))
    async with companion_db.factory() as db, db.begin():
        db.add(ReminderPreference(account_id="bot", unified_user_id="u1", enabled=False))
    assert not await store.record_transport_started(claim, now=NOW + timedelta(seconds=42))
    assert not await store.renew_contact(claim, now=NOW + timedelta(seconds=42))
    assert await store.finish_contact(claim, status="cancelled", now=NOW + timedelta(seconds=43))
    assert (await store.read_contact_history(1, "alice"))[0]["receipts"] == ("prefix",)


@pytest.mark.asyncio
async def test_expired_review_reservation_is_fenced_and_retained_for_budget(companion_db):
    await set_policy(1, persona_key="alice", now=NOW)
    first = await store.claim_review(1, "alice", now=NOW, lease_seconds=30, daily_limit=2)
    assert await store.recover_stale(now=NOW + timedelta(seconds=31)) == 1
    second = await store.claim_review(1, "alice", now=NOW + timedelta(seconds=31), daily_limit=2)
    assert second is not None
    assert first.lease_token != second.lease_token
    assert not await store.finish_review(
        first, ReflectionProposal(), now=NOW + timedelta(seconds=32), next_review_at=NOW
    )
    assert not await store.fail_review(first, now=NOW + timedelta(seconds=32), retry_at=NOW, reason="late")
    assert await store.finish_review(
        second,
        ReflectionProposal(),
        now=NOW + timedelta(seconds=32),
        next_review_at=NOW + timedelta(minutes=11),
    )
    assert await store.claim_review(1, "alice", now=NOW + timedelta(minutes=11), daily_limit=2) is None


@pytest.mark.asyncio
async def test_off_on_cannot_reauthorize_unreserved_old_motive(companion_db):
    member = await enable_member(companion_db)
    p = proposal(member)
    origin = await review_for_contact(companion_db, member, p)
    await set_policy(1, proactive_contact=False, persona_key="alice", now=NOW)
    await set_policy(1, persona_key="alice", now=NOW)
    assert await store.claim_contact(1, "alice", member.member_ref, p, origin=origin, now=NOW, limits=LIMITS) is None
    fresh = await review_for_contact(companion_db, member, p)
    changed = p.model_copy(update={"topic": "An unapproved replacement topic"})
    with pytest.raises(CompanionConflict):
        await store.claim_contact(1, "alice", member.member_ref, changed, origin=fresh, now=NOW, limits=LIMITS)


@pytest.mark.asyncio
async def test_persona_switch_preserves_fixed_same_user_cooldown(companion_db):
    member = await enable_member(companion_db)
    first = await contact(companion_db, member)
    assert await store.record_transport_started(first, now=NOW)
    await store.record_receipts(first, ["confirmed-alice"], now=NOW)
    assert await store.finish_contact(first, status="delivered", now=NOW)
    async with companion_db.factory() as db, db.begin():
        (await db.get(ScopePersonaSelection, 1)).persona_key = "bob"
    await set_policy(1, persona_key="bob", now=NOW + timedelta(minutes=1))
    second = await store.register_member(
        1,
        "bob",
        user_id="u1",
        platform_user_id="p1",
        display_name="u1",
        now=NOW - timedelta(minutes=10),
    )
    assert await contact(companion_db, second, at=NOW + timedelta(minutes=4), key="bob-too-soon") is None
    assert await contact(companion_db, second, at=NOW + timedelta(minutes=5), key="bob-greeting") is not None


@pytest.mark.asyncio
@pytest.mark.parametrize("participation", ["directed", "followup", "ambient"])
@pytest.mark.parametrize("proactive_contact", [False, True])
async def test_review_permission_is_independent_of_participation(companion_db, participation, proactive_contact):
    policy = await set_policy(
        1, participation, proactive_contact=proactive_contact, persona_key="alice", now=NOW
    )
    assert policy.participation == participation
    assert policy.proactive_contact is proactive_contact
    claim = await store.claim_review(1, "alice", now=NOW)
    assert (claim is not None) is proactive_contact
    async with companion_db.factory() as db:
        assert await db.scalar(select(func.count()).select_from(ContactReview)) == int(proactive_contact)
        assert await db.scalar(select(func.count()).select_from(CompanionLife)) == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("daily_limit", [0, -1])
async def test_nonpositive_review_budget_reserves_nothing_and_rearms_next_local_day(companion_db, daily_limit):
    await set_policy(1, persona_key="alice", now=NOW)
    assert await store.claim_review(1, "alice", now=NOW, daily_limit=daily_limit) is None
    policy = await store.get_scope_policy(1)
    assert policy.next_review_at == datetime(2026, 10, 10, 16, tzinfo=UTC)
    async with companion_db.factory() as db:
        assert await db.scalar(select(func.count()).select_from(ContactReview)) == 0
        assert await db.scalar(select(func.count()).select_from(CompanionReview)) == 0
        persisted = await db.get(ScopePolicy, 1)
        assert persisted.review_token is persisted.review_deadline is None


@pytest.mark.asyncio
async def test_only_committed_full_proposal_reference_authorizes_a_contact(companion_db):
    member = await enable_member(companion_db)
    p = proposal(member)
    lease = await store.claim_review(1, "alice", now=NOW)
    assert lease is not None
    for uncommitted in (None, lease):
        assert await store.claim_contact(
            1, "alice", member.member_ref, p, origin=uncommitted, now=NOW, limits=LIMITS
        ) is None
    with pytest.raises(TypeError):
        await store.claim_contact(1, "alice", member.member_ref, p, now=NOW, limits=LIMITS)
    full = ReflectionProposal(contact=p, decision_summary="A grounded opportunity", review_after_minutes=60)
    committed = await store.finish_review(lease, full, now=NOW, next_review_at=NOW + timedelta(hours=1))
    assert isinstance(committed, CommittedReview)
    async with companion_db.factory() as db:
        row = await db.get(ContactReview, lease.lease_token)
        assert row.committed_ref == committed.review_ref != lease.lease_token
        assert ReflectionProposal.model_validate_json(row.proposal_json) == full
        assert sha256(row.proposal_json.encode("utf-8")).hexdigest() == row.proposal_digest == committed.proposal_digest
        assert await db.scalar(select(func.count()).select_from(CompanionContact)) == 0
    for forged in (
        replace(committed, review_ref=lease.lease_token),
        replace(committed, proposal_digest="0" * 64),
        replace(committed, scope_id=2),
        replace(committed, policy_revision=committed.policy_revision + 1),
        replace(committed, context_revision=committed.context_revision + 1),
    ):
        assert await store.claim_contact(
            1, "alice", member.member_ref, p, origin=forged, now=NOW, limits=LIMITS
        ) is None
    claim = await store.claim_contact(1, "alice", member.member_ref, p, origin=committed, now=NOW, limits=LIMITS)
    assert claim is not None
    assert claim.policy_revision == committed.policy_revision
    async with companion_db.factory() as db:
        row = await db.get(CompanionContact, claim.attempt_ref)
        assert row.origin_review_token == committed.review_ref


@pytest.mark.asyncio
@pytest.mark.parametrize("tamper", ["digest", "proposal"])
async def test_each_transport_revalidates_committed_review_integrity(companion_db, tamper):
    member = await enable_member(companion_db)
    claim = await contact(companion_db, member)
    assert await store.contact_valid(claim, now=NOW)
    async with companion_db.factory() as db, db.begin():
        contact_row = await db.get(CompanionContact, claim.attempt_ref)
        review = await db.scalar(select(ContactReview).where(ContactReview.committed_ref == contact_row.origin_review_token))
        if tamper == "digest":
            review.proposal_digest = "0" * 64
        else:
            review.proposal_json = ReflectionProposal(contact=proposal(member, topic="An uncommitted topic")).model_dump_json()
    assert not await store.contact_valid(claim, now=NOW)
    assert not await store.renew_contact(claim, now=NOW)
    assert not await store.record_transport_started(claim, now=NOW)
    async with companion_db.factory() as db:
        row = await db.get(CompanionContact, claim.attempt_ref)
        assert row.transport_started_at is None
        assert not row.transport_inflight
        assert row.confirmed_receipts_json == "[]"


@pytest.mark.asyncio
@pytest.mark.parametrize("legacy_status", ["active", "completed", "failed", "cancelled", "expired"])
async def test_review_budget_counts_legacy_and_new_rows_without_rewriting_history(companion_db, legacy_status):
    await set_policy(1, persona_key="alice", now=NOW)
    moment = NOW.replace(tzinfo=None)
    async with companion_db.factory() as db, db.begin():
        db.add(CompanionReview(
            lease_token="legacy-budget", scope_id=1, persona_key="alice", mode_revision=3,
            context_revision=5, life_version=19, lease_deadline=moment + timedelta(hours=1), budget_day="2026-10-10",
            status=legacy_status, reason="retained", started_at=moment,
        ))
    first = await store.claim_review(1, "alice", now=NOW, daily_limit=2)
    assert first is not None
    assert await store.finish_review(first, ReflectionProposal(), now=NOW, next_review_at=NOW + timedelta(minutes=10))
    assert await store.claim_review(1, "alice", now=NOW + timedelta(minutes=10), daily_limit=2) is None
    async with companion_db.factory() as db:
        legacy = await db.get(CompanionReview, "legacy-budget")
        assert (legacy.status, legacy.reason, legacy.life_version) == (legacy_status, "retained", 19)
        assert await db.scalar(select(func.count()).select_from(ContactReview)) == 1
        assert await db.scalar(select(func.count()).select_from(CompanionReview)) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("due", [None, NOW + timedelta(hours=2)])
@pytest.mark.parametrize("origin", ["legacy-review", ""])
@pytest.mark.parametrize(
    ("started", "inflight", "confirmed", "expected"),
    [
        (False, False, [], "cancelled"),
        (True, False, [], "unknown"),
        (True, True, [], "unknown"),
        (True, False, ["confirmed-prefix"], "delivered"),
        (True, True, ["confirmed-prefix"], "unknown"),
    ],
)
async def test_contact_migration_is_transaction_local_preserves_history_and_never_replays(
    companion_db, due, origin, started, inflight, confirmed, expected
):
    member = await enable_member(companion_db)
    policy = await store.get_scope_policy(1)
    moment = NOW.replace(tzinfo=None)
    deadline = moment + timedelta(hours=1)
    async with companion_db.factory() as db, db.begin():
        persisted = await db.get(ScopePolicy, 1)
        persisted.review_token, persisted.review_deadline = "legacy-review", deadline
        persisted.next_review_at = due.replace(tzinfo=None) if due else None
        db.add_all([
            CompanionReview(
                lease_token="legacy-review", scope_id=1, persona_key="alice", mode_revision=7,
                context_revision=8, life_version=17, lease_deadline=deadline, budget_day="2026-10-10",
                status="active", reason="old-claim", started_at=moment,
            ),
            CompanionLife(scope_id=1, persona_key="alice", version=17, state_json='{"focus":"Historical fiction"}', updated_at=moment),
            CompanionLifeRecord(scope_id=1, persona_key="alice", kind="event", key="old", state_json='{"old":true}', updated_at=moment),
            CompanionContact(
                attempt_ref="legacy-contact", scope_id=1, persona_key="alice", policy_revision=policy.revision,
                context_revision=policy.context_revision, origin_review_token=origin, member_ref=member.member_ref,
                member_version=member.version, user_id=member.user_id, platform_user_id=member.platform_user_id,
                display_name=member.display_name, proposal_key="legacy-key", identity="legacy-identity",
                proposal_json=proposal(member).model_dump_json(), limits_json=json.dumps(asdict(LIMITS)),
                budget_day="2026-10-10", lease_token="legacy-contact-lease", lease_deadline=deadline,
                status="active", transport_started_at=moment if started else None, transport_inflight=inflight,
                confirmed_receipts_json=json.dumps(confirmed), created_at=moment,
            ),
        ])
    historical_models = (CompanionLife, CompanionLifeRecord, CompanionReview)
    async with companion_db.factory() as db:
        before = {model: list((await db.execute(select(model.__table__))).mappings()) for model in historical_models}
        await migrate_contact_state(db, NOW)
        await db.flush()
        assert (await db.get(CompanionContact, "legacy-contact")).status == expected
        assert (await db.get(ScopePolicy, 1)).review_token is None
        await db.rollback()
    async with companion_db.factory() as db:
        assert (await db.get(CompanionContact, "legacy-contact")).status == "active"
        assert (await db.get(ScopePolicy, 1)).review_token == "legacy-review"
    async with companion_db.factory() as db, db.begin():
        await migrate_contact_state(db, NOW)
        await db.flush()
        settled = dict((await db.execute(select(CompanionContact.__table__))).mappings().one())
        await migrate_contact_state(db, NOW + timedelta(minutes=1))
        await db.flush()
        assert dict((await db.execute(select(CompanionContact.__table__))).mappings().one()) == settled
    await store.initialize_store(now=NOW + timedelta(minutes=2))
    async with companion_db.factory() as db:
        after = {model: list((await db.execute(select(model.__table__))).mappings()) for model in historical_models}
        assert after == before
        row = await db.get(CompanionContact, "legacy-contact")
        assert row.status == expected
        assert row.reason == "contact_policy_cutover"
        assert row.finished_at == row.lease_deadline == moment
        assert row.transport_inflight is inflight
        assert json.loads(row.confirmed_receipts_json) == confirmed
        persisted = await db.get(ScopePolicy, 1)
        assert persisted.review_token is persisted.review_deadline is None
        assert persisted.next_review_at == (due.replace(tzinfo=None) if due else None)
        assert await db.scalar(select(func.count()).select_from(ContactReview)) == 0
        assert (await db.get(ReminderPreference, ("bot", "explicit-user"))).enabled is False
        assert (await db.scalar(select(ReminderTask).where(ReminderTask.task_ref == "existing-reminder"))).status == "active"
        if started:
            assert (await store.read_members(1, "alice", now=NOW))[0].last_contact_at == NOW
    if expected == "unknown":
        assert await contact(companion_db, member, at=NOW + timedelta(days=1), key="new-key", topic="Another real topic") is None
    else:
        replacement = await contact(
            companion_db, member, at=NOW + timedelta(minutes=10), key="new-key", topic="Another real topic",
            limits=replace(LIMITS, daily_contacts=1),
        )
        # Legacy waits and actual deliveries retain daily consumption; unstarted opportunities do not.
        assert (replacement is None) is (started or origin == "")


@pytest.mark.asyncio
async def test_contact_migration_does_not_settle_current_committed_authority(companion_db):
    member = await enable_member(companion_db)
    claim = await contact(companion_db, member)
    await set_policy(2, persona_key="alice", now=NOW)
    review = await store.claim_review(2, "alice", now=NOW)
    assert review is not None
    async with companion_db.factory() as db, db.begin():
        before = dict((await db.execute(select(CompanionContact.__table__))).mappings().one())
        await migrate_contact_state(db, NOW)
        await db.flush()
        assert dict((await db.execute(select(CompanionContact.__table__))).mappings().one()) == before
    assert await store.contact_valid(claim, now=NOW)
    assert (await store.load_reflection(review, now=NOW)).policy.scope_id == 2


@pytest.mark.asyncio
async def test_unknown_recipient_stays_blocked_across_persona_and_canonical_user_changes(companion_db):
    member = await enable_member(companion_db)
    claim = await contact(companion_db, member, lease_seconds=30)
    assert await store.record_transport_started(claim, now=NOW)
    await store.initialize_store(now=NOW + timedelta(minutes=1))
    async with companion_db.factory() as db, db.begin():
        (await db.get(ScopePersonaSelection, 1)).persona_key = "bob"
    await set_policy(1, persona_key="bob", now=NOW + timedelta(minutes=2))
    recipient = await store.register_member(
        1, "bob", user_id="renamed-canonical-user", platform_user_id=member.platform_user_id,
        display_name="Same recipient", now=NOW + timedelta(minutes=2),
    )
    assert recipient is not None
    assert await contact(
        companion_db, recipient, at=NOW + timedelta(days=1), key="renamed-model-key", topic="A different topic"
    ) is None
    assert (await store.read_contact_history(1, "alice"))[0]["status"] == "unknown"
    async with companion_db.factory() as db:
        assert await db.scalar(select(func.count()).select_from(CompanionContact)) == 1


@pytest.mark.asyncio
async def test_zero_contact_budget_keeps_committed_planning_without_a_delivery_claim(companion_db):
    member = await enable_member(companion_db)
    before = await store.get_scope_policy(1)
    assert await contact(companion_db, member, limits=replace(LIMITS, daily_contacts=0)) is None
    async with companion_db.factory() as db:
        assert await db.scalar(select(func.count()).select_from(CompanionContact)) == 0
        review = (await db.scalars(select(ContactReview))).one()
        assert review.status == "completed"
        assert review.committed_ref and review.proposal_digest
        assert ReflectionProposal.model_validate_json(review.proposal_json).contact == proposal(member)
        policy = await db.get(ScopePolicy, 1)
        assert (policy.revision, policy.context_revision) == (before.revision, before.context_revision)
        assert (await store.read_members(1, "alice", now=NOW))[0] == member
        assert await db.scalar(select(func.count()).select_from(CompanionLife)) == 0


@pytest.mark.asyncio
async def test_inherited_persona_can_plan_and_send_without_creating_explicit_selection(companion_db):
    member = await enable_member(companion_db)
    async with companion_db.factory() as db, db.begin():
        selection = await db.get(ScopePersonaSelection, 1)
        await db.delete(selection)
    assert [item.scope_id for item in await store.due_scopes(now=NOW)] == [1]
    claim = await contact(companion_db, member)
    assert claim is not None
    assert await store.record_transport_started(claim, now=NOW)
    await store.record_receipts(claim, ["inherited-persona-receipt"], now=NOW)
    async with companion_db.factory() as db, db.begin():
        assert await db.get(ScopePersonaSelection, 1) is None
        db.add(ScopePersonaSelection(scope_id=1, persona_key="another-persona"))
    assert not await store.record_transport_started(claim, now=NOW + timedelta(seconds=1))
    assert await store.finish_contact(claim, status="cancelled", now=NOW + timedelta(seconds=2))
    history = await store.read_contact_history(1, "alice")
    assert history[0]["receipts"] == ("inherited-persona-receipt",)
