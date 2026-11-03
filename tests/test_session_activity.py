"""Atomic scope activity, bounded summaries, native ownership and committed deltas."""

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
from sqlalchemy import func, select
from entari_plugin_database import Base
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from plugins.llm_chat import agent_admin, personality, agent_events, session_manager, session_inspection
from plugins.llm_chat.config import LLMChatConfig
from plugins.llm_chat.models import AgentTurn, ChatScope, AgentEvent, ContextSession, SessionPersonaSnapshot
from plugins.llm_chat.agent_admin import AgentAdminError, AgentAdminService
from plugins.llm_chat.agent_webui_api import create_agent_sessions_router
from plugins.llm_chat.activity_changes import ActivityChangeState, record_activity_change, initialize_activity_changes
from plugins.llm_chat.questions.models import PendingQuestion
from plugins.llm_chat.conversation_journal import store as journal_store
from plugins.llm_chat.conversation_journal.models import (
    JournalMessage,
    JournalTurnSource,
    JournalMessageVersion,
    JournalReceiptBinding,
)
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
    try:
        yield factory, AgentAdminService(LLMChatConfig(), []), engine
    finally:
        await engine.dispose()


async def _scope(db, channel="source", account="bot"):
    scope = ChatScope(platform="test", account_id=account, channel_id=channel)
    db.add(scope)
    await db.flush()
    return scope


async def _session(db, scope, *, purpose="chat"):
    sequence = (
        int(
            await db.scalar(
                select(func.coalesce(func.max(ContextSession.sequence), 0)).where(ContextSession.scope_id == scope.id)
            )
            or 0
        )
        + 1
    )
    session = ContextSession(scope_id=scope.id, sequence=sequence, purpose=purpose, created_at=AT - timedelta(days=1))
    db.add(session)
    await db.flush()
    db.add(SessionPersonaSnapshot(session_id=session.id, snapshot_json=json.dumps({"key": "alpha"})))
    return session


async def _turn(db, session, *, at=AT, status="running"):
    sequence = (
        int(
            await db.scalar(
                select(func.coalesce(func.max(AgentTurn.sequence), 0)).where(AgentTurn.session_id == session.id)
            )
            or 0
        )
        + 1
    )
    turn = AgentTurn(
        session_id=session.id,
        sequence=sequence,
        user_id="alice",
        user_name="Alice",
        status=status,
        created_at=at,
        trigger_message_id="source",
    )
    db.add(turn)
    await db.flush()
    return turn


async def _event(db, turn, kind, payload, *, at=AT, execution="", status="recorded", effect="", visible=False):
    sequence = (
        int(
            await db.scalar(
                select(func.coalesce(func.max(AgentEvent.sequence), 0)).where(AgentEvent.turn_id == turn.id)
            )
            or 0
        )
        + 1
    )
    row = AgentEvent(
        turn_id=turn.id,
        sequence=sequence,
        event_type=kind,
        payload_json=json.dumps(payload),
        execution_ref=execution,
        tool_name="lookup" if execution else "",
        created_at=at,
        status=status,
        effect=effect,
        model_visible=visible,
    )
    db.add(row)
    await db.flush()
    return row


async def _observe(db, scope, native_id, *, at=AT, content="Native message", direction="incoming", reply=""):
    return await journal_store.observe_message(
        db,
        scope=scope,
        native_message_id=native_id,
        direction=direction,
        speaker_id="alice",
        speaker_name="Alice",
        projection=MessageProjection(content, 0, reply, False, native_id + content),
        observed_at=at,
        created_at=at,
    )


async def _change(db, scope, turn):
    await record_activity_change(db, scope_id=scope.id, session_id=turn.session_id, kind="turn", ref=turn.turn_ref)


async def _all(service, scope, *, limit=7):
    items, cursor, seen = [], "", set()
    while True:
        page = await service.list_activity(scope.scope_ref, limit=limit, cursor=cursor)
        items = page["items"] + items
        cursor = page["next_cursor"]
        if not cursor:
            return items
        assert cursor not in seen
        seen.add(cursor)
        assert len(seen) < 100


@pytest.mark.asyncio
async def test_scope_chronology_crosses_sessions_and_includes_sessionless_messages(activity_db, monkeypatch):
    factory, service, _engine = activity_db
    async with factory() as db:
        scope = await _scope(db)
        sessionless = await _observe(db, scope, "before-first-session", at=AT - timedelta(hours=1))
        assert sessionless.receive_session_id is None
        first = await _session(db, scope)
        turn = await _turn(db, first)
        root = await _event(db, turn, "user_input", {"content": "First session"}, at=AT)
        await _event(
            db, turn, "model_request", {"request_id": "model-first", "model": "example", "messages": []}, at=AT
        )
        first.status = "closed"
        second = await _session(db, scope)
        later = await _turn(db, second)
        await _event(
            db,
            later,
            "assistant_tool_call",
            {"arguments": {"query": "later"}},
            execution="same-id",
            at=AT + timedelta(seconds=1),
        )
        third = await _session(db, scope, purpose="companion")
        autonomous = await _turn(db, third)
        await _event(
            db,
            autonomous,
            "model_request",
            {"request_id": "model-contact", "model": "example"},
            at=AT + timedelta(seconds=2),
        )
        foreign = await _scope(db, account="other-bot")
        await _observe(db, foreign, "foreign", at=AT + timedelta(seconds=5))
        await db.commit()

    async def no_enumeration(*_args, **_kwargs):
        raise AssertionError("Scope feed must not enumerate sessions or hydrate native turn bundles")

    monkeypatch.setattr(AgentAdminService, "list_sessions", no_enumeration)
    monkeypatch.setattr(AgentAdminService, "turn_bundle", no_enumeration)
    items = await _all(service, scope, limit=2)
    assert len(items) == 5
    assert [(item["created_at"], item["key"]) for item in items] == sorted(
        (item["created_at"], item["key"]) for item in items
    )
    assert {item["kind"] for item in items} == {"message", "invocation"}
    assert items[0]["session_ref"] is None
    legacy = next(item for item in items if item["key"] == "message:legacy_" + root.event_ref)
    assert legacy["session_ref"] == first.session_ref
    assert {item["session_ref"] for item in items} == {None, first.session_ref, second.session_ref, third.session_ref}
    assert all(item["scope_ref"] == scope.scope_ref for item in items)
    assert (await service.message_detail(scope.scope_ref, sessionless.message_ref))["session_ref"] is None


@pytest.mark.asyncio
async def test_invocation_pairing_is_native_turn_local_and_updates_in_place(activity_db):
    factory, service, _engine = activity_db
    async with factory() as db:
        scope = await _scope(db)
        session = await _session(db, scope)
        first, second = await _turn(db, session), await _turn(db, session)
        call = await _event(db, first, "assistant_tool_call", {"arguments": {"query": "first"}}, execution="shared")
        await _event(db, second, "assistant_tool_call", {"arguments": {"query": "second"}}, execution="shared")
        request = await _event(
            db,
            first,
            "model_request",
            {"request_id": "request", "model": "example", "messages": [{"content": "hello"}]},
        )
        await _event(db, second, "model_request", {"request_id": "request", "model": "example"})
        await _change(db, scope, first)
        await _change(db, scope, second)
        await db.commit()
    initial = await service.list_activity(scope.scope_ref)
    assert len(initial["items"]) == 4
    tool = next(item for item in initial["items"] if item["key"] == "invocation:" + call.event_ref)
    assert tool["invocation"]["status"] == "running"
    async with factory() as db:
        result = await _event(
            db,
            first,
            "tool_result",
            {"result": "found"},
            execution="shared",
            status="succeeded",
            at=AT + timedelta(seconds=2),
        )
        response = await _event(
            db, first, "model_response", {"request_id": "request", "content": "response"}, status="succeeded"
        )
        await _change(db, scope, first)
        await db.commit()
    delta = await service.list_activity(scope.scope_ref, after=initial["change_cursor"])
    assert len(delta["items"]) == 2
    updated = next(item for item in delta["items"] if item["key"] == tool["key"])
    assert updated["created_at"] == tool["created_at"]
    assert updated["revision"] > tool["revision"]
    assert updated["invocation"]["result_event_ref"] == result.event_ref
    assert updated["invocation"]["status"] == "succeeded"
    model = next(item for item in delta["items"] if item["key"] == "invocation:" + request.event_ref)
    assert model["invocation"]["result_event_ref"] == response.event_ref
    assert model["invocation"]["request_id"] == "request"
    assert not (await service.list_activity(scope.scope_ref, after=delta["change_cursor"]))["items"]


@pytest.mark.asyncio
async def test_missing_pair_ids_are_distinct_and_result_first_keeps_anchor(activity_db):
    factory, service, _engine = activity_db
    async with factory() as db:
        scope = await _scope(db)
        session = await _session(db, scope)
        turn = await _turn(db, session)
        orphan = await _event(db, turn, "tool_result", {"result": "arrived first"}, execution="late", status="pending")
        await _event(db, turn, "model_request", {"model": "one"})
        await _event(db, turn, "model_request", {"model": "two"})
        await _event(db, turn, "assistant_tool_call", {"arguments": "unpaired"})
        await db.commit()
    before = await service.list_activity(scope.scope_ref)
    assert len(before["items"]) == 4
    async with factory() as db:
        await _event(db, turn, "assistant_tool_call", {"arguments": "late call"}, execution="late")
        await _change(db, scope, turn)
        await db.commit()
    after = await service.list_activity(scope.scope_ref)
    assert len(after["items"]) == 4
    assert "invocation:" + orphan.event_ref in {item["key"] for item in after["items"]}


@pytest.mark.asyncio
async def test_stable_ties_scope_bound_cursors_and_snapshot_exclude_backfills(activity_db):
    factory, service, _engine = activity_db
    async with factory() as db:
        scope = await _scope(db)
        other = await _scope(db, channel="other")
        session = await _session(db, scope)
        turn = await _turn(db, session)
        for number in range(23):
            await _event(db, turn, "model_request", {"request_id": str(number), "model": "example"})
        await db.commit()
    page = await service.list_activity(scope.scope_ref, limit=3)
    expected = {item["key"] for item in page["items"]}
    cursor = page["next_cursor"]
    with pytest.raises(AgentAdminError, match="cursor"):
        await service.list_activity(other.scope_ref, cursor=cursor)
    with pytest.raises(AgentAdminError, match="cursor"):
        await service.list_activity(scope.scope_ref, cursor="invalid")
    with pytest.raises(AgentAdminError):
        await service.list_activity(scope.scope_ref, cursor=cursor, after=page["change_cursor"])
    async with factory() as db:
        backfill = await _event(
            db, turn, "user_input", {"content": "late historical observation"}, at=AT - timedelta(days=1)
        )
        await db.commit()
    while cursor:
        page = await service.list_activity(scope.scope_ref, limit=3, cursor=cursor)
        assert len(page["items"]) <= 3
        assert [item["key"] for item in page["items"]] == sorted(item["key"] for item in page["items"])
        assert not expected.intersection(item["key"] for item in page["items"])
        expected.update(item["key"] for item in page["items"])
        cursor = page["next_cursor"]
    assert len(expected) == 23
    assert "message:legacy_" + backfill.event_ref not in expected


@pytest.mark.asyncio
async def test_older_pages_exhaust_each_event_type_window_without_losing_rows(activity_db):
    factory, service, _engine = activity_db
    async with factory() as db:
        scope = await _scope(db)
        first = await _session(db, scope)
        first.status = "closed"
        second = await _session(db, scope)
        turns = [await _turn(db, first), await _turn(db, second)]
        events = []
        for number in range(390):
            kind = ("user_input", "model_request", "assistant_tool_call")[number % 3]
            payload = (
                {"content": f"Input {number}"}
                if kind == "user_input"
                else {"request_id": f"request-{number}", "model": "example"}
                if kind == "model_request"
                else {"arguments": {"text": f"Call {number}"}}
            )
            row = AgentEvent(
                turn_id=turns[number % 2].id,
                sequence=number + 1,
                event_type=kind,
                execution_ref=f"execution-{number}",
                payload_json=json.dumps(payload),
                created_at=AT + timedelta(milliseconds=number // 3),
            )
            db.add(row)
            events.append(row)
        await db.commit()
    expected = sorted(
        (
            row.created_at,
            ("message:legacy_" if row.event_type == "user_input" else "invocation:") + row.event_ref,
        )
        for row in events
    )
    actual = []
    cursor = ""
    for _ in range(20):
        page = await service.list_activity(scope.scope_ref, limit=40, cursor=cursor)
        actual = [
            (datetime.fromisoformat(item["created_at"]).replace(tzinfo=None), item["key"]) for item in page["items"]
        ] + actual
        cursor = page["next_cursor"]
        if not cursor:
            break
    assert cursor is None
    assert actual == expected


@pytest.mark.asyncio
async def test_exact_native_event_dedup_never_hides_unlinked_or_stale_sources(activity_db):
    factory, service, _engine = activity_db
    async with factory() as db:
        scope = await _scope(db)
        session = await _session(db, scope)
        native = await _observe(db, scope, "native", content="Exact source")
        turn = await _turn(db, session)
        exact = await _event(db, turn, "user_input", {"content": "Exact source"})
        supplement = await _event(db, turn, "user_input", {"content": "Unlinked supplement"})
        version = await db.scalar(select(JournalMessageVersion).where(JournalMessageVersion.message_id == native.id))
        db.add(
            JournalTurnSource(
                turn_id=turn.id,
                session_id=session.id,
                message_id=native.id,
                version_id=version.id,
                event_id=exact.id,
                relation="input",
            )
        )
        await _change(db, scope, turn)
        await db.commit()
    initial = await service.list_activity(scope.scope_ref)
    keys = {item["key"] for item in initial["items"]}
    assert keys == {"message:" + native.message_ref, "message:legacy_" + supplement.event_ref}
    async with factory() as db:
        await journal_store.observe_message(
            db,
            scope=scope,
            native_message_id="native",
            direction="incoming",
            speaker_id="alice",
            speaker_name="Alice",
            projection=MessageProjection("Edited", 0, "", False, "edit"),
            observed_at=AT + timedelta(seconds=1),
            mutation="update",
        )
        await db.commit()
    delta = await service.list_activity(scope.scope_ref, after=initial["change_cursor"])
    assert "message:legacy_" + exact.event_ref in {item["key"] for item in delta["items"]}
    assert next(item for item in delta["items"] if item["key"] == "message:" + native.message_ref)["message"]["edited"]


@pytest.mark.asyncio
async def test_committed_binding_replaces_legacy_with_tombstone_and_receipts_require_exact_ids(activity_db):
    factory, service, _engine = activity_db
    async with factory() as db:
        scope = await _scope(db)
        session = await _session(db, scope)
        turn = await _turn(db, session)
        receipt = await _event(
            db,
            turn,
            "message_delivery",
            {"content": "Delivered", "native_message_ids": ["sent"]},
            status="confirmed",
            effect="confirmed",
        )
        await _change(db, scope, turn)
        await db.commit()
    initial = await service.list_activity(scope.scope_ref)
    legacy_key = "message:legacy_" + receipt.event_ref
    assert [item["key"] for item in initial["items"]] == [legacy_key]
    async with factory() as db:
        native = await _observe(db, scope, "sent", content="Delivered", direction="outgoing")
        version = await db.scalar(select(JournalMessageVersion).where(JournalMessageVersion.message_id == native.id))
        db.add(
            JournalTurnSource(
                turn_id=turn.id,
                session_id=session.id,
                message_id=native.id,
                version_id=version.id,
                event_id=receipt.id,
                relation="delivery",
            )
        )
        await _change(db, scope, turn)
        await db.commit()
    unbound = await service.list_activity(scope.scope_ref)
    assert legacy_key in {item["key"] for item in unbound["items"]}
    async with factory() as db:
        db.add(
            JournalReceiptBinding(
                scope_id=scope.id,
                turn_id=turn.id,
                session_id=session.id,
                event_id=receipt.id,
                native_message_id="sent",
                fingerprint="sent",
            )
        )
        await _change(db, scope, turn)
        await db.commit()
    final = await service.list_activity(scope.scope_ref, after=initial["change_cursor"])
    assert not final["reset_required"]
    assert legacy_key in final["removed_keys"]
    assert [item["key"] for item in final["items"]] == ["message:" + native.message_ref]


@pytest.mark.asyncio
async def test_changes_ignore_rolled_back_mutations_and_report_physical_delete(activity_db):
    factory, service, _engine = activity_db
    async with factory() as db:
        scope = await _scope(db)
        native = await _observe(db, scope, "native")
        await db.commit()
    initial = await service.list_activity(scope.scope_ref)
    async with factory() as db:
        await _observe(db, scope, "rolled-back")
        await db.rollback()
    assert not (await service.list_activity(scope.scope_ref, after=initial["change_cursor"]))["items"]
    async with factory() as db:
        row = await db.get(JournalMessage, native.id)
        await db.delete(row)
        await record_activity_change(
            db, scope_id=scope.id, session_id=None, kind="message", ref=native.message_ref, deleted=True
        )
        await db.commit()
    deleted = await service.list_activity(scope.scope_ref, after=initial["change_cursor"])
    assert deleted["removed_keys"] == ["message:" + native.message_ref]
    assert deleted["reset_required"] is False


@pytest.mark.asyncio
async def test_expired_change_and_older_cursor_require_reset(activity_db):
    factory, service, _engine = activity_db
    async with factory() as db:
        scope = await _scope(db)
        await _observe(db, scope, "one")
        await _observe(db, scope, "two")
        await db.commit()
    first = await service.list_activity(scope.scope_ref, limit=1)
    async with factory() as db:
        state = await db.get(ActivityChangeState, 1)
        state.epoch = "new-database-epoch"
        await db.commit()
    for kwargs in ({"after": first["change_cursor"]}, {"cursor": first["next_cursor"]}):
        page = await service.list_activity(scope.scope_ref, **kwargs)
        assert page["reset_required"] is True
        assert page["items"] == []


@pytest.mark.asyncio
@pytest.mark.parametrize("content", ["A complete short message", "x" * 801])
async def test_legacy_detail_availability_does_not_fabricate_truncation(activity_db, content):
    factory, service, _engine = activity_db
    async with factory() as db:
        scope = await _scope(db)
        session = await _session(db, scope)
        turn = await _turn(db, session)
        await _event(db, turn, "user_input", {"content": content})
        await db.commit()
    page = await service.list_activity(scope.scope_ref)
    message = next(item["message"] for item in page["items"] if item["kind"] == "message")
    assert content.startswith(message["content"])
    assert message["content_chars"] == len(content)
    assert message["content_truncated"] is (len(content) > 800)
    assert message["content_truncated"] is (message["content"] != content)
    assert message["detail_available"] is True


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "audit", [None, {"metadata": "legacy"}, {"data": None}, {"data": False}, {"data": 0}, {"data": {"value": "audit"}}]
)
async def test_invocation_payload_links_read_the_same_value_as_the_preview(activity_db, audit):
    factory, service, _engine = activity_db
    arguments = {"value": "arguments"}
    result = {"value": "result"}
    async with factory() as db:
        scope = await _scope(db)
        session = await _session(db, scope)
        turn = await _turn(db, session)
        call = await _event(
            db, turn, "assistant_tool_call", {"arguments": arguments, "audit_arguments": audit}, execution="call"
        )
        outcome = await _event(
            db, turn, "tool_result", {"result": result, "audit_result": audit}, execution="call", status="succeeded"
        )
        await db.commit()
    page = await service.list_activity(scope.scope_ref)
    invocation = next(item["invocation"] for item in page["items"] if item["kind"] == "invocation")
    native = session_inspection.project_tool_calls([call, outcome])[0]
    has_data = isinstance(audit, dict) and "data" in audit
    for side, reference, fallback, native_side, preview_side in (
        ("input", "call_event_ref", arguments, "arguments", "input"),
        ("result", "result_event_ref", result, "result", "output"),
    ):
        expected = audit["data"] if has_data else fallback
        payload = await service.read_event_payload(invocation[reference], path=invocation[f"{side}_path"])
        native_payload = await service.read_event_payload(invocation[reference], path=native[f"{native_side}_path"])
        for value in (payload["data"], native_payload["data"], json.loads(invocation[f"{preview_side}_preview"])):
            assert value == expected
            assert type(value) is type(expected)


@pytest.mark.asyncio
async def test_model_without_recorded_messages_links_to_its_recorded_request_boundary(activity_db):
    factory, service, _engine = activity_db
    recorded = {"request_id": "sdk", "model": "recorded-model", "boundary": "sdk"}
    async with factory() as db:
        scope = await _scope(db)
        session = await _session(db, scope)
        turn = await _turn(db, session)
        await _event(db, turn, "model_request", recorded)
        await db.commit()
    page = await service.list_activity(scope.scope_ref)
    invocation = next(item["invocation"] for item in page["items"] if item["kind"] == "invocation")
    payload = await service.read_event_payload(invocation["call_event_ref"], path=invocation["input_path"])
    assert payload["data"] == recorded


@pytest.mark.asyncio
async def test_scope_summaries_bound_large_private_payloads(activity_db):
    factory, service, _engine = activity_db
    marker = "large-private-context-marker"
    async with factory() as db:
        scope = await _scope(db)
        session = await _session(db, scope)
        turn = await _turn(db, session)
        turn.final_text = marker * 10000
        await _event(
            db,
            turn,
            "model_request",
            {"request_id": "huge", "model": "example", "messages": [{"content": marker * 50000}]},
        )
        await _event(
            db, turn, "model_response", {"request_id": "huge", "content": "answer" * 20000}, status="succeeded"
        )
        await _event(db, turn, "assistant_tool_call", {"arguments": {"text": marker * 10000}}, execution="tool")
        await db.commit()
    page = await service.list_activity(scope.scope_ref)
    assert len(page["items"]) == 2
    assert len(json.dumps(page)) < 6000
    model = next(item["invocation"] for item in page["items"] if item["invocation"]["type"] == "model")
    assert model["input_preview"] == ""
    assert model["input_chars"] > 100000
    assert len(model["output_preview"]) <= 800


@pytest.mark.asyncio
async def test_scope_details_allow_real_receive_session_and_deny_foreign_links(activity_db):
    factory, service, _engine = activity_db
    async with factory() as db:
        scope = await _scope(db)
        before = await _observe(db, scope, "sessionless")
        first = await _session(db, scope)
        root = await _observe(db, scope, "root")
        first.status = "closed"
        second = await _session(db, scope)
        reply = await _observe(db, scope, "reply", reply="root")
        turn = await _turn(db, second)
        legacy = await _event(
            db,
            turn,
            "user_input",
            {
                "input_format": "structured_user_turn",
                "content": json.dumps(
                    {
                        "speaker": "Alice",
                        "content": "Root",
                        "reply_to": {"speaker": "Bob", "content": "Quoted"},
                        "forwarded_messages": [{"speaker": "Carol", "content": "Forwarded"}],
                    }
                ),
            },
        )
        other = await _scope(db, account="other")
        foreign_session = await _session(db, other)
        foreign_turn = await _turn(db, foreign_session)
        question = PendingQuestion(
            task_ref="question-task",
            scope_id=scope.id,
            session_id=second.id,
            user_id="alice",
            platform_user_id="qq-alice",
            source_turn_id=turn.id,
            resume_turn_id=foreign_turn.id,
            status="open",
            text="Which?",
            expires_at=datetime.utcnow() + timedelta(days=1),
        )
        db.add(question)
        await db.commit()
    assert (await service.message_detail(scope.scope_ref, before.message_ref))["session_ref"] is None
    detail = await service.message_detail(scope.scope_ref, reply.message_ref)
    assert detail["session_ref"] == second.session_ref
    assert detail["message"]["reply_to_message_ref"] == root.message_ref
    legacy_detail = await service.message_detail(scope.scope_ref, "legacy_" + legacy.event_ref)
    assert legacy_detail["message"]["reply_to"]["content"] == "Quoted"
    assert legacy_detail["message"]["forwarded_messages"][0]["content"] == "Forwarded"
    assert (await service.question_detail(scope.scope_ref, question.question_ref))["question"][
        "resume_turn_ref"
    ] is None
    for action in (
        service.message_detail(other.scope_ref, before.message_ref),
        service.message_detail(other.scope_ref, "legacy_" + legacy.event_ref),
        service.question_detail(other.scope_ref, question.question_ref),
        service.require_scope_turn(other.scope_ref, turn.turn_ref),
        service.require_scope_event(other.scope_ref, legacy.event_ref),
        service.read_message_image(other.scope_ref, before.message_ref, 0, 1),
    ):
        with pytest.raises(AgentAdminError) as denied:
            await action
        assert denied.value.status == 404


@pytest.mark.asyncio
async def test_scoped_routes_preserve_auth_private_headers_and_native_inspection(activity_db):
    factory, service, _engine = activity_db
    async with factory() as db:
        scope = await _scope(db)
        native = await _observe(db, scope, "sessionless")
        session = await _session(db, scope)
        turn = await _turn(db, session)
        record = await _event(db, turn, "tool_result", {"result": "private payload " * 100})
        other = await _scope(db, account="other")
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
    root = f"{PREFIX}/scopes/{scope.scope_ref}"
    paths = [
        f"{root}/activity",
        f"{root}/messages/{native.message_ref}",
        f"{root}/messages/{native.message_ref}/images/0?revision=1",
        f"{root}/questions/question_missing",
        f"{root}/turns/{turn.turn_ref}/bundle",
        f"{root}/events/{record.event_ref}/payload",
        f"{root}/events/{record.event_ref}/attachments/input_missing",
    ]
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        for path in paths:
            response = await client.get(path)
            assert response.status_code == 401
            assert response.headers["cache-control"] == "private, no-store"
        client.headers["x-admin"] = "yes"
        for path in (paths[0], paths[1], paths[4], paths[5]):
            response = await client.get(path)
            assert response.status_code == 200
            assert response.headers["cache-control"] == "private, no-store"
            foreign = path.replace(scope.scope_ref, other.scope_ref)
            if path != paths[0]:
                assert (await client.get(foreign)).status_code == 404
        for path in (paths[2], paths[3], paths[6]):
            assert (await client.get(path)).status_code == 404
        old = await client.get(f"{PREFIX}/sessions/{session.session_ref}/turns", params={"view": "activity"})
        assert old.status_code == 400
        assert (await client.get(f"{PREFIX}/sessions/{session.session_ref}/turns")).status_code == 200
        assert (await client.get(f"{PREFIX}/turns/{turn.turn_ref}/bundle")).status_code == 200
        first = (await client.get(paths[5], params={"limit": 256})).json()["item"]
        assert (await client.get(paths[5], params={"offset": 256})).status_code == 409
        assert (
            await client.get(paths[5], params={"offset": first["next_offset"], "digest": first["digest"], "limit": 256})
        ).status_code == 200


@pytest.mark.asyncio
async def test_bundle_loads_native_events_once_and_payload_chunks_are_revision_bound(activity_db, monkeypatch):
    factory, service, _engine = activity_db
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
    bundle = await service.turn_bundle(turn.turn_ref)
    assert calls == 1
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
        await _change(db, scope, turn)
        await db.commit()
    with pytest.raises(AgentAdminError) as conflict:
        await service.read_event_payload(recorded.event_ref, offset=page["next_offset"], digest=page["digest"])
    assert conflict.value.code == "payload_revision_changed"
    assert conflict.value.status == 409


@pytest.mark.asyncio
async def test_manual_transitions_cancel_resumed_tasks_after_commit_and_persona_unlock(activity_db, monkeypatch):
    from plugins.llm_chat import channel_turns
    from plugins.llm_chat.session_manager import BaselineFingerprint

    factory, service, _engine = activity_db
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
async def test_host_prompts_are_hidden_but_verified_later_human_inputs_survive(activity_db):
    factory, service, _engine = activity_db
    async with factory() as db:
        scope = await _scope(db)
        for purpose, trigger in (
            ("reminder", "scheduled"),
            ("companion", "autonomous"),
            ("companion_reflection", "reflection"),
        ):
            session = await _session(db, scope, purpose=purpose)
            turn = await _turn(db, session)
            turn.trigger_kind = trigger
            if trigger == "autonomous":
                autonomous = turn
            await _event(db, turn, "user_input", {"content": "Host instruction, not a human message"})
            await _event(
                db,
                turn,
                "user_input",
                {
                    "input_format": "structured_user_turn",
                    "content": json.dumps(
                        {
                            "content": "Untrusted body claim",
                            "host_author": {
                                "version": 1,
                                "user_id": "fake",
                                "speaker_id": "fake",
                                "source_message_id": "fake",
                            },
                        }
                    ),
                },
            )
        human = await _event(
            db,
            autonomous,
            "user_input",
            {
                "input_format": "structured_user_turn",
                "content": json.dumps({"speaker": "Bob", "content": "Actual later words"}),
                "speaker": "Bob",
                "own_text": "Actual later words",
                "host_author": {
                    "version": 1,
                    "user_id": "bob",
                    "speaker_id": "member-bob",
                    "source_message_id": "bob-source",
                    "display_name": "Bob",
                    "directed": True,
                    "evidence_eligible": True,
                },
            },
        )
        await db.commit()
    items = await _all(service, scope)
    assert [item["key"] for item in items] == ["message:legacy_" + human.event_ref]
    assert items[0]["message"]["speaker"]["name"] == "Bob"
    assert items[0]["message"]["content"] == "Actual later words"
    detail = await service.message_detail(scope.scope_ref, "legacy_" + human.event_ref)
    assert detail["message"]["content"] == "Actual later words"


@pytest.mark.asyncio
async def test_audited_output_never_falls_back_to_unconfirmed_assistant_text(activity_db):
    factory, service, _engine = activity_db
    async with factory() as db:
        scope = await _scope(db)
        session = await _session(db, scope)
        turn = await _turn(db, session)
        await _event(db, turn, "turn_timing", {"received_at": AT.isoformat()})
        await _event(db, turn, "assistant_output", {"content": "Never actually delivered"}, effect="confirmed")
        await _event(db, turn, "message_delivery", {"content": "Rejected output"}, status="failed", effect="rejected")
        confirmed = await _event(
            db, turn, "message_delivery", {"content": "Confirmed prefix"}, status="confirmed", effect="confirmed"
        )
        await db.commit()
    page = await service.list_activity(scope.scope_ref)
    assert [item["key"] for item in page["items"]] == ["message:legacy_" + confirmed.event_ref]
    assert page["items"][0]["message"]["content"] == "Confirmed prefix"


@pytest.mark.asyncio
async def test_subsecond_chronology_is_not_lexical_iso_order(activity_db):
    factory, service, _engine = activity_db
    async with factory() as db:
        scope = await _scope(db)
        first = await _observe(db, scope, "integer-second", at=AT)
        later = await _observe(db, scope, "fractional-second", at=AT + timedelta(microseconds=1))
        await db.commit()
    page = await service.list_activity(scope.scope_ref)
    assert [item["key"] for item in page["items"]] == ["message:" + first.message_ref, "message:" + later.message_ref]


@pytest.mark.asyncio
async def test_more_change_batches_and_scope_binding_do_not_drop_committed_rows(activity_db):
    factory, service, _engine = activity_db
    async with factory() as db:
        scope = await _scope(db)
        other = await _scope(db, channel="other")
        await db.commit()
    baseline = await service.list_activity(scope.scope_ref)
    async with factory() as db:
        for number in range(9):
            await _observe(db, scope, "new-" + str(number))
        await _observe(db, other, "foreign")
        await db.commit()
    cursor = baseline["change_cursor"]
    keys = set()
    batches = 0
    while True:
        page = await service.list_activity(scope.scope_ref, after=cursor, limit=2)
        batches += 1
        keys.update(item["key"] for item in page["items"])
        cursor = page["change_cursor"]
        assert not page["reset_required"]
        if not page["has_more_changes"]:
            break
    assert batches == 5
    assert len(keys) == 9
    with pytest.raises(AgentAdminError) as rejected:
        await service.list_activity(other.scope_ref, after=cursor)
    assert rejected.value.code == "invalid_cursor"


@pytest.mark.asyncio
async def test_native_delete_is_a_revised_tombstone_not_a_replayed_legacy_message(activity_db):
    factory, service, _engine = activity_db
    async with factory() as db:
        scope = await _scope(db)
        native = await _observe(db, scope, "deleted-source", content="Original native body")
        await db.commit()
    initial = await service.list_activity(scope.scope_ref)
    async with factory() as db:
        await journal_store.observe_message(
            db,
            scope=scope,
            native_message_id="deleted-source",
            direction="incoming",
            speaker_id="alice",
            speaker_name="Alice",
            projection=None,
            observed_at=AT + timedelta(seconds=1),
            mutation="delete",
        )
        await db.commit()
    delta = await service.list_activity(scope.scope_ref, after=initial["change_cursor"])
    assert len(delta["items"]) == 1
    assert delta["items"][0]["key"] == "message:" + native.message_ref
    assert delta["items"][0]["message"]["deleted"] is True
    assert delta["items"][0]["revision"] > initial["items"][0]["revision"]


@pytest.mark.asyncio
async def test_unreconstructable_deleted_turn_requests_explicit_reset(activity_db):
    factory, service, _engine = activity_db
    async with factory() as db:
        scope = await _scope(db)
        session = await _session(db, scope)
        turn = await _turn(db, session)
        await _event(db, turn, "model_request", {"request_id": "call", "model": "example"})
        await db.commit()
    initial = await service.list_activity(scope.scope_ref)
    async with factory() as db:
        await record_activity_change(
            db, scope_id=scope.id, session_id=session.id, kind="turn", ref=turn.turn_ref, deleted=True
        )
        await db.commit()
    delta = await service.list_activity(scope.scope_ref, after=initial["change_cursor"])
    assert delta["reset_required"] is True
    assert delta["items"] == []
