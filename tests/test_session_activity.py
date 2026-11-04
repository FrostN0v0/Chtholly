"""Ordinary conversation activity ownership and stable bounded pagination."""

from __future__ import annotations

import json
import asyncio
from pathlib import Path
from datetime import datetime, timedelta

import httpx
import pytest
import pytest_asyncio
from arclet.entari.config import EntariConfig

if not hasattr(EntariConfig, "instance"):
    EntariConfig.instance = EntariConfig.load(Path(__file__).resolve().parents[1] / "entari.full.example.yml")

from fastapi import FastAPI, Request, HTTPException
from sqlalchemy import func, event as sqlalchemy_event, select
from entari_plugin_database import Base
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from plugins.llm_chat import agent_admin, personality, agent_events, session_manager, session_inspection
from plugins.llm_chat.config import LLMChatConfig
from plugins.llm_chat.models import (
    AgentTurn,
    ChatScope,
    AgentEvent,
    ReminderTask,
    ContextSession,
    ReminderOccurrence,
    SessionPersonaSnapshot,
)
from plugins.llm_chat.agent_admin import AgentAdminError, AgentAdminService
from plugins.llm_chat.agent_webui_api import create_agent_sessions_router
from plugins.llm_chat.activity_changes import record_activity_change, initialize_activity_changes
from plugins.llm_chat.companion.models import CompanionMember, CompanionReview, CompanionContact, CompanionChatEvidence
from plugins.llm_chat.questions.models import PendingQuestion
from plugins.llm_chat.conversation_journal import store as journal_store
from plugins.llm_chat.conversation_journal.models import JournalMessage, JournalTurnSource, JournalMessageVersion
from plugins.llm_chat.conversation_journal.projection import MessageProjection

AT = datetime(2026, 10, 20, 12)
PREFIX = "/api/llm-chat/sessions"


@pytest_asyncio.fixture
async def activity_db(monkeypatch):
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    for module in (agent_admin, agent_events, personality, session_inspection, session_manager):
        monkeypatch.setattr(module, "get_session", factory)
    async with factory() as db:
        await initialize_activity_changes(db)
        await db.commit()
    await journal_store.initialize_journal_store(session_factory=factory, now=AT)
    service = AgentAdminService(LLMChatConfig(), [])
    try:
        yield factory, service
    finally:
        await service.aclose()
        await engine.dispose()


async def _scope(db, channel="source", account="bot"):
    row = ChatScope(platform="test", account_id=account, channel_id=channel)
    db.add(row)
    await db.flush()
    return row


async def _session(db, scope, *, purpose="chat", persona="alpha", task="", at=AT - timedelta(days=1)):
    sequence = 1 + (
        await db.scalar(
            select(func.coalesce(func.max(ContextSession.sequence), 0)).where(ContextSession.scope_id == scope.id)
        )
    )
    row = ContextSession(scope_id=scope.id, sequence=sequence, purpose=purpose, reminder_task_ref=task, created_at=at)
    db.add(row)
    await db.flush()
    if persona is not None:
        db.add(SessionPersonaSnapshot(session_id=row.id, snapshot_json=json.dumps({"key": persona})))
    return row


async def _turn(db, session, *, trigger="message", user="alice", at=AT, message="message"):
    sequence = 1 + (
        await db.scalar(
            select(func.coalesce(func.max(AgentTurn.sequence), 0)).where(AgentTurn.session_id == session.id)
        )
    )
    row = AgentTurn(
        session_id=session.id,
        sequence=sequence,
        trigger_kind=trigger,
        user_id=user,
        user_name=user,
        trigger_message_id=message,
        status="completed",
        created_at=at,
        finished_at=at,
    )
    db.add(row)
    await db.flush()
    return row


async def _event(db, turn, kind, payload, *, status="recorded", visible=False):
    sequence = 1 + (
        await db.scalar(select(func.coalesce(func.max(AgentEvent.sequence), 0)).where(AgentEvent.turn_id == turn.id))
    )
    row = AgentEvent(
        turn_id=turn.id,
        sequence=sequence,
        event_type=kind,
        payload_json=json.dumps(payload),
        model_visible=visible,
        status=status,
    )
    db.add(row)
    await db.flush()
    return row


async def _review(db, scope, source, ref, *, explicit=True, persona="alpha", evidence=None, at=AT):
    row = CompanionReview(
        lease_token=ref,
        scope_id=scope.id,
        persona_key=persona,
        mode_revision=1,
        context_revision=1,
        life_version=1,
        lease_deadline=at + timedelta(minutes=5),
        budget_day="2026-10-20",
        status="completed",
        started_at=at,
        finished_at=at,
        committed_life_version=2,
    )
    db.add(row)
    native_session = await _session(db, scope, purpose="companion_reflection", persona=persona)
    native = await _turn(db, native_session, trigger="reflection", user="", at=at)
    payload = {"lease_token": ref}
    if explicit:
        payload["source_session_ref"] = source.session_ref if source is not None else None
    await _event(db, native, "companion_reflection", payload, status="started")
    if evidence is not None:
        await _event(db, native, "companion_state", {"members": evidence})
    return row, native


async def _member(db, scope, *, user="alice", platform_user="qq-alice", ref="member_alice", persona="alpha"):
    row = CompanionMember(
        scope_id=scope.id,
        persona_key=persona,
        member_ref=ref,
        user_id=user,
        platform_user_id=platform_user,
        display_name=user,
        last_user_at=AT,
    )
    db.add(row)
    await db.flush()
    return row


async def _contact(db, scope, source, member, ref, *, review="none", at=AT):
    native_session = await _session(db, scope, purpose="companion", persona=member.persona_key)
    native = await _turn(db, native_session, trigger="autonomous", user=member.user_id, at=at)
    if source is not None:
        await _event(
            db,
            native,
            "context_snapshot",
            {
                "selection": {
                    "ordinary_chat": {
                        "status": "present",
                        "session_ref": source.session_ref,
                        "included_turn_refs": [],
                    }
                }
            },
        )
    row = CompanionContact(
        attempt_ref=ref,
        scope_id=scope.id,
        persona_key=member.persona_key,
        mode_revision=1,
        context_revision=1,
        origin_review_token=review,
        member_ref=member.member_ref,
        member_version=0,
        user_id=member.user_id,
        platform_user_id=member.platform_user_id,
        display_name=member.display_name,
        proposal_key=ref,
        identity=ref,
        proposal_json="{}",
        limits_json="{}",
        budget_day="2026-10-20",
        lease_token="private-contact-lease",
        lease_deadline=AT,
        turn_id=native.id,
        status="confirmed",
        created_at=at,
    )
    db.add(row)
    await db.flush()
    return row, native


async def _task(db, scope, turn, ref, **overrides):
    values = {
        "task_ref": ref,
        "platform": scope.platform,
        "account_id": scope.account_id,
        "source_scope_id": scope.id,
        "source_channel_id": scope.channel_id,
        "unified_user_id": turn.user_id,
        "platform_user_id": "qq-alice",
        "delivery_target_type": "channel",
        "delivery_channel_id": scope.channel_id,
        "goal": "A recorded reminder",
        "source_turn_ref": str(turn.id),
        "source_event_ref": turn.trigger_message_id,
        "due_at": AT,
        "created_at": AT,
    }
    values.update(overrides)
    row = ReminderTask(**values)
    db.add(row)
    await db.flush()
    return row


async def _all(service, source, *, limit=100):
    items, cursor, seen = [], "", set()
    while True:
        page = await service.list_activity(source.session_ref, limit=limit, cursor=cursor)
        items = page["items"] + items
        cursor = page["next_cursor"]
        if cursor is None:
            return items
        assert cursor not in seen
        seen.add(cursor)
        assert len(seen) < 30


@pytest.mark.asyncio
async def test_existing_endpoint_unions_validated_activity_without_duplicate_occurrence(activity_db):
    factory, service = activity_db
    async with factory() as db:
        scope = await _scope(db)
        destination_scope = await _scope(db, "other-destination")
        source = await _session(db, scope)
        direct = await _turn(db, source)
        member = await _member(db, scope)
        review, reflection = await _review(db, scope, source, "review_owned")
        _, contact = await _contact(db, scope, source, member, "contact_owned", review=review.lease_token)
        task = await _task(db, scope, direct, "task_owned", delivery_channel_id=destination_scope.channel_id)
        native_session = await _session(db, destination_scope, purpose="reminder", task=task.task_ref)
        scheduled = await _turn(db, native_session, trigger="scheduled")
        db.add_all(
            [
                ReminderOccurrence(
                    task_ref=task.task_ref,
                    sequence=1,
                    turn_ref=scheduled.turn_ref,
                    scheduled_at=AT,
                    started_at=AT,
                    state="completed",
                    confirmed_count=1,
                    lease_token="private-reminder-lease",
                    confirmed_receipts_json='["private-receipt"]',
                ),
                ReminderOccurrence(task_ref=task.task_ref, sequence=2, scheduled_at=AT, state="paused"),
                ReminderOccurrence(task_ref=task.task_ref, sequence=3, turn_ref=direct.turn_ref, scheduled_at=AT),
            ]
        )
        await db.commit()
    app = FastAPI()
    app.include_router(create_agent_sessions_router(service, asset_dir=Path("plugins/llm_chat/webui_sessions")))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        native = (await client.get(f"{PREFIX}/sessions/{source.session_ref}/turns")).json()
        assert [row["turn_ref"] for row in native["items"]] == [direct.turn_ref]
        assert "next_cursor" not in native
        response = await client.get(f"{PREFIX}/sessions/{source.session_ref}/turns", params={"view": "activity"})
        assert response.status_code == 200
        body = response.json()
        assert body["success"] is True
        assert body["next_cursor"] is None
        items = body["items"]
        assert {item["key"] for item in items} == {
            f"turn:{direct.turn_ref}",
            f"review:{review.lease_token}",
            f"turn:{contact.turn_ref}",
            f"reminder:{task.task_ref}",
            f"turn:{scheduled.turn_ref}",
            f"occurrence:{task.task_ref}:2",
            f"occurrence:{task.task_ref}:3",
        }
        assert f"turn:{reflection.turn_ref}" not in {item["key"] for item in items}
        execution = next(item for item in items if item["key"] == f"turn:{scheduled.turn_ref}")
        assert execution["turn"]["purpose"] == "reminder"
        assert execution["turn"]["trigger_kind"] == "scheduled"
        assert execution["native_session_ref"] == native_session.session_ref
        assert execution["destination"]["scope_ref"] == destination_scope.scope_ref
        assert execution["destination"]["is_source_scope"] is False
        assert execution["reminder"]["source_turn_ref"] == direct.turn_ref
        fallback = [item for item in items if item["kind"] == "reminder_occurrence"]
        assert {item["recording_status"] for item in fallback} == {"missing", "invalid"}
        encoded = json.dumps(body)
        assert "private-reminder-lease" not in encoded
        assert "private-contact-lease" not in encoded
        assert "private-receipt" not in encoded
        assert all(item["scope_ref"] == scope.scope_ref and item["session_ref"] == source.session_ref for item in items)
    paginated = await _all(service, source, limit=2)
    assert len(paginated) == len(items)
    assert {item["key"] for item in paginated} == {item["key"] for item in items}


@pytest.mark.asyncio
async def test_reminder_creation_requires_exact_numeric_scope_account_owner_and_event(activity_db):
    factory, service = activity_db
    async with factory() as db:
        scope = await _scope(db)
        foreign_scope = await _scope(db, "foreign")
        source = await _session(db, scope)
        turn = await _turn(db, source)
        valid = await _task(db, scope, turn, "valid")
        bad_values = [
            {"account_id": "other-bot"},
            {"platform": "other-platform"},
            {"source_scope_id": foreign_scope.id},
            {"source_channel_id": "wrong-channel"},
            {"unified_user_id": "mallory"},
            {"source_event_ref": "wrong-message"},
            {"source_turn_ref": turn.turn_ref},
            {"source_turn_ref": f"0{turn.id}"},
            {"source_turn_ref": "999999"},
        ]
        for number, values in enumerate(bad_values):
            task = await _task(db, scope, turn, f"invalid_{number}", **values)
            db.add(ReminderOccurrence(task_ref=task.task_ref, sequence=1, scheduled_at=AT))
        await db.commit()
    items = await _all(service, source)
    assert [item["reminder"]["task_ref"] for item in items if item["kind"] == "reminder"] == [valid.task_ref]
    assert not any(item["kind"] == "reminder_occurrence" for item in items)


@pytest.mark.asyncio
async def test_review_saved_source_is_historical_and_legacy_evidence_has_real_member_ownership(activity_db):
    factory, service = activity_db
    async with factory() as db:
        scope = await _scope(db)
        foreign_scope = await _scope(db, "foreign")
        source = await _session(db, scope)
        newer = await _session(db, scope)
        foreign = await _session(db, foreign_scope)
        wrong_persona = await _session(db, scope, persona="beta")
        background = await _session(db, scope, purpose="companion")
        direct = await _turn(db, source, at=AT - timedelta(minutes=1))
        alice = await _member(db, scope)
        bob = await _member(db, scope, user="bob", platform_user="qq-bob", ref="member_bob")
        db.add_all(
            [
                CompanionChatEvidence(
                    scope_id=scope.id,
                    persona_key="alpha",
                    turn_id=direct.id,
                    member_ref=alice.member_ref,
                    received_at=AT,
                ),
                CompanionChatEvidence(
                    scope_id=scope.id, persona_key="alpha", turn_id=direct.id, member_ref=bob.member_ref, received_at=AT
                ),
            ]
        )
        await _review(db, scope, source, "saved")
        await _review(db, scope, newer, "newer-only")
        await _review(db, scope, foreign, "wrong-scope")
        await _review(db, scope, wrong_persona, "wrong-persona")
        await _review(db, scope, background, "background-source")
        await _review(
            db,
            scope,
            None,
            "explicit-missing",
            evidence=[
                {
                    "member_ref": alice.member_ref,
                    "known_evidence_turn_ids": [direct.id],
                }
            ],
        )
        await _review(
            db,
            scope,
            None,
            "legacy-valid",
            explicit=False,
            evidence=[
                {
                    "member_ref": alice.member_ref,
                    "known_evidence_turn_ids": [direct.id],
                }
            ],
        )
        await _review(
            db,
            scope,
            None,
            "legacy-forged-member",
            explicit=False,
            evidence=[
                {
                    "member_ref": bob.member_ref,
                    "known_evidence_turn_ids": [direct.id],
                }
            ],
        )
        await _review(db, scope, None, "legacy-missing", explicit=False)
        await _review(db, scope, source, "native-persona-mismatch", persona="beta")
        await db.commit()
    refs = {item["review"]["review_ref"] for item in await _all(service, source) if item["kind"] == "review"}
    assert refs == {"saved", "legacy-valid"}
    newer_refs = {item["review"]["review_ref"] for item in await _all(service, newer) if item["kind"] == "review"}
    assert newer_refs == {"newer-only"}
    archive = await service.companion_reviews(scope.scope_ref, limit=100)
    by_ref = {item["review_ref"]: item for item in archive["items"]}
    assert by_ref["saved"]["activity_session_refs"] == [source.session_ref]
    assert by_ref["legacy-valid"]["activity_association"] == "assigned"
    assert by_ref["newer-only"]["activity_session_refs"] == [newer.session_ref]
    for ref in ("wrong-scope", "explicit-missing", "legacy-forged-member", "legacy-missing"):
        assert by_ref[ref]["activity_association"] == "unassigned"
        assert by_ref[ref]["activity_session_refs"] == []


@pytest.mark.asyncio
async def test_contacts_use_snapshot_or_validated_review_and_reject_wrong_native_member(activity_db):
    factory, service = activity_db
    async with factory() as db:
        scope = await _scope(db)
        source = await _session(db, scope)
        newer = await _session(db, scope)
        member = await _member(db, scope)
        review, _ = await _review(db, scope, source, "origin")
        _, both = await _contact(db, scope, source, member, "both", review=review.lease_token)
        _, origin = await _contact(db, scope, None, member, "origin-only", review=review.lease_token)
        _, later = await _contact(db, scope, newer, member, "later-snapshot", review=review.lease_token)
        invalid, _ = await _contact(db, scope, source, member, "wrong-member")
        invalid.platform_user_id = "someone-else"
        _, unrelated = await _contact(db, scope, newer, member, "unrelated")
        _, bad_trigger = await _contact(db, scope, source, member, "bad-trigger")
        bad_trigger.trigger_kind = "message"
        await db.commit()
    contacts = [item for item in await _all(service, source, limit=1) if item.get("relation") == "contact"]
    assert {item["turn"]["turn_ref"] for item in contacts} == {both.turn_ref, origin.turn_ref, later.turn_ref}
    assert len(contacts) == 3
    assert unrelated.turn_ref not in {item["turn"]["turn_ref"] for item in contacts}
    assert all(item["turn"]["purpose"] == "companion" for item in contacts)


@pytest.mark.asyncio
async def test_activity_cursor_crosses_equal_timestamps_and_ignores_concurrent_backdated_rows(activity_db):
    factory, service = activity_db
    async with factory() as db:
        scope = await _scope(db)
        source = await _session(db, scope)
        other = await _session(db, scope)
        expected = {f"turn:{(await _turn(db, source)).turn_ref}" for _ in range(115)}
        await db.commit()
    first = await service.list_activity(source.session_ref, limit=7)
    cursor = first["next_cursor"]
    assert cursor
    with pytest.raises(AgentAdminError, match="cursor"):
        await service.list_activity(other.session_ref, cursor=cursor)
    with pytest.raises(AgentAdminError, match="cursor"):
        await service.list_activity(source.session_ref, cursor="not-a-cursor")
    async with factory() as db:
        new_turn = await _turn(db, source, at=AT - timedelta(hours=1))
        await db.commit()
    keys = [item["key"] for item in first["items"]]
    while cursor:
        page = await service.list_activity(source.session_ref, limit=7, cursor=cursor)
        assert len(page["items"]) <= 7
        assert [item["key"] for item in page["items"]] == sorted(item["key"] for item in page["items"])
        keys.extend(item["key"] for item in page["items"])
        cursor = page["next_cursor"]
    assert len(keys) == len(set(keys)) == 115
    assert set(keys) == expected
    assert f"turn:{new_turn.turn_ref}" not in keys
    assert f"turn:{new_turn.turn_ref}" in {item["key"] for item in await _all(service, source)}


@pytest.mark.asyncio
async def test_invalid_candidates_do_not_silently_cap_older_valid_activity(activity_db):
    factory, service = activity_db
    async with factory() as db:
        scope = await _scope(db)
        source = await _session(db, scope)
        direct = await _turn(db, source, at=AT - timedelta(hours=1))
        for number in range(205):
            db.add(
                CompanionReview(
                    lease_token=f"unrecorded-{number:04d}",
                    scope_id=scope.id,
                    persona_key="alpha",
                    mode_revision=1,
                    context_revision=1,
                    life_version=1,
                    lease_deadline=AT,
                    budget_day="2026-10-20",
                    started_at=AT,
                )
            )
        await db.commit()
    first = await service.list_activity(source.session_ref)
    assert first["items"] == []
    assert first["next_cursor"]
    items = await _all(service, source)
    assert [item["key"] for item in items] == [f"turn:{direct.turn_ref}"]


@pytest.mark.asyncio
async def test_api_validates_activity_view_and_filters_ordinary_sessions_before_limit(activity_db, monkeypatch):
    factory, service = activity_db
    async with factory() as db:
        scope = await _scope(db)
        source = await _session(db, scope)
        background = await _session(db, scope, purpose="companion_reflection")
        invalid_chat = await _session(db, scope, task="not-ordinary")
        await db.commit()

    app = FastAPI()
    app.include_router(create_agent_sessions_router(service, asset_dir=Path("plugins/llm_chat/webui_sessions")))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        path = f"{PREFIX}/scopes/{scope.scope_ref}/sessions"
        ordinary = await client.get(path, params={"purpose": "chat", "limit": 1})
        assert [item["session_ref"] for item in ordinary.json()["items"]] == [source.session_ref]
        assert "prompt" not in ordinary.text
        native = await client.get(path, params={"limit": 1})
        assert native.json()["items"][0]["session_ref"] == invalid_chat.session_ref
        assert (await client.get(path, params={"purpose": "unknown"})).status_code == 400
        turns = f"{PREFIX}/sessions/{source.session_ref}/turns"
        assert (await client.get(turns, params={"view": "unknown"})).status_code == 400
        assert (await client.get(turns, params={"view": "activity", "limit": 101})).status_code == 422
        assert (await client.get(turns, params={"view": "activity", "cursor": "x" * 1501})).status_code == 422
        for session in (background, invalid_chat):
            response = await client.get(f"{PREFIX}/sessions/{session.session_ref}/turns", params={"view": "activity"})
            assert response.status_code == 400
            assert response.json()["code"] == "invalid_activity_session"
        missing = await client.get(f"{PREFIX}/sessions/session_missing/turns", params={"view": "activity"})
        assert missing.status_code == 404


@pytest.mark.asyncio
async def test_occurrence_rejects_foreign_account_and_ambiguous_native_turn(activity_db):
    factory, service = activity_db
    async with factory() as db:
        scope = await _scope(db)
        foreign = await _scope(db, "source", account="other-bot")
        source = await _session(db, scope)
        creation = await _turn(db, source)
        task = await _task(db, scope, creation, "owned-task")
        native_session = await _session(db, scope, purpose="reminder", task=task.task_ref)
        native = await _turn(db, native_session, trigger="scheduled")
        foreign_session = await _session(db, foreign, purpose="reminder", task=task.task_ref)
        foreign_turn = await _turn(db, foreign_session, trigger="scheduled")
        db.add_all(
            [
                ReminderOccurrence(task_ref=task.task_ref, sequence=1, turn_ref=native.turn_ref, scheduled_at=AT),
                ReminderOccurrence(task_ref=task.task_ref, sequence=2, turn_ref=native.turn_ref, scheduled_at=AT),
                ReminderOccurrence(task_ref=task.task_ref, sequence=3, turn_ref=foreign_turn.turn_ref, scheduled_at=AT),
            ]
        )
        await db.commit()
    items = await _all(service, source, limit=1)
    occurrences = [item for item in items if item["kind"] == "reminder_occurrence"]
    assert len(occurrences) == 3
    assert all(item["recording_status"] == "invalid" for item in occurrences)
    assert all(item["occurrence"]["turn_ref"] is None for item in occurrences)
    assert not any(item.get("relation") == "reminder" for item in items)


@pytest.mark.asyncio
async def test_navigation_is_keyset_paged_and_does_not_load_persona_prompts(activity_db):
    factory, service = activity_db
    async with factory() as db:
        scopes = [await _scope(db, f"channel-{number}") for number in range(45)]
        source = await _session(db, scopes[0])
        for _ in range(44):
            await _session(db, scopes[0])
        snapshot = await db.get(SessionPersonaSnapshot, source.id)
        snapshot.snapshot_json = json.dumps({"key": "alpha", "name": "Alpha", "prompt": "PRIVATE PROMPT " * 10000})
        await db.commit()
    engine = factory.kw["bind"]
    statements = []

    def capture(_connection, _cursor, statement, _parameters, _context, _many):
        if statement.lstrip().upper().startswith("SELECT"):
            statements.append(statement)

    sqlalchemy_event.listen(engine.sync_engine, "before_cursor_execute", capture)
    try:
        first = await service.list_scopes(40)
        assert len(first["items"]) == 40
        assert first["next_cursor"]
        assert len(statements) == 1
        second = await service.list_scopes(40, cursor=first["next_cursor"])
        assert len(second["items"]) == 5
        assert second["next_cursor"] is None
        assert not ({item["scope_ref"] for item in first["items"]} & {item["scope_ref"] for item in second["items"]})
        statements.clear()
        page = await service.list_sessions(scopes[0].scope_ref, 40, purpose="chat")
        assert len(page["items"]) == 40
        assert page["next_cursor"]
        assert len(statements) == 2
        older = await service.list_sessions(scopes[0].scope_ref, 40, purpose="chat", cursor=page["next_cursor"])
        assert len(older["items"]) == 5
        assert "PRIVATE PROMPT" not in json.dumps(older)
        assert all("prompt" not in (item["persona"] or {}) for item in older["items"])
        assert all("chat_context_sessions.handoff_json" not in statement for statement in statements)
        with pytest.raises(AgentAdminError, match="cursor"):
            await service.list_sessions(scopes[1].scope_ref, cursor=page["next_cursor"], purpose="chat")
    finally:
        sqlalchemy_event.remove(engine.sync_engine, "before_cursor_execute", capture)


@pytest.mark.asyncio
async def test_activity_merges_message_question_coverage_and_in_place_changes(activity_db):
    factory, service = activity_db
    async with factory() as db:
        scope = await _scope(db)
        source = await _session(db, scope)
        native = await journal_store.observe_message(
            db,
            scope=scope,
            native_message_id="native-one",
            direction="incoming",
            speaker_id="alice",
            speaker_name="Alice",
            projection=MessageProjection("saved text " * 200, 1, "", False, "first"),
            observed_at=AT,
            created_at=AT,
        )
        turn = await _turn(db, source)
        turn.final_text = "PRIVATE FINAL " * 10000
        version = await db.scalar(select(JournalMessageVersion).where(JournalMessageVersion.message_id == native.id))
        applied = await _event(
            db,
            turn,
            "user_input",
            {
                "content": "saved text " * 200,
                "journal_source": {
                    "message_ref": native.message_ref,
                    "revision": version.version,
                    "native_message_id": native.native_message_id,
                },
            },
            visible=True,
        )
        db.add(
            JournalTurnSource(
                turn_id=turn.id, session_id=source.id, message_id=native.id, version_id=version.id, event_id=applied.id
            )
        )
        question = PendingQuestion(
            task_ref="logical-task",
            scope_id=scope.id,
            session_id=source.id,
            user_id="alice",
            platform_user_id="qq-alice",
            source_turn_id=turn.id,
            status="open",
            text="Which source?",
            options_json='["A","B"]',
            created_at=AT,
            expires_at=datetime.utcnow() + timedelta(days=1),
        )
        db.add(question)
        await db.flush()
        await record_activity_change(
            db, scope_id=scope.id, session_id=source.id, kind="question", ref=question.question_ref
        )
        other = await _session(db, scope)
        await db.commit()
    first = await service.list_activity(source.session_ref)
    assert {item["kind"] for item in first["items"]} == {"turn", "message", "question"}
    assert first["coverage"]
    assert first["change_cursor"]
    assert all(type(item["revision"]) is int for item in first["items"])
    turn_item = next(item for item in first["items"] if item["kind"] == "turn")
    assert turn_item["turn"]["message_directions_in_timeline"] == {"incoming": True, "outgoing": False}
    assert turn_item["turn"]["message_event_refs"]["incoming"] == [applied.event_ref]
    assert "messages_in_timeline" not in turn_item["turn"]
    assert turn_item["turn"]["message_refs"] == [native.message_ref]
    assert "final_text" not in turn_item["turn"]
    assert "PRIVATE FINAL" not in json.dumps(first)
    message_item = next(item for item in first["items"] if item["kind"] == "message")
    assert message_item["message"]["content_truncated"] is True
    assert len(message_item["message"]["content"]) <= 800
    assert message_item["message"]["images"] == [{"index": 0, "loadable": True}]
    assert message_item["message"]["source_revision"] == 1
    detail = await service.message_detail(source.session_ref, native.message_ref)
    assert detail["message"]["content"] == "saved text " * 200
    assert detail["scope_ref"] == scope.scope_ref
    assert detail["message"]["source_revision"] == 1
    assert detail["message"]["images"] == [{"index": 0, "loadable": True}]
    with pytest.raises(AgentAdminError) as denied:
        await service.message_detail(other.session_ref, native.message_ref)
    assert denied.value.status == 404
    with pytest.raises(AgentAdminError):
        await service.question_detail(other.session_ref, question.question_ref)
    async with factory() as db:
        persisted_scope = await db.get(ChatScope, scope.id)
        await journal_store.observe_message(
            db,
            scope=persisted_scope,
            native_message_id="native-one",
            direction="incoming",
            speaker_id="alice",
            speaker_name="Alice",
            projection=MessageProjection("edited saved text", 1, "", False, "second"),
            observed_at=AT + timedelta(minutes=1),
            mutation="update",
        )
        pending = await db.get(PendingQuestion, question.id)
        pending.status = "answered"
        pending.revision += 1
        await record_activity_change(
            db, scope_id=scope.id, session_id=source.id, kind="question", ref=question.question_ref
        )
        current = await db.get(AgentTurn, turn.id)
        current.status = "failed"
        await record_activity_change(db, scope_id=scope.id, session_id=source.id, kind="turn", ref=turn.turn_ref)
        await db.commit()
    delta = await service.list_activity(source.session_ref, after=first["change_cursor"])
    assert not delta["reset_required"]
    assert {item["key"] for item in delta["items"]} == {item["key"] for item in first["items"]}
    edited = next(item for item in delta["items"] if item["kind"] == "message")
    assert edited["message"]["content"] == "edited saved text"
    assert edited["revision"] > message_item["revision"]
    assert edited["message"]["source_revision"] == 2
    revised_card = next(item["turn"] for item in delta["items"] if item["kind"] == "turn")
    assert revised_card["message_directions_in_timeline"]["incoming"] is False
    assert revised_card["message_event_refs"]["incoming"] == []
    unchanged = await service.list_activity(source.session_ref, after=delta["change_cursor"])
    assert unchanged["items"] == []
    assert unchanged["removed_keys"] == []
    async with factory() as db:
        row = await db.get(JournalMessage, native.id)
        await db.delete(row)
        await record_activity_change(
            db, scope_id=scope.id, session_id=source.id, kind="message", ref=native.message_ref, deleted=True
        )
        await db.commit()
    removed = await service.list_activity(source.session_ref, after=delta["change_cursor"])
    assert removed["removed_keys"] == ["message:" + native.message_ref]
    assert not removed["reset_required"]


@pytest.mark.asyncio
async def test_bundle_loads_native_events_once_and_payload_chunks_are_revision_bound(activity_db, monkeypatch):
    factory, service = activity_db
    async with factory() as db:
        scope = await _scope(db)
        source = await _session(db, scope)
        turn = await _turn(db, source)
        recorded = await _event(db, turn, "tool_result", {"result": {"text": "distinct provider body " * 400}})
        await db.commit()
    calls = 0
    original_events = agent_admin.turn_events

    async def load_once(turn_id):
        nonlocal calls
        calls += 1
        return await original_events(turn_id)

    monkeypatch.setattr(agent_admin, "turn_events", load_once)
    parses = 0
    original_json_loads = json.loads

    def parse_once(value, *args, **kwargs):
        nonlocal parses
        if value == recorded.payload_json:
            parses += 1
        return original_json_loads(value, *args, **kwargs)

    monkeypatch.setattr(agent_events.json, "loads", parse_once)
    bundle = await service.turn_bundle(turn.turn_ref)
    assert calls == 1
    assert parses == 1
    monkeypatch.setattr(agent_events.json, "loads", original_json_loads)
    assert bundle["inspection"]["turn"]["turn_ref"] == turn.turn_ref
    assert [item["event_ref"] for item in bundle["events"]] == [recorded.event_ref]
    assert len(bundle["revision"]) == 64
    loads = 0
    original_lookup = AgentAdminService._event

    async def lookup(ref):
        nonlocal loads
        loads += 1
        return await original_lookup(ref)

    monkeypatch.setattr(AgentAdminService, "_event", staticmethod(lookup))
    page = await service.read_event_payload(recorded.event_ref, limit=256)
    second = await service.read_event_payload(
        recorded.event_ref, offset=page["next_offset"], limit=256, digest=page["digest"]
    )
    assert second["digest"] == page["digest"]
    assert loads == 1
    async with factory() as db:
        row = await db.get(AgentEvent, recorded.id)
        row.payload_json = json.dumps({"result": {"text": "different provider body " * 400}})
        await record_activity_change(db, scope_id=scope.id, session_id=source.id, kind="turn", ref=turn.turn_ref)
        await db.commit()
    with pytest.raises(AgentAdminError) as conflict:
        await service.read_event_payload(recorded.event_ref, offset=page["next_offset"], digest=page["digest"])
    assert conflict.value.code == "payload_revision_changed"
    assert conflict.value.status == 409


@pytest.mark.asyncio
async def test_restored_activity_routes_preserve_auth_scope_and_private_headers(activity_db):
    factory, service = activity_db
    async with factory() as db:
        scope = await _scope(db)
        source = await _session(db, scope)
        other = await _session(db, scope)
        turn = await _turn(db, source)
        record = await _event(db, turn, "tool_result", {"result": "private payload " * 100})
        await db.commit()

    async def authenticated(request: Request):
        if request.headers.get("x-admin") != "yes":
            raise HTTPException(status_code=401)

    app = FastAPI()
    app.include_router(
        create_agent_sessions_router(
            service, asset_dir=Path("plugins/llm_chat/webui_sessions"), auth_dependency=authenticated
        )
    )
    paths = [
        f"{PREFIX}/turns/{turn.turn_ref}/bundle",
        f"{PREFIX}/sessions/{source.session_ref}/messages/message_missing",
        f"{PREFIX}/scopes/{scope.scope_ref}/messages/message_missing/images/0?revision=1",
        f"{PREFIX}/sessions/{source.session_ref}/questions/question_missing",
    ]
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        for path in paths:
            response = await client.get(path)
            assert response.status_code == 401
            assert response.headers["cache-control"] == "private, no-store"
        client.headers["x-admin"] = "yes"
        assert (await client.get(paths[0])).status_code == 200
        for path in paths[1:]:
            assert (await client.get(path)).status_code == 404
        removed_paths = [
            f"{PREFIX}/scopes/{scope.scope_ref}/activity",
            f"{PREFIX}/scopes/{scope.scope_ref}/messages/message_missing",
            f"{PREFIX}/scopes/{scope.scope_ref}/questions/question_missing",
            f"{PREFIX}/scopes/{scope.scope_ref}/turns/{turn.turn_ref}/bundle",
            f"{PREFIX}/scopes/{scope.scope_ref}/events/{record.event_ref}/payload",
            f"{PREFIX}/sessions/{source.session_ref}/messages/message_missing/images/0",
        ]
        for path in removed_paths:
            assert (await client.get(path)).status_code == 404
        initial = await client.get(f"{PREFIX}/sessions/{source.session_ref}/turns", params={"view": "activity"})
        cursor = initial.json()["change_cursor"]
        wrong = await client.get(
            f"{PREFIX}/sessions/{other.session_ref}/turns", params={"view": "activity", "after": cursor}
        )
        assert wrong.status_code == 400
        assert wrong.json()["code"] == "invalid_cursor"
        payload = f"{PREFIX}/events/{record.event_ref}/payload"
        assert (await client.get(payload, params={"offset": 256})).status_code == 409
        first = (await client.get(payload, params={"limit": 256})).json()["item"]
        continuation = await client.get(
            payload, params={"offset": first["next_offset"], "limit": 256, "digest": first["digest"]}
        )
        assert continuation.status_code == 200
        assert continuation.headers["cache-control"] == "private, no-store"


@pytest.mark.asyncio
async def test_native_batched_evidence_keeps_host_authorship_aliases_and_legacy_fallback(activity_db):
    from plugins.llm_chat.models import RelationshipIdentity
    from plugins.llm_chat.companion.evidence import has_member_inputs

    factory, _service = activity_db
    async with factory() as db:
        scope = await _scope(db)
        source = await _session(db, scope)
        legacy = await _turn(db, source, user="alice")
        shared = await _turn(db, source, user="alice")
        await _event(db, shared, "user_input", {"content": "unattributed root"}, visible=True)
        await _event(
            db,
            shared,
            "user_input",
            {
                "own_text": "Bob's genuine words",
                "host_author": {
                    "version": 1,
                    "user_id": "bob",
                    "speaker_id": "qq-bob",
                    "source_message_id": "bob-source",
                    "directed": True,
                    "evidence_eligible": True,
                },
            },
            visible=True,
        )
        await _event(
            db,
            shared,
            "user_input",
            {
                "own_text": "Carol was merely observed",
                "host_author": {
                    "version": 1,
                    "user_id": "carol",
                    "speaker_id": "qq-carol",
                    "source_message_id": "carol-source",
                    "directed": False,
                    "evidence_eligible": False,
                },
            },
            visible=True,
        )
        db.add(RelationshipIdentity(source_user_id="qq-alice", target_user_id="alice", channel_id=scope.channel_id))
        await db.commit()
    async with factory() as db:
        values = await has_member_inputs(
            db,
            [
                (legacy, "qq-alice", "qq-alice"),
                (legacy, "mallory", "qq-mallory"),
                (shared, "alice", "qq-alice"),
                (shared, "bob", "qq-bob"),
                (shared, "carol", "qq-carol"),
            ],
            channel_id=scope.channel_id,
        )
    assert values[(legacy.id, "qq-alice", "qq-alice")] is True
    assert values[(legacy.id, "mallory", "qq-mallory")] is False
    assert values[(shared.id, "alice", "qq-alice")] is False
    assert values[(shared.id, "bob", "qq-bob")] is True
    assert values[(shared.id, "carol", "qq-carol")] is False


@pytest.mark.asyncio
async def test_activity_cursor_epoch_expiry_requires_explicit_reset(activity_db):
    from plugins.llm_chat.activity_changes import ActivityChangeState

    factory, service = activity_db
    async with factory() as db:
        scope = await _scope(db)
        source = await _session(db, scope)
        await _turn(db, source)
        await _turn(db, source)
        await db.commit()
    page = await service.list_activity(source.session_ref, limit=1)
    assert page["next_cursor"]
    async with factory() as db:
        state = await db.get(ActivityChangeState, 1)
        state.epoch = "new-durable-journal-epoch"
        await db.commit()
    delta = await service.list_activity(source.session_ref, after=page["change_cursor"])
    assert delta["reset_required"] is True
    assert delta["items"] == []
    older = await service.list_activity(source.session_ref, cursor=page["next_cursor"])
    assert older["reset_required"] is True
    assert older["items"] == []


@pytest.mark.asyncio
async def test_reflection_bundle_reuses_owned_events_for_review_detail(activity_db, monkeypatch):
    from plugins.llm_chat import companion_admin_queries

    factory, service = activity_db
    async with factory() as db:
        scope = await _scope(db)
        source = await _session(db, scope)
        review, native = await _review(db, scope, source, "single-bundle-review")
        await db.commit()

    async def no_second_audit_load(*_args, **_kwargs):
        raise AssertionError("The bundle must reuse its native event rows")

    monkeypatch.setattr(companion_admin_queries, "_audits", no_second_audit_load)
    bundle = await service.turn_bundle(native.turn_ref)
    assert bundle["inspection"]["companion"]["review"]["review_ref"] == review.lease_token
    assert [item["event_type"] for item in bundle["events"]] == ["companion_reflection"]


@pytest.mark.asyncio
async def test_directional_coverage_keeps_unlinked_supplements_and_blank_receipt_output(activity_db):
    factory, service = activity_db
    async with factory() as db:
        scope = await _scope(db)
        source = await _session(db, scope)
        incoming = await journal_store.observe_message(
            db,
            scope=scope,
            native_message_id="root-native",
            direction="incoming",
            speaker_id="alice",
            speaker_name="Alice",
            projection=MessageProjection("Genuine root", 0, "", False, "root-content"),
            observed_at=AT,
        )
        outgoing = await journal_store.observe_message(
            db,
            scope=scope,
            native_message_id="receipt-native",
            direction="outgoing",
            speaker_id="bot",
            speaker_name="Bot",
            projection=MessageProjection(
                "[confirmed; body unavailable]", 0, "", False, "blank-receipt", content_available=False
            ),
            observed_at=AT,
        )
        turn = await _turn(db, source)
        input_version = await db.scalar(
            select(JournalMessageVersion).where(JournalMessageVersion.message_id == incoming.id)
        )
        output_version = await db.scalar(
            select(JournalMessageVersion).where(JournalMessageVersion.message_id == outgoing.id)
        )
        root = await _event(
            db,
            turn,
            "user_input",
            {
                "content": "Genuine root",
                "journal_source": {
                    "message_ref": incoming.message_ref,
                    "revision": input_version.version,
                    "native_message_id": incoming.native_message_id,
                },
            },
            visible=True,
        )
        supplement = await _event(
            db, turn, "user_input", {"content": "Unstamped applied supplement", "steer_sequence": 2}, visible=True
        )
        receipt = await _event(
            db,
            turn,
            "message_delivery",
            {"content": "Labelled confirmed delivery", "confirmed_at": AT.isoformat()},
            status="confirmed",
        )
        receipt.effect = "confirmed"
        await _event(db, turn, "assistant_output", {"content": "Labelled legacy output"}, visible=True)
        db.add_all(
            [
                JournalTurnSource(
                    turn_id=turn.id,
                    session_id=source.id,
                    message_id=incoming.id,
                    version_id=input_version.id,
                    event_id=root.id,
                    relation="input",
                ),
                JournalTurnSource(
                    turn_id=turn.id,
                    session_id=source.id,
                    message_id=outgoing.id,
                    version_id=output_version.id,
                    event_id=receipt.id,
                    relation="delivery",
                ),
            ]
        )
        await db.commit()
    page = await service.list_activity(source.session_ref)
    card = next(item["turn"] for item in page["items"] if item["kind"] == "turn")
    assert card["message_directions_in_timeline"] == {"incoming": False, "outgoing": False}
    assert card["message_event_refs"]["incoming"] == [root.event_ref]
    assert supplement.event_ref not in card["message_event_refs"]["incoming"]
    assert card["message_event_refs"]["outgoing"] == []
    assert card["recording_status"] == "partial_native_messages"
    assert "messages_in_timeline" not in card
    bundle = await service.turn_bundle(turn.turn_ref)
    kinds = {event["event_type"] for event in bundle["events"]}
    assert {"user_input", "message_delivery", "assistant_output"} <= kinds
    assert any(output["content"] == "Labelled confirmed delivery" for output in bundle["inspection"]["outputs"])


@pytest.mark.asyncio
async def test_manual_transitions_cancel_resumed_tasks_after_commit_and_persona_unlock(activity_db, monkeypatch):
    from plugins.llm_chat import channel_turns
    from plugins.llm_chat.session_manager import BaselineFingerprint

    factory, service = activity_db
    async with factory() as db:
        scope = await _scope(db)
        source = await _session(db, scope)
        original_turn = await _turn(db, source)
        db.add(
            PendingQuestion(
                task_ref="manual-rollover-task",
                scope_id=scope.id,
                session_id=source.id,
                user_id="alice",
                platform_user_id="qq-alice",
                source_turn_id=original_turn.id,
                status="open",
                text="Waiting before rollover",
                expires_at=datetime.utcnow() + timedelta(days=1),
            )
        )
        await db.commit()

    async def baseline(_self, _scope, _persona):
        return BaselineFingerprint("test-model", "persona", "system", "tools", "policy")

    drained = []

    async def drain(scope_id):
        # A separate task cannot use the persona lock's same-task reentrancy.
        async def probe_lock():
            async with personality.persona_scope_lock(scope_id):
                return True

        assert await asyncio.wait_for(asyncio.create_task(probe_lock()), timeout=1)
        async with factory() as db:
            questions = (await db.scalars(select(PendingQuestion).where(PendingQuestion.scope_id == scope_id))).all()
            assert questions
            assert all(question.status == "reset" for question in questions)
        drained.append(scope_id)

    monkeypatch.setattr(AgentAdminService, "_baseline", baseline)
    monkeypatch.setattr(channel_turns, "cancel_resumed_participant_turns", drain)
    rolled = await service.rollover(scope.scope_ref, source.session_ref, carry_handoff=False)
    current = await service._session(rolled["session_ref"])
    async with factory() as db:
        resumed_turn = await _turn(db, current)
        db.add(
            PendingQuestion(
                task_ref="manual-reset-task",
                scope_id=scope.id,
                session_id=current.id,
                user_id="alice",
                platform_user_id="qq-alice",
                source_turn_id=resumed_turn.id,
                status="resuming",
                text="Resuming before reset",
                expires_at=datetime.utcnow() + timedelta(days=1),
            )
        )
        await db.commit()
    await service.hard_reset(scope.scope_ref)
    assert drained == [scope.id, scope.id]


@pytest.mark.asyncio
async def test_session_details_and_paging_are_owned_read_only_and_keep_image_revisions(activity_db):
    factory, service = activity_db
    async with factory() as db:
        scope = await _scope(db)
        source = await _session(db, scope)
        turn = await _turn(db, source)
        native = await journal_store.observe_message(
            db,
            scope=scope,
            native_message_id="owned-image-message",
            direction="incoming",
            speaker_id="alice",
            speaker_name="Alice",
            projection=MessageProjection("owned body", 1, "", False, "owned-image"),
            observed_at=AT,
            created_at=AT,
        )
        question = PendingQuestion(
            task_ref="read-only-question",
            scope_id=scope.id,
            session_id=source.id,
            user_id="alice",
            platform_user_id="qq-alice",
            source_turn_id=turn.id,
            status="open",
            text="Recorded question",
            created_at=AT,
            expires_at=AT - timedelta(seconds=1),
        )
        db.add(question)
        other = await _session(db, scope)
        foreign_scope = await _scope(db, account="foreign-bot")
        foreign = await _session(db, foreign_scope)
        await db.commit()

    engine = factory.kw["bind"]
    mutations = []

    def capture(_connection, _cursor, statement, _parameters, _context, _many):
        if statement.lstrip().upper().startswith(("INSERT", "UPDATE", "DELETE", "CREATE", "ALTER", "DROP")):
            mutations.append(statement)

    app = FastAPI()
    app.include_router(create_agent_sessions_router(service, asset_dir=Path("plugins/llm_chat/webui_sessions")))
    sqlalchemy_event.listen(engine.sync_engine, "before_cursor_execute", capture)
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            path = f"{PREFIX}/sessions/{source.session_ref}"
            first = await client.get(path + "/turns", params={"view": "activity", "limit": 1})
            assert first.status_code == 200
            page = first.json()
            assert page["next_cursor"]
            assert len(await _all(service, source, limit=1)) == 3
            detail = await client.get(path + f"/messages/{native.message_ref}")
            assert detail.status_code == 200
            message = detail.json()["item"]
            assert message["scope_ref"] == scope.scope_ref
            assert message["session_ref"] == source.session_ref
            assert message["message"]["source_revision"] == 1
            assert message["message"]["images"] == [{"index": 0, "loadable": True}]
            assert message["message"]["content"] == "owned body"
            recorded = await client.get(path + f"/questions/{question.question_ref}")
            assert recorded.status_code == 200
            assert recorded.json()["item"]["question"]["status"] == "open"
            assert recorded.headers["cache-control"] == "private, no-store"
            for unrelated in (other, foreign):
                owner = f"{PREFIX}/sessions/{unrelated.session_ref}"
                assert (await client.get(owner + f"/messages/{native.message_ref}")).status_code == 404
                assert (await client.get(owner + f"/questions/{question.question_ref}")).status_code == 404
                assert (await service.list_activity(unrelated.session_ref))["items"] == []
                for parameter, value in (("cursor", page["next_cursor"]), ("after", page["change_cursor"])):
                    rejected = await client.get(owner + "/turns", params={"view": "activity", parameter: value})
                    assert rejected.status_code == 400
                    assert rejected.json()["code"] == "invalid_cursor"
    finally:
        sqlalchemy_event.remove(engine.sync_engine, "before_cursor_execute", capture)
    assert mutations == []
    async with factory() as db:
        persisted = await db.get(PendingQuestion, question.id)
        assert persisted.status == "open"
        assert persisted.revision == question.revision


@pytest.mark.asyncio
async def test_session_activity_uses_receive_or_exact_link_membership_not_whole_scope(activity_db):
    factory, service = activity_db
    async with factory() as db:
        scope = await _scope(db)
        sessionless = await journal_store.observe_message(
            db,
            scope=scope,
            native_message_id="before-any-session",
            direction="incoming",
            speaker_id="alice",
            speaker_name="Alice",
            projection=MessageProjection("unassigned native message", 0, "", False, "unassigned"),
            observed_at=AT,
            created_at=AT,
        )
        original = await _session(db, scope)
        native = await journal_store.observe_message(
            db,
            scope=scope,
            native_message_id="earlier-native",
            direction="incoming",
            speaker_id="alice",
            speaker_name="Alice",
            projection=MessageProjection("reused native message", 0, "", False, "reused"),
            observed_at=AT,
            created_at=AT,
        )
        source = await _session(db, scope)
        turn = await _turn(db, source)
        version = await db.scalar(select(JournalMessageVersion).where(JournalMessageVersion.message_id == native.id))
        applied = await _event(
            db,
            turn,
            "user_input",
            {
                "content": "reused native message",
                "journal_source": {
                    "message_ref": native.message_ref,
                    "revision": version.version,
                    "native_message_id": native.native_message_id,
                },
            },
            visible=True,
        )
        db.add(
            JournalTurnSource(
                turn_id=turn.id, session_id=source.id, message_id=native.id, version_id=version.id, event_id=applied.id
            )
        )
        unrelated = await _session(db, scope)
        await db.commit()
    assert sessionless.receive_session_id is None
    assert native.receive_session_id == original.id
    assert {item["key"] for item in await _all(service, source, limit=1)} == {
        "turn:" + turn.turn_ref,
        "message:" + native.message_ref,
    }
    assert [item["key"] for item in await _all(service, original, limit=1)] == ["message:" + native.message_ref]
    assert await _all(service, unrelated, limit=1) == []
    detail = await service.message_detail(source.session_ref, native.message_ref)
    assert detail["session_ref"] == original.session_ref
    assert detail["message"]["content"] == "reused native message"
    for session, message in ((unrelated, native), (source, sessionless), (original, sessionless)):
        with pytest.raises(AgentAdminError) as denied:
            await service.message_detail(session.session_ref, message.message_ref)
        assert denied.value.status == 404
