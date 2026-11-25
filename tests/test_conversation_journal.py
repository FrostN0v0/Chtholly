"""Real ORM/native-session archive isolation, version and admission regressions."""

from __future__ import annotations

import json
from types import SimpleNamespace
import asyncio
from datetime import datetime, timedelta

import pytest
from satori import Event, EventType, ChannelType, MessageObject
from arclet.entari import Session, MessageChain
import pytest_asyncio
from satori.element import Text, Image
from arclet.letoderea import Contexts, es
from companion_helpers import NOW, Clock, scope, config, native_rows, set_policy
from arclet.entari.event.api import SendResponse
from arclet.entari.event.base import MessageUpdatedEvent

from plugins.llm_chat import agent_events, session_handoff, session_manager
from plugins.llm_chat.models import AgentTurn, ChatScope, AgentEvent, Conversation, ContextSession
from utils.companion_core.speech import SpeechScore, SpeechGateResult
from plugins.llm_chat.context_reads import payload_digest, public_payload_path, model_readable_payload
from plugins.llm_chat.delivery_audit import delivery_audit_scope
from plugins.llm_chat.core.user_turns import companion_history_payload
from plugins.llm_chat.activity_changes import ActivityChange
from plugins.llm_chat.core.agent_trace import AgentTurnRecorder
from plugins.llm_chat.conversation_journal import store, runtime
from plugins.llm_chat.companion.dialogue_manager import DialogueInput, DialogueManager
from plugins.llm_chat.companion_admin_projection import CompanionAdminError
from plugins.llm_chat.conversation_journal.models import (
    JournalMessage,
    JournalAdmission,
    JournalTurnSource,
    JournalMessageVersion,
    JournalReceiptBinding,
    JournalAdmissionSource,
    JournalCollectionState,
)
from plugins.llm_chat.conversation_journal.projection import project

pytest_plugins = ["companion_helpers"]
AT = NOW.replace(tzinfo=None)


@pytest_asyncio.fixture
async def journal_db(companion_db):
    await store.initialize_journal_store(session_factory=companion_db.factory, now=NOW)
    return companion_db


async def chat_session(database, native_scope, *, sequence=1, status="active"):
    async with database.factory() as db, db.begin():
        row = ContextSession(
            scope_id=native_scope.id,
            sequence=sequence,
            status=status,
            purpose="chat",
            created_at=AT - timedelta(days=1),
        )
        db.add(row)
        await db.flush()
        return row


async def observed(database, native_scope, native_id, text, *, at=AT, mutation="create"):
    async with database.factory() as db, db.begin():
        return await store.observe_message(
            db,
            scope=native_scope,
            native_message_id=native_id,
            direction="incoming",
            speaker_id="platform-alice",
            speaker_name="Alice",
            projection=project([Text(text)]),
            observed_at=at,
            mutation=mutation,
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("private", [False, True])
async def test_unaddressed_archive_is_not_model_history_or_a_phantom_turn(journal_db, native_transport, private):
    channel = "private:platform-alice" if private else "companion-group"
    native_scope = await scope(journal_db, channel=channel)
    source = await chat_session(journal_db, native_scope)
    incoming = native_transport.session(
        channel=channel,
        message="unaddressed",
        content="Humans talking quietly",
        channel_type=ChannelType.DIRECT if private else ChannelType.TEXT,
    )
    await runtime.observe_native_event(incoming.event, session_factory=journal_db.factory)
    page = await store.message_page(source, session_factory=journal_db.factory)
    assert [item["message"]["content"] for item in page["items"]] == ["Humans talking quietly"]
    assert page["items"][0]["message"]["turn_refs"] == []
    assert page["items"][0]["message"]["decisions"] == []
    assert await native_rows(journal_db, AgentTurn) == []
    assert await native_rows(journal_db, Conversation) == []
    assert len(await native_rows(journal_db, ChatScope)) == 1
    assert len(await native_rows(journal_db, ContextSession)) == 1
    assert page["coverage"]["legacy_complete"] is False
    assert page["coverage"]["legacy_scores_available"] is False


@pytest.mark.asyncio
async def test_unknown_scope_and_bot_echo_cannot_create_archive_scope(journal_db, native_transport):
    unknown = native_transport.session(channel="not-a-chat-scope", message="unknown")
    assert await runtime.observe_native_event(unknown.event, session_factory=journal_db.factory) is None
    native_scope = await scope(journal_db)
    await chat_session(journal_db, native_scope)
    echo = native_transport.session(user=native_transport.account.self_id, message="bot-echo", content="unconfirmed")
    assert await runtime.observe_native_event(echo.event, session_factory=journal_db.factory) is None
    assert await native_rows(journal_db, JournalMessage) == []
    assert len(await native_rows(journal_db, ChatScope)) == 1


@pytest.mark.asyncio
async def test_receipts_archive_individual_confirmed_bodies_only(journal_db, native_transport):
    native_scope = await scope(journal_db)
    source = await chat_session(journal_db, native_scope)
    incoming = native_transport.session()
    await runtime.observe_receipts(
        SendResponse(
            native_transport.account,
            "companion-group",
            MessageChain("aggregate must not replace split receipts"),
            [MessageObject("receipt-one", "first"), MessageObject("receipt-two", "second")],
            incoming,
        ),
        session_factory=journal_db.factory,
    )
    await runtime.observe_receipts(
        SendResponse(native_transport.account, "companion-group", MessageChain("failed send"), [], incoming),
        session_factory=journal_db.factory,
    )
    page = await store.message_page(source, session_factory=journal_db.factory)
    assert {item["message"]["content"] for item in page["items"]} == {"first", "second"}
    assert all(item["message"]["direction"] == "outgoing" for item in page["items"])
    assert await native_rows(journal_db, AgentTurn) == []


@pytest.mark.asyncio
async def test_safe_versions_retain_edits_and_native_tombstones(journal_db):
    native_scope = await scope(journal_db)
    source = await chat_session(journal_db, native_scope)
    first = await observed(journal_db, native_scope, "editable", "first https://secret.invalid/path?token=private")
    async with journal_db.factory() as db, db.begin():
        await store.observe_message(
            db,
            scope=native_scope,
            native_message_id="editable",
            direction="incoming",
            speaker_id="platform-alice",
            speaker_name="Alice",
            projection=project([Text("不要收藏"), Image(src="data:image/png;base64,private-pixels")]),
            observed_at=AT + timedelta(seconds=1),
            mutation="update",
        )
    async with journal_db.factory() as db, db.begin():
        await store.observe_message(
            db,
            scope=native_scope,
            native_message_id="editable",
            direction="incoming",
            speaker_id="platform-alice",
            speaker_name="Alice",
            projection=None,
            observed_at=AT + timedelta(seconds=2),
            mutation="delete",
        )
    detail = await store.message_detail(source, first.message_ref, session_factory=journal_db.factory)
    body = detail["message"]
    assert body["deleted"] is True
    assert body["edited"] is True
    assert body["source_revision"] == 3
    assert [version["source_revision"] for version in body["versions"]] == [1, 2, 3]
    assert body["versions"][0]["content"] == "first [link redacted]"
    persisted = json.dumps(
        [row.__dict__.get("content", "") for row in await native_rows(journal_db, JournalMessageVersion)]
    )
    assert "private-pixels" not in persisted
    assert "secret.invalid" not in persisted
    assert body["images"] == [{"index": 0, "loadable": False}]
    changes = await native_rows(journal_db, ActivityChange)
    assert [change.kind for change in changes] == ["message", "message", "message"]
    assert not changes[-1].deleted  # Tombstone remains a visible saved archive item.


def test_different_native_image_bytes_change_fingerprint_without_persisting_source():
    first = project([Image(src="data:image/png;base64,FIRST")])
    second = project([Image(src="data:image/png;base64,SECOND")])
    assert first.content == second.content == "[Image]"
    assert first.fingerprint != second.fingerprint
    assert "FIRST" not in first.content


@pytest.mark.asyncio
async def test_score_batch_keeps_order_and_exact_pre_edit_versions(journal_db, native_transport):
    native_scope = await scope(journal_db)
    source = await chat_session(journal_db, native_scope)
    alice = native_transport.session(message="score-alice", content="old wording")
    bob = native_transport.session(message="score-bob", user="platform-bob", content="second input")
    inputs = (
        DialogueInput(alice, Contexts(), False, NOW, sequence=1),
        DialogueInput(bob, Contexts(), False, NOW, sequence=2),
    )
    captured = await runtime.admission_sources(native_scope, inputs, session_factory=journal_db.factory)
    await observed(
        journal_db, native_scope, "score-alice", "new wording", at=AT + timedelta(seconds=1), mutation="update"
    )
    decision_ref = await store.record_admission(
        native_scope,
        SimpleNamespace(revision=4),
        inputs,
        SpeechGateResult("scored", SpeechScore(1, 0.9), 75),
        started_at=NOW,
        finished_at=NOW,
        source_versions=captured,
        session_factory=journal_db.factory,
    )
    decisions = await native_rows(journal_db, JournalAdmission)
    assert len(decisions) == 1
    assert decisions[0].decision_ref == decision_ref
    assert (decisions[0].raw_score, decisions[0].score, decisions[0].confidence) == (1, 25, 0.9)
    assert not decisions[0].admitted
    assert not decisions[0].fallback
    sources = await native_rows(journal_db, JournalAdmissionSource)
    assert [(row.position, row.native_message_id, row.captured_version) for row in sources] == [
        (0, "score-alice", 1),
        (1, "score-bob", 1),
    ]
    page = await store.message_page(source, session_factory=journal_db.factory)
    assert len(page["items"]) == 2
    assert all(item["message"]["decisions"][0]["decision_ref"] == decision_ref for item in page["items"])
    detail = await store.message_detail(
        source, page["items"][0]["message"]["message_ref"], session_factory=journal_db.factory
    )
    batch = detail["message"]["decisions"][0]
    assert [(item["position"], item["source_revision"]) for item in batch["sources"]] == [(0, 1), (1, 1)]
    assert all(item["message_ref"] is not None and not item["gap"] for item in batch["sources"])
    assert await native_rows(journal_db, AgentTurn) == []


@pytest.mark.asyncio
async def test_actual_low_score_discard_is_archived_without_generation(journal_db, native_transport):
    native_scope = await scope(journal_db)
    source = await chat_session(journal_db, native_scope)
    await set_policy(native_scope.id, "ambient", proactive_contact=False, persona_key="alpha", now=NOW)
    clock = Clock()
    calls = []

    async def gate(_scope, _mode, inputs):
        calls.append(inputs)
        return SpeechGateResult("scored", SpeechScore(0.5, 0.8), 75)

    async def runner(_batch):
        raise AssertionError("Low-score input must not invoke a conversational generation")

    manager = DialogueManager(config(), runner, clock=clock, session_factory=journal_db.factory, speech_gate=gate)
    try:
        incoming = native_transport.session(message="rejected-real", content="quiet human side conversation")
        assert await manager.admit(incoming, Contexts(), directed=False)
        clock.advance(seconds=2)
        await asyncio.wait_for(manager.drain(), 5)
        assert len(calls) == 1
        assert len(await native_rows(journal_db, JournalAdmission)) == 1
        page = await store.message_page(source, session_factory=journal_db.factory)
        assert page["items"][0]["message"]["decisions"][0]["admitted"] is False
        assert page["items"][0]["message"]["turn_refs"] == []
        assert await native_rows(journal_db, AgentTurn) == []
        assert native_transport.network.wire == []
    finally:
        await manager.aclose()


@pytest.mark.asyncio
async def test_exact_applied_sources_link_without_observer_input_injection(journal_db, native_transport):
    native_scope = await scope(journal_db)
    source = await chat_session(journal_db, native_scope)
    real = native_transport.session(message="applied-source", content="genuine original")
    untouched = native_transport.session(message="observer-only", content="not admitted")
    await runtime.observe_native_event(untouched.event, session_factory=journal_db.factory)
    turn = await session_manager.start_turn(
        source,
        trigger_message_id="applied-source",
        user_id="alice",
        user_name="Alice",
        conversation_user_id=None,
        fresh_context=False,
    )
    recorder = AgentTurnRecorder()
    recorder.record_user_input("genuine original", user_name="Alice", fresh_context=False)
    await runtime.stamp_user_input_sources(recorder, real, session_factory=journal_db.factory)
    await agent_events.persist_agent_events(turn.id, recorder.events)
    mapping = await store.messages_for_turns(source, [turn.turn_ref], session_factory=journal_db.factory)
    assert len(mapping[turn.turn_ref]) == 1
    page = await store.message_page(source, session_factory=journal_db.factory)
    by_text = {item["message"]["content"]: item["message"] for item in page["items"]}
    assert by_text["genuine original"]["turn_refs"] == [turn.turn_ref]
    assert by_text["not admitted"]["turn_refs"] == []
    events = await agent_events.load_turn_events(turn.id)
    assert len(events) == 1
    assert events[0].event_type == "user_input"
    assert len(await native_rows(journal_db, JournalTurnSource)) == 1


@pytest.mark.asyncio
async def test_receive_session_and_account_isolation_are_strict(journal_db):
    first_scope = await scope(journal_db)
    first = await chat_session(journal_db, first_scope)
    saved = await observed(journal_db, first_scope, "same-native-id", "first account")
    async with journal_db.factory() as db, db.begin():
        other_scope = ChatScope(
            platform=first_scope.platform, account_id="another-bot", channel_id=first_scope.channel_id
        )
        db.add(other_scope)
        await db.flush()
        original = await db.get(ContextSession, first.id)
        original.status = "closed"
    second = await chat_session(journal_db, first_scope, sequence=2)
    await observed(journal_db, first_scope, "next-session", "second session")
    with pytest.raises(CompanionAdminError):
        await store.message_detail(second, saved.message_ref, session_factory=journal_db.factory)
    assert [
        item["message"]["content"]
        for item in (await store.message_page(first, session_factory=journal_db.factory))["items"]
    ] == ["first account"]
    assert [
        item["message"]["content"]
        for item in (await store.message_page(second, session_factory=journal_db.factory))["items"]
    ] == ["second session"]
    other_source = await chat_session(journal_db, other_scope)
    await observed(journal_db, other_scope, "same-native-id", "other account")
    assert [
        item["message"]["content"]
        for item in (await store.message_page(other_source, session_factory=journal_db.factory))["items"]
    ] == ["other account"]
    with pytest.raises(CompanionAdminError):
        await store.message_detail(other_source, saved.message_ref, session_factory=journal_db.factory)


@pytest.mark.asyncio
async def test_pagination_ties_and_concurrent_inserts_do_not_drop_snapshot_rows(journal_db):
    native_scope = await scope(journal_db)
    source = await chat_session(journal_db, native_scope)
    async with journal_db.factory() as db, db.begin():
        for number in range(107):
            await store.observe_message(
                db,
                scope=native_scope,
                native_message_id=f"tie-{number}",
                direction="incoming",
                speaker_id="alice",
                speaker_name="Alice",
                projection=project([Text(str(number))]),
                observed_at=AT,
            )
    page = await store.message_page(source, limit=17, session_factory=journal_db.factory)
    refs = [item["key"] for item in page["items"]]
    await observed(journal_db, native_scope, "new-insert", "not part of insertion snapshot")
    while page["next_cursor"]:
        page = await store.message_page(
            source, limit=17, cursor=page["next_cursor"], session_factory=journal_db.factory
        )
        refs.extend(item["key"] for item in page["items"])
    assert len(refs) == len(set(refs)) == 107
    assert all(item["message"]["content"] != "not part of insertion snapshot" for item in page["items"])


@pytest.mark.asyncio
async def test_initialization_is_idempotent_and_legacy_coverage_is_honest(journal_db):
    native_scope = await scope(journal_db)
    source = await chat_session(journal_db, native_scope)
    await store.initialize_journal_store(session_factory=journal_db.factory, now=NOW + timedelta(days=1))
    assert len(await native_rows(journal_db, JournalCollectionState)) == 1
    async with journal_db.factory() as db, db.begin():
        state = await db.get(JournalCollectionState, 1)
        state.instance_id = "prior-process"
        db.add(
            Conversation(
                channel_id=native_scope.channel_id,
                user_id="legacy",
                user_name="Legacy",
                role="user",
                content="retained perception",
            )
        )
    await store.initialize_journal_store(session_factory=journal_db.factory, now=NOW + timedelta(days=2))
    coverage = await store.message_coverage(source, session_factory=journal_db.factory)
    assert coverage["collection_started_at"] == NOW.isoformat()
    assert coverage["legacy_complete"] is False
    assert coverage["archive_complete"] is False
    assert coverage["gaps"][0]["reason"] == "process_restart_unobserved_interval"
    assert (await store.message_page(source, session_factory=journal_db.factory))["items"] == []
    assert await native_rows(journal_db, JournalAdmission) == []
    assert len(await native_rows(journal_db, Conversation)) == 1


@pytest.mark.asyncio
async def test_native_observer_disposer_drains_receipts_and_unregisters(journal_db, native_transport):
    native_scope = await scope(journal_db)
    source = await chat_session(journal_db, native_scope)
    dispose = runtime.install_journal_observer(session_factory=journal_db.factory)
    incoming = native_transport.session(message="runtime-observed", content="observed before admission")
    try:
        await es.publish(incoming.event)
        await incoming.send("genuine receipt")
    finally:
        await dispose()
    page = await store.message_page(source, session_factory=journal_db.factory)
    assert {item["message"]["content"] for item in page["items"]} == {"observed before admission", "genuine receipt"}
    await es.publish(native_transport.session(message="after-unload", content="must not be observed").event)
    await incoming.send("after observer disposal")
    assert len((await store.message_page(source, session_factory=journal_db.factory))["items"]) == 2


@pytest.mark.asyncio
async def test_invalidated_late_score_is_not_a_decision_or_a_generation(journal_db, native_transport):
    native_scope = await scope(journal_db)
    source = await chat_session(journal_db, native_scope)
    await set_policy(native_scope.id, "ambient", proactive_contact=False, persona_key="alpha", now=NOW)
    clock = Clock()
    entered, release = asyncio.Event(), asyncio.Event()
    calls = []

    async def gate(_scope, _mode, inputs):
        calls.append(inputs)
        entered.set()
        try:
            await release.wait()
        except asyncio.CancelledError:
            await release.wait()  # A provider can settle after cancellation.
        return SpeechGateResult("scored", SpeechScore(4, 0.9), 75)

    async def runner(_batch):
        raise AssertionError("An invalidated late assessment must never start a generation")

    manager = DialogueManager(config(), runner, clock=clock, session_factory=journal_db.factory, speech_gate=gate)
    try:
        incoming = native_transport.session(message="cancelled-score", content="native source")
        await manager.admit(incoming, Contexts(), directed=False)
        clock.advance(seconds=2)
        manager.wake()
        await asyncio.wait_for(entered.wait(), 5)
        await runtime.observe_native_event(incoming.event, mutation="delete", session_factory=journal_db.factory)
        await manager.revise(incoming, Contexts(), deleted=True)
        release.set()
        await asyncio.wait_for(manager.drain(), 5)
        assert len(calls) == 1
        assert await native_rows(journal_db, JournalAdmission) == []
        assert await native_rows(journal_db, AgentTurn) == []
        assert (await store.message_page(source, session_factory=journal_db.factory))["items"][0]["message"][
            "deleted"
        ] is True
    finally:
        release.set()
        await manager.aclose()


@pytest.mark.asyncio
async def test_pre_readiness_capture_never_queries_uninitialized_database(journal_db, native_transport, monkeypatch):
    monkeypatch.setattr(store, "_READY", False)

    def forbidden_factory():
        raise AssertionError("A pre-readiness observer must not query database tables")

    incoming = native_transport.session(message="before-ready")
    assert await runtime.observe_native_event(incoming.event, session_factory=forbidden_factory) is None
    assert await runtime.capture_source(incoming, session_factory=forbidden_factory) is None
    await runtime.observe_receipts(
        SendResponse(
            native_transport.account,
            "companion-group",
            MessageChain("body"),
            [MessageObject("before-ready-receipt", "body")],
            incoming,
        ),
        session_factory=forbidden_factory,
    )


@pytest.mark.asyncio
async def test_preview_is_bounded_and_detail_reads_full_saved_safe_content(journal_db):
    native_scope = await scope(journal_db)
    source = await chat_session(journal_db, native_scope)
    saved = await observed(journal_db, native_scope, "long-message", "long " * 1000)
    item = (await store.message_page(source, session_factory=journal_db.factory))["items"][0]
    assert len(item["message"]["content"]) == 800
    assert item["message"]["content_chars"] == 5000
    assert item["message"]["content_truncated"] is True
    detail = await store.message_detail(source, saved.message_ref, session_factory=journal_db.factory)
    assert len(detail["message"]["content"]) == 5000
    assert detail["message"]["content_truncated"] is False


@pytest.mark.asyncio
async def test_blank_receipt_is_an_explicit_gap_not_requested_aggregate(journal_db, native_transport):
    native_scope = await scope(journal_db)
    source = await chat_session(journal_db, native_scope)
    incoming = native_transport.session()
    await runtime.observe_receipts(
        SendResponse(
            native_transport.account,
            "companion-group",
            MessageChain("REQUESTED_AGGREGATE_MUST_NOT_BE_ARCHIVED"),
            [MessageObject("blank-receipt", "")],
            incoming,
        ),
        session_factory=journal_db.factory,
    )
    item = (await store.message_page(source, session_factory=journal_db.factory))["items"][0]
    assert item["message"]["content_available"] is False
    assert "REQUESTED_AGGREGATE" not in item["message"]["content"]
    assert "协议未返回" in item["message"]["content"]
    assert item["message"]["delivery_event_refs"] == []


@pytest.mark.asyncio
@pytest.mark.parametrize("events_first", [False, True])
async def test_native_receipt_event_binding_survives_both_write_orders(journal_db, native_transport, events_first):
    native_scope = await scope(journal_db)
    source = await chat_session(journal_db, native_scope)
    incoming = native_transport.session(message="receipt-binding-root")
    turn = await session_manager.start_turn(
        source,
        trigger_message_id="receipt-binding-root",
        user_id="alice",
        user_name="Alice",
        conversation_user_id=None,
        fresh_context=False,
    )
    recorder = AgentTurnRecorder()
    with delivery_audit_scope(incoming, lambda _message: None) as audit:
        audit.bind(recorder)
        receipts = await incoming.send("actual individually confirmed body")
        await audit.drain()
    event = SendResponse(
        native_transport.account, "companion-group", MessageChain("not an individual receipt body"), receipts, incoming
    )
    if events_first:
        await agent_events.persist_agent_events(turn.id, recorder.events)
        assert len(await native_rows(journal_db, JournalReceiptBinding)) == 1
        assert await native_rows(journal_db, JournalTurnSource) == []
        await runtime.observe_receipts(event, session_factory=journal_db.factory)
    else:
        await runtime.observe_receipts(event, session_factory=journal_db.factory)
        assert await native_rows(journal_db, JournalTurnSource) == []
        await agent_events.persist_agent_events(turn.id, recorder.events)
    saved_events = await agent_events.load_turn_events(turn.id)
    delivery = next(item for item in saved_events if item.event_type == "message_delivery")
    assert agent_events.load_event_payload(delivery)["native_message_ids"] == [receipts[0].id]
    directions = (
        await store.message_directions_for_turns(source, [turn.turn_ref], session_factory=journal_db.factory)
    )[turn.turn_ref]
    assert directions["outgoing"] is True
    assert directions["outgoing_event_refs"] == [delivery.event_ref]
    assert directions["outgoing_event_count"] == directions["outgoing_count"] == 1
    assert len(native_transport.network.wire) == 1
    await runtime.observe_receipts(event, session_factory=journal_db.factory)
    links = await native_rows(journal_db, JournalTurnSource)
    assert len(links) == 1
    assert links[0].event_id == delivery.id
    messages = (await store.message_page(source, session_factory=journal_db.factory))["items"]
    assert messages[0]["message"]["delivery_event_refs"] == [delivery.event_ref]


@pytest.mark.asyncio
async def test_one_blank_receipt_prevents_hiding_aggregate_delivery_event(journal_db, native_transport):
    native_scope = await scope(journal_db)
    source = await chat_session(journal_db, native_scope)
    incoming = native_transport.session(message="split-root")
    turn = await session_manager.start_turn(
        source,
        trigger_message_id="split-root",
        user_id="alice",
        user_name="Alice",
        conversation_user_id=None,
        fresh_context=False,
    )
    recorder = AgentTurnRecorder()
    event = SendResponse(
        native_transport.account,
        "companion-group",
        MessageChain("aggregate delivery request"),
        [MessageObject("visible-receipt", "actual visible part"), MessageObject("unknown-receipt", "")],
        incoming,
    )
    with delivery_audit_scope(incoming, lambda _message: None) as audit:
        audit.bind(recorder)
        await es.publish(event)
        await audit.drain()
    await agent_events.persist_agent_events(turn.id, recorder.events)
    await runtime.observe_receipts(event, session_factory=journal_db.factory)
    coverage = (await store.message_directions_for_turns(source, [turn.turn_ref], session_factory=journal_db.factory))[
        turn.turn_ref
    ]
    assert coverage["outgoing"] is False
    assert coverage["outgoing_event_refs"] == []
    assert coverage["outgoing_count"] == 1
    assert len(await native_rows(journal_db, JournalReceiptBinding)) == 2
    delivery = next(
        item for item in await agent_events.load_turn_events(turn.id) if item.event_type == "message_delivery"
    )
    messages = (await store.message_page(source, session_factory=journal_db.factory))["items"]
    assert len(messages) == 2
    assert all(item["message"]["delivery_event_refs"] == [delivery.event_ref] for item in messages)
    assert sum(not item["message"]["content_available"] for item in messages) == 1
    async with journal_db.factory() as db, db.begin():
        await store.observe_message(
            db,
            scope=native_scope,
            native_message_id="unknown-receipt",
            direction="outgoing",
            speaker_id=native_transport.account.self_id,
            speaker_name="Bot",
            projection=project([Text("genuine later body")]),
            observed_at=datetime.utcnow() + timedelta(seconds=5),
            mutation="update",
        )
    messages = (await store.message_page(source, session_factory=journal_db.factory))["items"]
    updated = next(item["message"] for item in messages if item["message"]["content"] == "genuine later body")
    assert updated["content_available"] is True
    assert updated["delivery_event_refs"] == []


@pytest.mark.asyncio
async def test_missing_supplement_and_current_edit_never_hide_original_model_inputs(journal_db, native_transport):
    native_scope = await scope(journal_db)
    source = await chat_session(journal_db, native_scope)
    incoming = native_transport.session(message="exact-root", content="original model-used wording")
    turn = await session_manager.start_turn(
        source,
        trigger_message_id="exact-root",
        user_id="alice",
        user_name="Alice",
        conversation_user_id=None,
        fresh_context=False,
    )
    recorder = AgentTurnRecorder()
    recorder.record_user_input("original model-used wording", user_name="Alice", fresh_context=False)
    await runtime.stamp_user_input_sources(recorder, incoming, session_factory=journal_db.factory)
    await agent_events.persist_agent_events(turn.id, recorder.events)
    first = (await store.message_directions_for_turns(source, [turn.turn_ref], session_factory=journal_db.factory))[
        turn.turn_ref
    ]
    assert first["incoming"] is True
    assert len(first["incoming_event_refs"]) == 1
    extra = AgentTurnRecorder()
    extra.append("user_input", role="user", payload={"content": "actual supplemental input without archived source"})
    from dataclasses import replace

    await agent_events.persist_agent_events(turn.id, [replace(extra.events[0], sequence=2)])
    partial = (await store.message_directions_for_turns(source, [turn.turn_ref], session_factory=journal_db.factory))[
        turn.turn_ref
    ]
    assert partial["incoming"] is False
    assert partial["incoming_event_refs"] == first["incoming_event_refs"]
    changes_before = await native_rows(journal_db, ActivityChange)
    await observed(
        journal_db,
        native_scope,
        "exact-root",
        "edited text now visible",
        at=AT + timedelta(seconds=1),
        mutation="update",
    )
    changed = (await store.message_directions_for_turns(source, [turn.turn_ref], session_factory=journal_db.factory))[
        turn.turn_ref
    ]
    assert changed["incoming"] is False
    assert changed["incoming_event_refs"] == []
    assert any(
        item.kind == "turn" and item.ref == turn.turn_ref
        for item in (await native_rows(journal_db, ActivityChange))[len(changes_before) :]
    )


@pytest.mark.asyncio
async def test_image_only_update_invalidates_source_and_stale_create_cannot_revive_it(journal_db, native_transport):
    native_scope = await scope(journal_db)
    await chat_session(journal_db, native_scope)
    original = native_transport.session(message="image-source", content='<img src="data:image/png;base64,OLD_PIXELS"/>')
    source = await runtime.capture_source(original, session_factory=journal_db.factory)
    assert source is not None
    async with journal_db.factory() as db, db.begin():
        assert await runtime.source_is_current(native_scope, source, db=db)
    replacement = native_transport.session(
        message="image-source", content='<img src="data:image/png;base64,NEW_PIXELS"/>'
    )
    await runtime.observe_native_event(replacement.event, mutation="update", session_factory=journal_db.factory)
    latest = await store.native_message_state(native_scope.id, "image-source", session_factory=journal_db.factory)
    assert latest["revision"] == 2
    assert await runtime.capture_source(original, session_factory=journal_db.factory) == source
    async with journal_db.factory() as db, db.begin():
        assert not await runtime.source_is_current(native_scope, source, db=db)
    await runtime.observe_native_event(original.event, session_factory=journal_db.factory)
    assert (await store.native_message_state(native_scope.id, "image-source", session_factory=journal_db.factory))[
        "revision"
    ] == 2
    await runtime.observe_native_event(replacement.event, mutation="delete", session_factory=journal_db.factory)
    await runtime.observe_native_event(original.event, session_factory=journal_db.factory)
    assert (await store.native_message_state(native_scope.id, "image-source", session_factory=journal_db.factory))[
        "deleted"
    ] is True
    versions = await native_rows(journal_db, JournalMessageVersion)
    assert len(versions) == 3
    assert versions[0].fingerprint != versions[1].fingerprint
    assert "OLD_PIXELS" not in versions[0].content
    assert "NEW_PIXELS" not in versions[1].content


def test_journal_source_and_receipt_metadata_never_enter_model_reads_or_handoff():
    private = {
        "journal_source": {"message_ref": "private-message", "revision": 1, "native_message_id": "private-native"},
        "native_message_ids": ["private-receipt"],
        "native_message_fingerprints": {"private-receipt": "private-hash"},
    }
    event = AgentEvent(
        event_ref="event-public",
        turn_id=1,
        sequence=1,
        event_type="user_input",
        role="user",
        status="recorded",
        effect="none",
        tool_name="",
        model_visible=True,
        payload_json=json.dumps({"content": "safe user wording", **private}),
    )
    readable = model_readable_payload(event)
    digest = payload_digest(readable)
    assert readable == {"content": "safe user wording"}
    assert "private-" not in json.dumps(session_handoff._event_summary(event))
    for key in private:
        with pytest.raises(KeyError):
            public_payload_path(readable, key)
        with pytest.raises(KeyError):
            public_payload_path({"content": private}, "content." + key)
    tool = AgentEvent(
        event_ref="event-tool",
        turn_id=1,
        sequence=2,
        event_type="tool_result",
        model_visible=True,
        payload_json=json.dumps({"result": {"public": "retained", **private}}),
    )
    assert model_readable_payload(tool) == {"result": {"public": "retained"}}
    assert companion_history_payload({"public": "retained", **private}) == {"public": "retained"}
    event.payload_json = json.dumps(
        {"content": "safe user wording", **dict.fromkeys(private, "changed private metadata")}
    )
    assert payload_digest(model_readable_payload(event)) == digest


@pytest.mark.asyncio
async def test_genuine_image_update_advances_authority_even_when_url_is_unchanged(journal_db, native_transport):
    native_scope = await scope(journal_db)
    await chat_session(journal_db, native_scope)
    incoming = native_transport.session(
        message="same-url-edit", content='<img src="https://public.invalid/mutable.png"/>'
    )
    captured = await runtime.capture_source(incoming, session_factory=journal_db.factory)
    origin = Event(
        EventType.MESSAGE_UPDATED,
        NOW,
        native_transport.account.self_info,
        channel=incoming.channel,
        user=incoming.event.user,
        member=incoming.event.member,
        message=MessageObject("same-url-edit", '<img src="https://public.invalid/mutable.png"/>'),
    )
    updated = MessageUpdatedEvent(native_transport.account, origin)
    await runtime.observe_native_event(updated, mutation="update", session_factory=journal_db.factory)
    current = await store.native_message_state(native_scope.id, "same-url-edit", session_factory=journal_db.factory)
    assert current["revision"] == 2
    assert not await runtime.source_is_current(native_scope, captured, session_factory=journal_db.factory)
    assert await runtime.capture_source(incoming, session_factory=journal_db.factory) == captured
    latest_source = await runtime.capture_source(
        Session(native_transport.account, updated), session_factory=journal_db.factory
    )
    assert latest_source["revision"] == 2
    assert latest_source != captured
    versions = await native_rows(journal_db, JournalMessageVersion)
    assert versions[0].fingerprint == versions[1].fingerprint
    assert versions[1].edited is True


@pytest.mark.asyncio
async def test_image_source_snapshot_uses_native_body_not_mutated_event_content(journal_db, native_transport):
    native_scope = await scope(journal_db)
    source = await chat_session(journal_db, native_scope)
    incoming = native_transport.session(
        message="immutable-image-source",
        content='<at id="companion-bot" name="Bot"/> Original <img src="https://image.example/source.png"/>',
    )
    expected = project(incoming.event.content)
    incoming.event.content = MessageChain("Addressing or another handler changed this view")
    await runtime.observe_native_event(incoming.event, session_factory=journal_db.factory)
    body = (await store.message_page(source, session_factory=journal_db.factory))["items"][0]["message"]
    assert body["content"] == expected.content
    assert body["images"] == [{"index": 0, "loadable": True}]
    state = await store.native_message_state(
        native_scope.id, "immutable-image-source", session_factory=journal_db.factory
    )
    assert state["fingerprint"] == expected.fingerprint
    assert (await runtime.capture_source(incoming, session_factory=journal_db.factory))["message_ref"] == body[
        "message_ref"
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("echo_kind", ["receipt", "update"])
async def test_empty_outgoing_echo_cannot_erase_retained_body(journal_db, native_transport, echo_kind):
    native_scope = await scope(journal_db)
    source = await chat_session(journal_db, native_scope)
    incoming = native_transport.session()
    await runtime.observe_receipts(
        SendResponse(
            native_transport.account,
            "companion-group",
            MessageChain("actual sent body"),
            [MessageObject("retained-body", "actual sent body")],
            incoming,
        ),
        session_factory=journal_db.factory,
    )
    if echo_kind == "receipt":
        await runtime.observe_receipts(
            SendResponse(
                native_transport.account,
                "companion-group",
                MessageChain("must not replace retained body"),
                [MessageObject("retained-body", "")],
                incoming,
            ),
            session_factory=journal_db.factory,
        )
    else:
        origin = Event(
            EventType.MESSAGE_UPDATED,
            datetime.utcnow() + timedelta(seconds=5),
            native_transport.account.self_info,
            channel=incoming.channel,
            user=native_transport.account.self_info.user,
            message=MessageObject("retained-body", ""),
        )
        await runtime.observe_native_event(
            MessageUpdatedEvent(native_transport.account, origin),
            mutation="update",
            session_factory=journal_db.factory,
        )
    (item,) = (await store.message_page(source, session_factory=journal_db.factory))["items"]
    assert item["message"]["content"] == "actual sent body"
    assert item["message"]["content_available"] is True
    assert item["message"]["source_revision"] == 1
    assert item["message"]["edited"] is False
    assert len(await native_rows(journal_db, JournalMessageVersion)) == 1
    async with journal_db.factory() as db, db.begin():
        await store.observe_message(
            db,
            scope=native_scope,
            native_message_id="retained-body",
            direction="outgoing",
            speaker_id=native_transport.account.self_id,
            speaker_name="Bot",
            projection=None,
            observed_at=datetime.utcnow() + timedelta(seconds=10),
            mutation="delete",
        )
    (item,) = (await store.message_page(source, session_factory=journal_db.factory))["items"]
    assert item["message"]["deleted"] is True
    assert item["message"]["content"] == "actual sent body"
    assert item["message"]["source_revision"] == 2
