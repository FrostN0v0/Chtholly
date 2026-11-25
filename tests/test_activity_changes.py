"""Durable commit-order revisions and transactional in-place event mutations."""

from __future__ import annotations

import json
from types import SimpleNamespace
import asyncio
from pathlib import Path
from datetime import datetime, timedelta

import pytest
from sqlalchemy import select
import pytest_asyncio
from arclet.entari.config import EntariConfig

if not hasattr(EntariConfig, "instance"):
    EntariConfig.instance = EntariConfig.load(Path(__file__).resolve().parents[1] / "entari.full.example.yml")

from entari_plugin_database import Base
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from plugins.llm_chat import agent_events, session_manager
from plugins.llm_chat.models import AgentTurn, ChatScope, AgentEvent, ContextSession
from plugins.llm_chat.activity_changes import (
    ActivityChangeState,
    activity_changes,
    record_activity_change,
    initialize_activity_changes,
)
from plugins.llm_chat.companion.models import CompanionReview, CompanionContact
from plugins.llm_chat.core.agent_trace import AgentEventDraft
from plugins.llm_chat.memory.audit import update_extraction_events
from plugins.llm_chat.companion.persistence import transaction
from plugins.llm_chat.companion_admin_projection import CompanionAdminError

AT = datetime(2026, 10, 20, 12)


@pytest_asyncio.fixture
async def change_db(tmp_path, monkeypatch):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'changefeed.db'}", connect_args={"timeout": 15})
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    async with factory() as db, db.begin():
        await initialize_activity_changes(db)
        native_scope = ChatScope(platform="test", account_id="bot", channel_id="chat")
        db.add(native_scope)
        await db.flush()
        source = ContextSession(scope_id=native_scope.id, sequence=1, purpose="chat")
        db.add(source)
        await db.flush()
        turn = AgentTurn(session_id=source.id, sequence=1, user_id="alice", user_name="Alice")
        db.add(turn)
        await db.flush()
    monkeypatch.setattr(agent_events, "get_session", factory)
    monkeypatch.setattr(session_manager, "get_session", factory)
    try:
        yield SimpleNamespace(factory=factory, source=source, scope=native_scope, turn=turn)
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_change_and_source_mutation_rollback_together(change_db):
    database = change_db
    baseline = await activity_changes(database.source, after="", session_factory=database.factory)

    async def abort_mutation():
        async with database.factory() as db, db.begin():
            turn = await db.get(AgentTurn, database.turn.id)
            turn.status = "completed"
            await record_activity_change(
                db, scope_id=database.scope.id, session_id=database.source.id, kind="turn", ref=turn.turn_ref
            )
            raise RuntimeError("abort caller transaction")

    with pytest.raises(RuntimeError):
        await abort_mutation()
    page = await activity_changes(database.source, after=baseline["change_cursor"], session_factory=database.factory)
    assert page["changes"] == []
    async with database.factory() as db:
        assert (await db.get(AgentTurn, database.turn.id)).status == "running"
        assert (await db.get(ActivityChangeState, 1)).last_id == 0


@pytest.mark.asyncio
async def test_in_place_background_completion_has_new_revision(change_db):
    database = change_db
    await agent_events.persist_agent_events(
        database.turn.id,
        [
            AgentEventDraft(
                sequence=1,
                attempt=1,
                event_type="tool_result",
                tool_name="tag_image",
                execution_ref="execution-real",
                status="pending",
                payload={"result": {"status": "pending"}},
                model_visible=False,
            )
        ],
    )
    baseline = await activity_changes(database.source, after="", session_factory=database.factory)
    assert await agent_events.settle_background_tool_result(
        database.turn.id,
        "execution-real",
        status="succeeded",
        effect="state_updated",
        result={"status": "collected"},
        duration_ms=93000,
        wait_seconds=0,
    )
    page = await activity_changes(database.source, after=baseline["change_cursor"], session_factory=database.factory)
    assert [(row["kind"], row["ref"]) for row in page["changes"]] == [("turn", database.turn.turn_ref)]
    async with database.factory() as db:
        events = (await db.scalars(select(AgentEvent).where(AgentEvent.turn_id == database.turn.id))).all()
        assert len(events) == 1
        assert events[0].status == "succeeded"
        assert json.loads(events[0].payload_json)["result"]["status"] == "collected"


@pytest.mark.asyncio
async def test_memory_update_change_uses_callers_transaction(change_db):
    database = change_db
    async with database.factory() as db, db.begin():
        event = AgentEvent(
            turn_id=database.turn.id,
            sequence=1,
            event_type="memory_extraction",
            payload_json='{"changes":{}}',
            status="running",
            model_visible=False,
        )
        db.add(event)
        await db.flush()
        event_id = event.id
    baseline = await activity_changes(database.source, after="", session_factory=database.factory)

    async def abort_evaluation():
        async with database.factory() as db, db.begin():
            await update_extraction_events(db, [event_id], status="succeeded", payload={"changes": {"profile_patches": 1}})
            raise RuntimeError("memory commit failed")

    with pytest.raises(RuntimeError):
        await abort_evaluation()
    assert (await activity_changes(database.source, after=baseline["change_cursor"], session_factory=database.factory))[
        "changes"
    ] == []
    async with database.factory() as db, db.begin():
        await update_extraction_events(db, [event_id], status="succeeded", payload={"changes": {"profile_patches": 1}})
    page = await activity_changes(database.source, after=baseline["change_cursor"], session_factory=database.factory)
    assert page["changes"][0]["ref"] == database.turn.turn_ref
    assert page["changes"][0]["session_id"] == database.source.id


@pytest.mark.asyncio
async def test_bounded_change_pages_never_skip_same_reference_mutations(change_db):
    database = change_db
    baseline = await activity_changes(database.source, after="", session_factory=database.factory)
    async with database.factory() as db, db.begin():
        for number in range(11):
            await record_activity_change(
                db,
                scope_id=database.scope.id,
                session_id=database.source.id,
                kind="message",
                ref="same-message",
                deleted=number == 10,
            )
    cursor = baseline["change_cursor"]
    rows = []
    while True:
        page = await activity_changes(database.source, after=cursor, limit=3, session_factory=database.factory)
        rows.extend(page["changes"])
        cursor = page["change_cursor"]
        if not page["has_more_changes"]:
            break
    assert [row["id"] for row in rows] == list(range(1, 12))
    assert rows[-1]["deleted"] is True
    assert len({row["revision"] for row in rows}) == 11


@pytest.mark.asyncio
async def test_other_scope_changes_do_not_leak_and_related_sessions_remain_candidates(change_db):
    database = change_db
    baseline = await activity_changes(database.source, after="", session_factory=database.factory)
    async with database.factory() as db, db.begin():
        await record_activity_change(db, scope_id=database.scope.id + 100, session_id=None, kind="turn", ref="foreign")
        await record_activity_change(
            db,
            scope_id=database.scope.id,
            session_id=database.source.id + 50,
            kind="turn",
            ref="related-native-session",
        )
    page = await activity_changes(database.source, after=baseline["change_cursor"], session_factory=database.factory)
    assert [row["ref"] for row in page["changes"]] == ["related-native-session"]
    assert not page["has_more_changes"]
    assert (await activity_changes(database.source, after=page["change_cursor"], session_factory=database.factory))[
        "changes"
    ] == []


@pytest.mark.asyncio
async def test_expired_or_restored_cursor_explicitly_requires_reset(change_db):
    database = change_db
    initial = await activity_changes(database.source, after="", session_factory=database.factory)
    async with database.factory() as db, db.begin():
        await record_activity_change(
            db, scope_id=database.scope.id, session_id=database.source.id, kind="message", ref="one"
        )
        state = await db.get(ActivityChangeState, 1)
        state.retained_after = 1
    page = await activity_changes(database.source, after=initial["change_cursor"], session_factory=database.factory)
    assert page["reset_required"] is True
    assert page["changes"] == []
    async with database.factory() as db, db.begin():
        state = await db.get(ActivityChangeState, 1)
        state.epoch = "restored-database-epoch"
    assert (await activity_changes(database.source, after=page["change_cursor"], session_factory=database.factory))[
        "reset_required"
    ] is True
    fake = SimpleNamespace(id=database.source.id, scope_id=database.source.scope_id, session_ref="another-session")
    with pytest.raises(CompanionAdminError):
        await activity_changes(fake, after=initial["change_cursor"], session_factory=database.factory)


@pytest.mark.asyncio
async def test_counter_serializes_commit_order_across_writers(change_db):
    database = change_db
    baseline = await activity_changes(database.source, after="", session_factory=database.factory)
    first_reserved, release_first, second_started = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def first():
        async with database.factory() as db, db.begin():
            await record_activity_change(
                db, scope_id=database.scope.id, session_id=database.source.id, kind="message", ref="first"
            )
            first_reserved.set()
            await release_first.wait()

    async def second():
        second_started.set()
        async with database.factory() as db, db.begin():
            await record_activity_change(
                db, scope_id=database.scope.id, session_id=database.source.id, kind="message", ref="second"
            )

    first_task = asyncio.create_task(first())
    await asyncio.wait_for(first_reserved.wait(), 5)
    second_task = asyncio.create_task(second())
    await asyncio.wait_for(second_started.wait(), 5)
    try:
        before_commit = await activity_changes(
            database.source, after=baseline["change_cursor"], session_factory=database.factory
        )
        assert before_commit["changes"] == []
    finally:
        release_first.set()
        await asyncio.wait_for(asyncio.gather(first_task, second_task), 10)
    after_commit = await activity_changes(
        database.source, after=baseline["change_cursor"], session_factory=database.factory
    )
    assert [(row["id"], row["ref"]) for row in after_commit["changes"]] == [(1, "first"), (2, "second")]


def test_event_payload_parse_cache_invalidates_on_in_place_mutation():
    event = AgentEvent(turn_id=1, sequence=1, event_type="tool_result", payload_json='{"status":"pending"}')
    first = agent_events.load_event_payload(event)
    assert agent_events.load_event_payload(event) is first
    event.payload_json = '{"status":"succeeded"}'
    assert agent_events.load_event_payload(event) == {"status": "succeeded"}
    assert agent_events.load_event_payload(event) is not first


@pytest.mark.asyncio
async def test_companion_autoflush_updates_and_binding_removal_emit_exact_refs(change_db):
    database = change_db
    async with transaction(database.factory) as db:
        native = ContextSession(scope_id=database.scope.id, sequence=2, purpose="companion")
        db.add(native)
        await db.flush()
        turn = AgentTurn(
            session_id=native.id, sequence=1, trigger_kind="autonomous", user_id="alice", user_name="Alice"
        )
        db.add(turn)
        await db.flush()
        review = CompanionReview(
            lease_token="review-exact",
            scope_id=database.scope.id,
            persona_key="alpha",
            mode_revision=1,
            context_revision=1,
            life_version=1,
            lease_deadline=AT + timedelta(minutes=5),
            budget_day="2026-10-20",
            started_at=AT,
        )
        contact = CompanionContact(
            attempt_ref="contact-exact",
            scope_id=database.scope.id,
            persona_key="alpha",
            policy_revision=1,
            context_revision=1,
            origin_review_token="review-exact",
            member_ref="member-alice",
            member_version=1,
            user_id="alice",
            platform_user_id="platform-alice",
            display_name="Alice",
            proposal_key="greeting",
            identity="greeting-unique",
            proposal_json="{}",
            limits_json="{}",
            budget_day="2026-10-20",
            lease_token="contact-lease",
            lease_deadline=AT + timedelta(minutes=5),
            turn_id=turn.id,
            created_at=AT,
        )
        db.add_all([review, contact])
    baseline = await activity_changes(database.source, after="", session_factory=database.factory)
    async with transaction(database.factory) as db:
        review = await db.get(CompanionReview, "review-exact")
        review.status = "completed"
        await db.flush()  # Capture must survive this history-clearing autoflush.
        review.reason = "committed"
        contact = await db.get(CompanionContact, "contact-exact")
        contact.status = "delivered"
        contact.confirmed_receipts_json = '["native-confirmed-receipt"]'
        await db.flush()
    page = await activity_changes(database.source, after=baseline["change_cursor"], session_factory=database.factory)
    assert {(item["kind"], item["ref"]) for item in page["changes"]} == {
        ("review", "review-exact"),
        ("turn", turn.turn_ref),
    }
    assert len(page["changes"]) == 2
    async with transaction(database.factory) as db:
        contact = await db.get(CompanionContact, "contact-exact")
        contact.turn_id = None
    removed = await activity_changes(database.source, after=page["change_cursor"], session_factory=database.factory)
    tombstone = next(item for item in removed["changes"] if item["kind"] == "turn")
    assert tombstone["ref"] == turn.turn_ref
    assert tombstone["deleted"] is True
    assert tombstone["session_id"] == native.id
    rollback_cursor = removed["change_cursor"]

    async def abort_review():
        async with transaction(database.factory) as db:
            review = await db.get(CompanionReview, "review-exact")
            review.reason = "must roll back"
            await db.flush()
            raise RuntimeError("abort companion mutation")

    with pytest.raises(RuntimeError):
        await abort_review()
    assert (await activity_changes(database.source, after=rollback_cursor, session_factory=database.factory))[
        "changes"
    ] == []
