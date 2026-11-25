"""Source chronology and action expiry survive leases, queues and receipt prefixes."""

from __future__ import annotations

import asyncio
import json
from copy import deepcopy
from datetime import timedelta
from hashlib import sha256

import pytest
from pydantic import ValidationError
from sqlalchemy import Column, delete, event, func, select, text
from sqlalchemy.ext.asyncio import create_async_engine
from alembic.migration import MigrationContext
from alembic.operations import Operations
from companion_helpers import (
    NOW, Clock, completed_turn, config, enable_member, install_provider, native_rows, scope, settled,
)

from utils.companion_core import (
    AttentionUpdate, CompanionLimits, ContactActionWindow, ContactProposal, ReflectionProposal, build_reflection_prompt,
)
from plugins.llm_chat.models import AgentEvent, AgentTurn, ContextSession, MigrationState
from plugins.llm_chat.scope_policy_models import ScopePolicy
from plugins.llm_chat.conversation_journal.models import JournalMessage, JournalMessageVersion, JournalTurnSource
from plugins.llm_chat.companion import store
from plugins.llm_chat.companion.contact import _contact_context
from plugins.llm_chat.companion.context import companion_limits
from plugins.llm_chat.companion.internal import _bounded_prompt
from plugins.llm_chat.companion.models import CompanionContact, CompanionChatEvidence, CompanionMember, ContactReview
from plugins.llm_chat.companion.observations import reflection_input
from plugins.llm_chat.companion.service import CompanionService
from plugins.llm_chat.companion.temporal_schema import migrate_contact_temporal_columns
from plugins.llm_chat.companion.delivery import CompanionLeaseLost, companion_transport_scope, send_companion_transport
from plugins.llm_chat.product_migration import initialize_product_store
from plugins.llm_chat.companion.types import CompanionConflict
from plugins.llm_chat.core.delivery import DeliveryState
from plugins.llm_chat.group_delivery import group_delivery_scope
from plugins.llm_chat.tools._delivery import send_with_delivery

pytest_plugins = ["companion_helpers"]


async def stamp_source(database, turn_id, *, at, message_id=""):
    """Persist native source metadata; a turn's processing date is not the event date."""
    async with database.factory() as db, db.begin():
        event = await db.scalar(select(AgentEvent).where(
            AgentEvent.turn_id == turn_id, AgentEvent.event_type == "user_input"
        ))
        payload = json.loads(event.payload_json)
        payload["source_time"] = {"event_at": at.isoformat(), "observed_at": at.isoformat()}
        if message_id:
            turn = await db.get(AgentTurn, turn_id)
            payload["host_author"] = {
                "version": 1, "user_id": turn.user_id, "display_name": turn.user_name,
                "source_message_id": message_id, "speaker_id": turn.user_id,
                "directed": True, "evidence_eligible": True,
            }
        event.payload_json = json.dumps(payload)


def motive(member, *, evidence=None, deadline=None, key="exam-followup", topic="A timely exam follow-up"):
    ids = list(evidence if evidence is not None else [member.last_turn_id])
    return ContactProposal(
        member_ref=member.member_ref, key=key, purpose="check_in", topic=topic,
        reason="The member's own report supports this conversational follow-up", evidence_turn_ids=ids,
        action_window=ContactActionWindow(
            not_after=deadline.isoformat(), evidence_turn_ids=ids,
            reason="The reported plan makes this opening useful only before that boundary",
        ) if deadline else None,
    )


async def commit(database, member, proposal, *, at=NOW):
    async with database.factory() as db, db.begin():
        policy = await db.get(ScopePolicy, member.scope_id)
        policy.next_review_at = at.replace(tzinfo=None)
    review = await store.claim_review(member.scope_id, member.persona_key, now=at, daily_limit=48)
    assert review is not None
    origin = await store.finish_review(
        review, ReflectionProposal(contact=proposal), now=at, next_review_at=at + timedelta(hours=1)
    )
    assert origin is not None
    return origin


async def reserve(database, member, proposal, *, at=NOW):
    origin = await commit(database, member, proposal, at=at)
    claim = await store.claim_contact(
        member.scope_id, member.persona_key, member.member_ref, proposal,
        now=at, origin=origin, limits=CompanionLimits(), lease_seconds=60,
    )
    if claim is not None:
        async with database.factory() as db, db.begin():
            sequence = (await db.scalar(select(func.max(ContextSession.sequence)).where(
                ContextSession.scope_id == member.scope_id
            )) or 0) + 1
            context = ContextSession(scope_id=member.scope_id, sequence=sequence, purpose="companion")
            db.add(context)
            await db.flush()
            turn = AgentTurn(
                session_id=context.id, sequence=1, user_id=member.user_id, user_name=member.display_name,
                trigger_kind="autonomous", status="running", created_at=at.replace(tzinfo=None),
            )
            db.add(turn)
            await db.flush()
            turn_id = turn.id
        assert await store.bind_contact_turn(claim, turn_id, now=at)
    return claim


async def new_chat(database, native_scope, member, *, at, text, message_id=""):
    turn = await completed_turn(database, native_scope, user=member.user_id, text=text, at=at)
    await stamp_source(database, turn.id, at=at, message_id=message_id)
    return await store.record_chat(
        native_scope.id, member.persona_key, user_id=member.user_id, platform_user_id=member.platform_user_id,
        display_name=member.display_name, turn_id=turn.id, now=at,
    )


def test_action_window_requires_absolute_owned_evidence_and_legacy_reads_remain_timeless():
    with pytest.raises(ValidationError):
        ContactActionWindow(not_after="2026-10-10T12:00:00", evidence_turn_ids=[1], reason="A plan")
    with pytest.raises(ValidationError):
        ContactActionWindow(not_after=NOW.isoformat(), not_before=NOW.isoformat(), evidence_turn_ids=[1], reason="A plan")
    with pytest.raises(ValidationError):
        ContactProposal(
            member_ref="member:1", key="exam", purpose="check_in", topic="Exam", reason="Their report",
            evidence_turn_ids=[1], action_window=ContactActionWindow(
                not_after=NOW.isoformat(), evidence_turn_ids=[2], reason="Someone else's report"
            ),
        )
    legacy = {"member_ref": "member:1", "key": "exam", "purpose": "check_in", "topic": "Exam",
              "reason": "Their old report", "evidence_turn_ids": [1]}
    assert ContactProposal.model_validate(legacy).action_window is None


@pytest.mark.asyncio
async def test_midnight_review_and_actual_contact_keep_old_time_index_when_text_is_trimmed(companion_db):
    native_scope = await scope(companion_db)
    source_at = NOW.replace(hour=15, minute=50)  # 23:50 in the policy zone, not a member timezone.
    member = await enable_member(companion_db, native_scope, at=source_at)
    old_id = member.last_turn_id
    await stamp_source(companion_db, old_id, at=source_at, message_id="original-plan")
    for offset in range(1, 8):
        member = await new_chat(
            companion_db, native_scope, member, at=source_at + timedelta(minutes=offset), text="Unrelated small talk " * 90,
        )
    review_at = source_at + timedelta(minutes=20)
    async with companion_db.factory() as db, db.begin():
        policy = await db.get(ScopePolicy, native_scope.id)
        policy.next_review_at = review_at.replace(tzinfo=None)
    review = await store.claim_review(native_scope.id, "alpha", now=review_at)
    attention = AttentionUpdate(
        member_ref=member.member_ref, key="plan", kind="topic", summary="They said tomorrow was the planned exam",
        status="open", evidence_turn_ids=[old_id],
    )
    assert await store.finish_review(
        review, ReflectionProposal(attention=[attention]), now=review_at,
        next_review_at=review_at + timedelta(minutes=10),
    )
    later = review_at + timedelta(minutes=10)
    claim = await store.claim_review(native_scope.id, "alpha", now=later)
    snapshot = await store.load_reflection(claim, now=later)
    limits = companion_limits(config())
    payload, owners = await reflection_input(
        snapshot, scope_id=native_scope.id, channel_id=native_scope.channel_id,
        limits=limits, now=later, available_chars=64000,
    )
    assert old_id in owners[member.member_ref]
    old_time = next(item for item in payload["members"][0]["time_evidence"] if item["turn_id"] == old_id)
    assert old_time["sources"][0]["event_at"] == source_at.isoformat()
    assert "author_id" not in old_time["sources"][0]
    assert "original-plan" not in json.dumps(payload)
    assert payload["clock"]["policy_local_time"].startswith("2026-10-11T00:")
    assert payload["clock"]["member_timezone"] is None
    compact = deepcopy(payload)
    compact["recent_contacts"] = []
    for entry in compact["members"]:
        entry["episodes"] = []
        required = {turn_id for attention in entry["attention"] for turn_id in attention["evidence_turn_ids"]}
        entry["time_evidence"] = [item for item in entry["time_evidence"] if item["turn_id"] in required]
    prompt = _bounded_prompt("", payload, now=later, limit=len(build_reflection_prompt(compact, now=later)))
    assert payload["members"][0]["episodes"] == []
    assert old_time in payload["members"][0]["time_evidence"]
    assert source_at.isoformat() in prompt
    actual = await _contact_context(
        motive(member, evidence=[old_id]), {"attention": [attention.model_dump(mode="json")]},
        now=later, user_id=member.user_id, channel_id=native_scope.channel_id,
    )
    assert actual["clock"] == payload["clock"]
    assert actual["time_evidence"][0]["sources"][0]["event_at"] == source_at.isoformat()
    assert "author_id" not in actual["time_evidence"][0]["sources"][0]
    assert "original-plan" not in json.dumps(actual)


@pytest.mark.asyncio
@pytest.mark.parametrize("offset", [-1, 0])
async def test_expired_at_claim_is_consumed_without_contact_or_rescheduling(companion_db, offset):
    native_scope = await scope(companion_db)
    member = await enable_member(companion_db, native_scope)
    await stamp_source(companion_db, member.last_turn_id, at=NOW - timedelta(minutes=10))
    proposal = motive(member, deadline=NOW + timedelta(seconds=offset))
    origin = await commit(companion_db, member, proposal)
    assert await store.claim_contact(
        native_scope.id, "alpha", member.member_ref, proposal, now=NOW, origin=origin, limits=CompanionLimits()
    ) is None
    assert await native_rows(companion_db, CompanionContact) == []
    assert (await store.get_scope_policy(native_scope.id)).next_review_at == NOW + timedelta(hours=1)


@pytest.mark.asyncio
@pytest.mark.parametrize("prefix,pending,expected", [(False, False, "expired"), (True, False, "delivered"), (True, True, "unknown")])
async def test_lease_renewal_never_renews_deadline_or_loses_confirmed_prefix(companion_db, prefix, pending, expected):
    native_scope = await scope(companion_db)
    member = await enable_member(companion_db, native_scope)
    await stamp_source(companion_db, member.last_turn_id, at=NOW - timedelta(minutes=10))
    claim = await reserve(companion_db, member, motive(member, deadline=NOW + timedelta(seconds=30)))
    assert claim is not None
    assert await store.renew_contact(claim, now=NOW + timedelta(seconds=10), lease_seconds=300)
    if prefix:
        assert await store.record_transport_started(claim, now=NOW + timedelta(seconds=20))
        await store.record_receipts(claim, ["confirmed-prefix"], now=NOW + timedelta(seconds=21))
    if pending:
        assert await store.record_transport_started(claim, now=NOW + timedelta(seconds=22))
    assert not await store.record_transport_started(claim, now=NOW + timedelta(seconds=30))
    assert not await store.renew_contact(claim, now=NOW + timedelta(seconds=31), lease_seconds=300)
    record = (await store.read_contact_history(native_scope.id, "alpha"))[0]
    assert record["status"] == expected
    assert record["reason"] == "action_window_expired"
    assert record["receipts"] == (("confirmed-prefix",) if prefix else ())
    assert await store.recover_stale(now=NOW + timedelta(minutes=6)) == 0
    assert (await store.read_contact_history(native_scope.id, "alpha"))[0]["status"] == expected


@pytest.mark.asyncio
async def test_unrelated_activity_and_rewritten_topic_do_not_replay_old_source_but_new_evidence_can(companion_db):
    native_scope = await scope(companion_db)
    member = await enable_member(companion_db, native_scope)
    old_id = member.last_turn_id
    await stamp_source(companion_db, old_id, at=NOW - timedelta(minutes=10), message_id="stable-old-plan")
    first = await reserve(companion_db, member, motive(member))
    assert first is not None
    assert await store.finish_contact(first, status="silent", now=NOW)
    later = NOW + timedelta(minutes=10)
    member = await new_chat(companion_db, native_scope, member, at=later - timedelta(minutes=6), text="Unrelated weather")
    repeated = motive(member, evidence=[old_id], key="renamed-key", topic="Completely rewritten old topic")
    assert await reserve(companion_db, member, repeated, at=later) is None
    relevant_at = later + timedelta(minutes=4)
    member = await new_chat(companion_db, native_scope, member, at=relevant_at, text="The exam has now moved to tonight")
    revised = motive(member, evidence=[old_id, member.last_turn_id], key="revised-plan")
    assert await reserve(companion_db, member, revised, at=relevant_at + timedelta(minutes=6)) is not None


@pytest.mark.asyncio
async def test_duplicate_source_message_in_new_turn_is_not_new_evidence(companion_db):
    native_scope = await scope(companion_db)
    member = await enable_member(companion_db, native_scope)
    await stamp_source(companion_db, member.last_turn_id, at=NOW - timedelta(minutes=10), message_id="same-native-message")
    first = await reserve(companion_db, member, motive(member))
    assert await store.finish_contact(first, status="silent", now=NOW)
    member = await new_chat(
        companion_db, native_scope, member, at=NOW + timedelta(minutes=4), text="Replayed original input",
        message_id="same-native-message",
    )
    assert await reserve(companion_db, member, motive(member, key="another-key"), at=NOW + timedelta(minutes=10)) is None


@pytest.mark.asyncio
async def test_review_cannot_extend_old_source_deadline_but_new_relevant_source_can(companion_db):
    native_scope = await scope(companion_db)
    member = await enable_member(companion_db, native_scope)
    old_id = member.last_turn_id
    await stamp_source(companion_db, old_id, at=NOW - timedelta(minutes=10))
    await commit(companion_db, member, motive(member, deadline=NOW + timedelta(minutes=2)))
    later = NOW + timedelta(minutes=10)
    with pytest.raises(CompanionConflict, match="cannot renew"):
        await commit(companion_db, member, motive(member, deadline=later + timedelta(hours=1), key="renamed"), at=later)
    # A failed commit is rolled back, leaving its review lease active; release
    # that failed attempt before a distinct evidence-backed review.
    async with companion_db.factory() as db, db.begin():
        policy = await db.get(ScopePolicy, native_scope.id)
        review = await db.get(ContactReview, policy.review_token)
        review.status = "failed"
        policy.review_token = policy.review_deadline = None
    member = await new_chat(companion_db, native_scope, member, at=later, text="The relevant plan was postponed")
    revised = motive(member, evidence=[old_id, member.last_turn_id], deadline=later + timedelta(hours=1))
    assert await commit(companion_db, member, revised, at=later + timedelta(minutes=6)) is not None


@pytest.mark.asyncio
async def test_current_full_review_digest_is_fenced_even_when_contact_is_unchanged(companion_db):
    native_scope = await scope(companion_db)
    member = await enable_member(companion_db, native_scope)
    claim = await reserve(companion_db, member, motive(member))
    assert claim is not None
    async with companion_db.factory() as db, db.begin():
        contact = await db.get(CompanionContact, claim.attempt_ref)
        review = await db.scalar(select(ContactReview).where(ContactReview.committed_ref == contact.origin_review_token))
        changed = json.loads(review.proposal_json)
        changed["decision_summary"] = "Rewritten state outside the original full proposal"
        review.proposal_json = json.dumps(changed, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        review.proposal_digest = sha256(review.proposal_json.encode()).hexdigest()
    assert not await store.contact_valid(claim, now=NOW)
    assert not await store.record_transport_started(claim, now=NOW)


@pytest.mark.asyncio
async def test_source_without_trusted_time_cannot_create_an_action_window(companion_db):
    native_scope = await scope(companion_db)
    member = await enable_member(companion_db, native_scope)
    with pytest.raises(CompanionConflict, match="trusted source timing"):
        await commit(companion_db, member, motive(member, deadline=NOW + timedelta(minutes=2)))
    assert await native_rows(companion_db, CompanionContact) == []


@pytest.mark.asyncio
async def test_queue_permit_rechecks_expiry_before_any_native_transport(companion_db, native_transport, monkeypatch):
    native_scope = await scope(companion_db)
    member = await enable_member(companion_db, native_scope)
    await stamp_source(companion_db, member.last_turn_id, at=NOW - timedelta(minutes=10))
    install_provider(monkeypatch, [])
    native_transport.network.hold = "queue-blocker"
    ordinary = native_transport.session(user="platform-bob")

    async def block_channel():
        with group_delivery_scope(ordinary):
            await send_with_delivery(ordinary, "queue-blocker", DeliveryState(), texts=["queue-blocker"])

    blocker = asyncio.create_task(block_channel())
    await asyncio.wait_for(native_transport.network.entered.wait(), 5)
    clock = Clock()
    queued = asyncio.Event()
    prepared_turns = []

    async def reflection(**_kwargs):
        return ReflectionProposal(contact=motive(member, deadline=NOW + timedelta(seconds=30)))

    async def runner(session, ctx, prepared, **_kwargs):
        prepared_turns.append(prepared)
        queued.set()
        await send_with_delivery(session, "expired-action", prepared.delivery_state, texts=["expired-action"])
        return "completed"

    worker = CompanionService(
        config(), accounts=lambda: [native_transport.account], reflection=reflection, runner=runner, clock=clock,
    )
    try:
        await worker.start()
        await asyncio.wait_for(queued.wait(), 5)
        clock.advance(seconds=30)
        native_transport.network.release.set()
        await asyncio.wait_for(blocker, 5)
        await settled(worker)
        assert len(native_transport.network.wire) == 1
        assert "queue-blocker" in native_transport.network.wire[0]["content"]
        assert prepared_turns[0].delivery_state.delivery_attempts == 0
        record = (await store.read_contact_history(native_scope.id, "alpha"))[0]
        assert record["status"] == "expired"
        assert record["reason"] == "action_window_expired"
        assert record["transport_started_at"] is None
    finally:
        native_transport.network.release.set()
        await worker.aclose()
        await asyncio.gather(blocker, return_exceptions=True)


@pytest.mark.asyncio
async def test_temporal_column_migration_is_idempotent_and_preserves_unknown_legacy_bytes(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'legacy-contact.db'}")
    try:
        async with engine.begin() as connection:
            await connection.execute(text(
                "CREATE TABLE chat_companion_contacts (attempt_ref VARCHAR PRIMARY KEY, proposal_json TEXT, "
                "confirmed_receipts_json TEXT, deployed_provenance BLOB)"
            ))
            await connection.execute(text(
                "INSERT INTO chat_companion_contacts VALUES ('legacy', :proposal, :receipts, :provenance)"
            ), {"proposal": ' { "topic": "原始计划" } ', "receipts": '[ "real-prefix" ]', "provenance": b"\x00\xff\r\n"})
            before = dict((await connection.execute(text("SELECT * FROM chat_companion_contacts"))).mappings().one())

            def native_upgrade(sync):
                column = CompanionContact.__table__.c.source_items_json
                Operations(MigrationContext.configure(sync)).add_column(
                    "chat_companion_contacts", Column(
                        column.name, column.type, nullable=column.nullable, server_default=column.server_default,
                    ),
                )

            await connection.run_sync(native_upgrade)
            await connection.run_sync(migrate_contact_temporal_columns)
            await connection.run_sync(migrate_contact_temporal_columns)
            after = dict((await connection.execute(text("SELECT * FROM chat_companion_contacts"))).mappings().one())
            assert {key: after[key] for key in before} == before
            assert after["origin_proposal_digest"] is None
            assert after["source_items_json"] == "[]"
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_new_unrelated_proposal_citations_do_not_renew_old_window_evidence(companion_db):
    native_scope = await scope(companion_db)
    member = await enable_member(companion_db, native_scope)
    old_id = member.last_turn_id
    await stamp_source(companion_db, old_id, at=NOW - timedelta(minutes=10))
    await commit(companion_db, member, motive(member, deadline=NOW + timedelta(minutes=2)))
    member = await new_chat(
        companion_db, native_scope, member, at=NOW + timedelta(minutes=4), text="Unrelated weather discussion",
    )
    value = motive(
        member, evidence=[old_id, member.last_turn_id], deadline=NOW + timedelta(hours=1),
    ).model_dump(mode="json")
    value["action_window"]["evidence_turn_ids"] = [old_id]
    with pytest.raises(CompanionConflict, match="cannot renew"):
        await commit(companion_db, member, ContactProposal.model_validate(value), at=NOW + timedelta(minutes=10))


@pytest.mark.asyncio
async def test_removing_old_citations_cannot_create_a_fresh_action_deadline(companion_db):
    native_scope = await scope(companion_db)
    member = await enable_member(companion_db, native_scope, at=NOW - timedelta(minutes=15))
    first_id = member.last_turn_id
    await stamp_source(companion_db, first_id, at=NOW - timedelta(minutes=15))
    member = await new_chat(
        companion_db, native_scope, member, at=NOW - timedelta(minutes=10), text="More detail about that same exam",
    )
    second_id = member.last_turn_id
    await commit(companion_db, member, motive(
        member, evidence=[first_id, second_id], deadline=NOW + timedelta(minutes=2),
    ))
    with pytest.raises(CompanionConflict, match="cannot renew"):
        await commit(companion_db, member, motive(
            member, evidence=[second_id], deadline=NOW + timedelta(hours=1), key="rewritten-key",
        ), at=NOW + timedelta(minutes=10))


@pytest.mark.asyncio
async def test_not_before_consumes_only_this_opportunity_and_creates_no_future_alarm(companion_db):
    native_scope = await scope(companion_db)
    member = await enable_member(companion_db, native_scope)
    await stamp_source(companion_db, member.last_turn_id, at=NOW - timedelta(minutes=10))
    value = motive(member).model_dump(mode="json")
    value["action_window"] = ContactActionWindow(
        not_before=(NOW + timedelta(minutes=5)).isoformat(), evidence_turn_ids=[member.last_turn_id],
        reason="The source makes this action useful only after its planned start",
    ).model_dump(mode="json")
    proposal = ContactProposal.model_validate(value)
    origin = await commit(companion_db, member, proposal)
    assert await store.claim_contact(
        native_scope.id, "alpha", member.member_ref, proposal, now=NOW, origin=origin, limits=CompanionLimits(),
    ) is None
    assert await native_rows(companion_db, CompanionContact) == []
    assert (await store.get_scope_policy(native_scope.id)).next_review_at == NOW + timedelta(hours=1)


@pytest.mark.asyncio
@pytest.mark.parametrize("changed", [False, True])
async def test_journal_fingerprint_distinguishes_real_edits_from_reobserving_same_source(companion_db, changed):
    native_scope = await scope(companion_db)
    member = await enable_member(companion_db, native_scope)
    native_id = "edited-native-plan"
    await stamp_source(companion_db, member.last_turn_id, at=NOW - timedelta(minutes=10), message_id=native_id)
    async with companion_db.factory() as db, db.begin():
        message = JournalMessage(scope_id=native_scope.id, native_message_id=native_id, direction="inbound")
        db.add(message)
        await db.flush()
        message_id = message.id

    async def attach(turn_id, number, content):
        async with companion_db.factory() as db, db.begin():
            turn = await db.get(AgentTurn, turn_id)
            event = await db.scalar(select(AgentEvent).where(
                AgentEvent.turn_id == turn_id, AgentEvent.event_type == "user_input",
            ))
            version = JournalMessageVersion(
                message_id=message_id, version=number, fingerprint=sha256(content.encode()).hexdigest(),
                content=content, observation_kind="create" if number == 1 else "update", edited=number > 1,
            )
            db.add(version)
            await db.flush()
            db.add(JournalTurnSource(
                turn_id=turn_id, session_id=turn.session_id, message_id=message_id,
                version_id=version.id, event_id=event.id, relation="input",
            ))

    await attach(member.last_turn_id, 1, "The exam is tomorrow")
    first = await reserve(companion_db, member, motive(member))
    assert first is not None
    assert await store.finish_contact(first, status="silent", now=NOW)
    member = await new_chat(
        companion_db, native_scope, member, at=NOW + timedelta(minutes=4),
        text="The exam is next week" if changed else "The exam is tomorrow", message_id=native_id,
    )
    await attach(member.last_turn_id, 2, "The exam is next week" if changed else "The exam is tomorrow")
    revised = await reserve(companion_db, member, motive(member, key="edited-followup"), at=NOW + timedelta(minutes=10))
    assert (revised is not None) is changed


@pytest.mark.asyncio
async def test_missing_product_marker_upgrades_historical_contact_before_full_orm_read(companion_db):
    native_scope = await scope(companion_db)
    member = await enable_member(companion_db, native_scope)
    claim = await reserve(companion_db, member, motive(member))
    assert await store.record_transport_started(claim, now=NOW)
    await store.record_receipts(claim, ["historical-prefix"], now=NOW)
    assert await store.finish_contact(claim, status="delivered", now=NOW)
    async with companion_db.factory() as db, db.begin():
        await db.execute(delete(MigrationState).where(MigrationState.key == "product_domains_v1"))
    async with companion_db.engine.begin() as connection:
        await connection.execute(text("ALTER TABLE chat_companion_contacts DROP COLUMN origin_proposal_digest"))
        await connection.execute(text("ALTER TABLE chat_companion_contacts DROP COLUMN source_items_json"))
        before = dict((await connection.execute(text("SELECT * FROM chat_companion_contacts"))).mappings().one())
    # No post-product companion initializer is allowed to hide the missing-column failure.
    assert await initialize_product_store("alpha", session_factory=companion_db.factory, now=NOW)
    async with companion_db.engine.connect() as connection:
        after = dict((await connection.execute(text("SELECT * FROM chat_companion_contacts"))).mappings().one())
    assert {key: after[key] for key in before} == before
    assert after["origin_proposal_digest"] is None
    assert after["source_items_json"] == "[]"


@pytest.mark.asyncio
@pytest.mark.parametrize("prefix", [False, True])
async def test_writer_lock_wait_cannot_authorize_contact_with_old_time(companion_db, native_transport, prefix):
    native_scope = await scope(companion_db)
    member = await enable_member(companion_db, native_scope)
    await stamp_source(companion_db, member.last_turn_id, at=NOW - timedelta(minutes=10))
    claim = await reserve(companion_db, member, motive(member, deadline=NOW + timedelta(seconds=30)))
    if prefix:
        assert await store.record_transport_started(claim, now=NOW)
        await store.record_receipts(claim, ["confirmed-prefix"], now=NOW)
    sampled = asyncio.Event()
    clock = Clock()

    def live_clock():
        sampled.set()
        return clock()

    async def guard():
        return True

    async def attempt():
        with companion_transport_scope(claim, guard, clock=live_clock):
            await send_companion_transport(lambda: native_transport.session().send("must-not-cross-deadline"))

    pending = None
    connection = await companion_db.engine.connect()
    try:
        await connection.execute(text("BEGIN IMMEDIATE"))
        pending = asyncio.create_task(attempt())
        await asyncio.wait_for(sampled.wait(), 5)
        clock.advance(seconds=30)
        await connection.rollback()
        with pytest.raises(CompanionLeaseLost):
            await asyncio.wait_for(pending, 5)
        assert native_transport.network.wire == []
        record = (await store.read_contact_history(native_scope.id, "alpha"))[0]
        assert record["status"] == ("delivered" if prefix else "expired")
        assert record["reason"] == "action_window_expired"
        assert record["receipts"] == (("confirmed-prefix",) if prefix else ())
    finally:
        await connection.rollback()
        await connection.close()
        if pending is not None:
            await asyncio.gather(pending, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("prefix", [False, True])
async def test_commit_wait_is_followed_by_live_deadline_check_before_native_send(companion_db, native_transport, prefix):
    native_scope = await scope(companion_db)
    member = await enable_member(companion_db, native_scope)
    await stamp_source(companion_db, member.last_turn_id, at=NOW - timedelta(minutes=10))
    claim = await reserve(companion_db, member, motive(member, deadline=NOW + timedelta(seconds=30)))
    if prefix:
        assert await store.record_transport_started(claim, now=NOW)
        await store.record_receipts(claim, ["confirmed-prefix"], now=NOW)
    clock = Clock()
    updated = asyncio.Event()

    def writing_boundary(_connection, _cursor, statement, _parameters, _context, _many):
        if statement.lstrip().upper().startswith("UPDATE CHAT_COMPANION_CONTACTS "):
            updated.set()

    async def guard():
        return True

    async def attempt():
        with companion_transport_scope(claim, guard, clock=clock):
            await send_companion_transport(lambda: native_transport.session().send("must-not-send-after-commit-wait"))

    pending = None
    reader = await companion_db.engine.connect()
    event.listen(companion_db.engine.sync_engine, "after_cursor_execute", writing_boundary)
    try:
        await reader.execute(text("PRAGMA journal_mode=DELETE"))
        await reader.commit()
        await reader.execute(text("BEGIN"))
        await reader.execute(text("SELECT attempt_ref FROM chat_companion_contacts"))
        pending = asyncio.create_task(attempt())
        await asyncio.wait_for(updated.wait(), 5)
        clock.advance(seconds=30)
        await reader.rollback()
        with pytest.raises(CompanionLeaseLost):
            await asyncio.wait_for(pending, 5)
        assert native_transport.network.wire == []
        record = (await store.read_contact_history(native_scope.id, "alpha"))[0]
        assert record["status"] == ("delivered" if prefix else "expired")
        assert record["receipts"] == (("confirmed-prefix",) if prefix else ())
        if not prefix:
            assert record["transport_started_at"] is None
        async with companion_db.factory() as db:
            row = await db.get(CompanionContact, claim.attempt_ref)
            assert not row.transport_inflight
    finally:
        event.remove(companion_db.engine.sync_engine, "after_cursor_execute", writing_boundary)
        await reader.rollback()
        await reader.close()
        if pending is not None:
            await asyncio.gather(pending, return_exceptions=True)


@pytest.mark.asyncio
async def test_eight_members_full_history_keeps_attention_times_and_budgets_other_indexes(companion_db):
    native_scope = await scope(companion_db)
    source_at = NOW - timedelta(minutes=20)
    members = []
    for index in range(8):
        member = await enable_member(
            companion_db, native_scope, user=f"budget-user-{index}", platform_user=f"budget-platform-{index}", at=source_at,
        )
        await stamp_source(companion_db, member.last_turn_id, at=source_at)
        members.append(member)
    async with companion_db.factory() as db, db.begin():
        sequence = (await db.scalar(select(func.max(ContextSession.sequence)).where(
            ContextSession.scope_id == native_scope.id
        )) or 0) + 1
        context = ContextSession(scope_id=native_scope.id, sequence=sequence, purpose="chat")
        db.add(context)
        await db.flush()
        turns = []
        for member in members:
            for offset in range(31):
                at = source_at + timedelta(seconds=offset + 1)
                row = AgentTurn(
                    session_id=context.id, sequence=len(turns) + 1, user_id=member.user_id,
                    user_name=member.display_name, trigger_kind="message", status="completed",
                    created_at=at.replace(tzinfo=None), finished_at=at.replace(tzinfo=None),
                )
                db.add(row)
                turns.append((row, member, at))
        await db.flush()
        for row, member, at in turns:
            db.add(AgentEvent(
                turn_id=row.id, sequence=1, event_type="user_input", role="user", model_visible=True,
                created_at=at.replace(tzinfo=None), payload_json=json.dumps({
                    "content": "An unrelated conversation about colors. " * 40,
                    "source_time": {"event_at": at.isoformat(), "observed_at": at.isoformat()},
                }),
            ))
            db.add(CompanionChatEvidence(
                scope_id=native_scope.id, persona_key="alpha", member_ref=member.member_ref,
                turn_id=row.id, received_at=at.replace(tzinfo=None),
            ))
            current = await db.get(CompanionMember, (native_scope.id, "alpha", member.member_ref))
            current.last_turn_id, current.last_user_at = row.id, at.replace(tzinfo=None)
            current.version += 1
        policy = await db.get(ScopePolicy, native_scope.id)
        policy.context_revision += len(turns)
    attention = [AttentionUpdate(
        member_ref=member.member_ref, key="old-plan", kind="topic", summary="Their earlier reported plan",
        status="open", evidence_turn_ids=[member.last_turn_id],
    ) for member in members]
    seed = await store.claim_review(native_scope.id, "alpha", now=NOW)
    assert await store.finish_review(
        seed, ReflectionProposal(attention=attention), now=NOW, next_review_at=NOW + timedelta(minutes=10),
    )
    later = NOW + timedelta(minutes=10)
    claim = await store.claim_review(native_scope.id, "alpha", now=later)
    snapshot = await store.load_reflection(claim, now=later)
    budget = 12000
    payload, owners = await reflection_input(
        snapshot, scope_id=native_scope.id, channel_id=native_scope.channel_id,
        limits=companion_limits(config()), now=later, available_chars=budget,
    )
    assert all(len(identifiers) == 32 for identifiers in owners.values())
    assert len(json.dumps(payload, ensure_ascii=False, separators=(",", ":"))) <= budget
    episode_count = 0
    for member in payload["members"]:
        required = {turn_id for item in member["attention"] for turn_id in item["evidence_turn_ids"]}
        episode_ids = {item["turn_id"] for item in member["episodes"]}
        episode_count += len(episode_ids)
        assert {item["turn_id"] for item in member["time_evidence"]} == required | episode_ids
        old_time = next(item for item in member["time_evidence"] if item["turn_id"] in required)
        assert old_time["sources"][0]["event_at"] == source_at.isoformat()
    assert 0 < episode_count < 8 * 6
    compact = deepcopy(payload)
    for member in compact["members"]:
        member["episodes"] = []
        required = {turn_id for item in member["attention"] for turn_id in item["evidence_turn_ids"]}
        member["time_evidence"] = [item for item in member["time_evidence"] if item["turn_id"] in required]
    _bounded_prompt("", payload, now=later, limit=len(build_reflection_prompt(compact, now=later)))
    assert all(member["episodes"] == [] and len(member["time_evidence"]) == 1 for member in payload["members"])
