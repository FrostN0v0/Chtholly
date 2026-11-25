"""Question persistence, association and native tools; real routing lives in the probe."""

from __future__ import annotations

import json
from types import SimpleNamespace
import asyncio
from datetime import datetime, timedelta
from dataclasses import replace

import pytest
from sqlalchemy import select
from arclet.letoderea import Contexts
from companion_helpers import MODEL, config, response, tool_call, native_tools, install_provider
from arclet.entari.const import ITEM_SESSION
from scripts.native_probe_transport import registered_tool

from plugins.llm_chat.models import AgentTurn, ChatScope, ContextSession, ScopePersonaSelection, SessionPersonaSnapshot
from plugins.llm_chat.identity import ChatIdentity
from plugins.llm_chat.questions import store, runtime
from plugins.llm_chat.tools.ask import register_ask_tool
from utils.turn_resolution_core import TurnResolution
from plugins.llm_chat.generation import generate_chat_response
from plugins.llm_chat.web.policy import WebAccessLimits
from plugins.llm_chat.image_inputs import ImageInputs
from plugins.llm_chat.agent_context import AgentAccessContext
from plugins.llm_chat.core.delivery import DeliveryState
from plugins.llm_chat.tools.send_msg import SendMsgToolContext, register_send_msg
from plugins.llm_chat.context_builder import question_continuation_message
from plugins.llm_chat.core.tool_trace import ToolTraceRecorder
from plugins.llm_chat.image_resources import store as resource_store
from plugins.llm_chat.questions.models import QuestionTask, PendingQuestion
from plugins.llm_chat.tools.finish_turn import register_finish_turn
from plugins.llm_chat.questions.checkpoint import build_checkpoint

pytest_plugins = ["companion_helpers"]


@pytest.fixture
async def questions_db(companion_db, monkeypatch):
    for module in (store, runtime, resource_store):
        monkeypatch.setattr(module, "get_session", companion_db.factory)
    await store.initialize_question_store(session_factory=companion_db.factory)
    from plugins.llm_chat.conversation_journal.store import initialize_journal_store

    await initialize_journal_store(session_factory=companion_db.factory)
    async with companion_db.factory() as db, db.begin():
        scope = ChatScope(platform="onebot", account_id="companion-bot", channel_id="companion-group")
        db.add(scope)
        await db.flush()
        session = ContextSession(
            scope_id=scope.id,
            sequence=1,
            persona_hash="persona-current",
            tool_schema_hash="schema-current",
            model_name="test-model",
        )
        db.add(session)
        db.add(ScopePersonaSelection(scope_id=scope.id, persona_key="alpha"))
        await db.flush()
        turn = AgentTurn(session_id=session.id, sequence=1, user_id="alice", user_name="Alice")
        db.add(turn)
        await db.flush()
    access = AgentAccessContext(
        scope_id=scope.id,
        session_id=session.id,
        turn_id=turn.id,
        user_id="alice",
        raw_user_text="Prepare the blue design after I choose its shade.",
    )
    return SimpleNamespace(factory=companion_db.factory, scope=scope, session=session, turn=turn, access=access)


async def intent(database, **overrides):
    values = {
        "access": database.access,
        "platform_user_id": "platform-alice",
        "text_value": "Which shade?",
        "options": ["navy", "sky"],
        "allow_free_text": True,
        "checkpoint": {"version": 1, "effects": [], "resources": []},
        "session_factory": database.factory,
    }
    values.update(overrides)
    return await store.create_intent(**values)


async def open_question(database, **overrides):
    task, row, _ = await intent(database, **overrides)
    assert await store.transition(row.question_ref, ("intent",), "sending", session_factory=database.factory)
    assert await store.transition(
        row.question_ref, ("sending",), "open", receipts=["question-receipt"], session_factory=database.factory
    )
    return task, row


@pytest.mark.asyncio
async def test_checkpoint_is_exact_json_and_creation_is_idempotent(questions_db):
    task, row, created = await intent(questions_db)
    again, same, repeated = await intent(questions_db)
    assert created
    assert not repeated
    assert same.question_ref == row.question_ref
    assert task.original_work == questions_db.access.raw_user_text
    assert again.task_ref == task.task_ref
    with pytest.raises(ValueError, match="runtime objects"):
        build_checkpoint([], [{"resource_ref": object()}])
    event = SimpleNamespace(
        execution_ref="exec-done",
        tool_name="generate_image",
        status="succeeded",
        effect="none",
        arguments={"image_ref": "img_oldsecret", "prompt": "blue"},
        outcome={
            "resource_ref": "resource-durable",
            "media_ref": "media_oneshot",
            "image_url": "data:image/png;base64,xxx",
        },
    )
    checkpoint = build_checkpoint([event], [{"resource_ref": "resource-durable", "source": "generated"}])
    serialized = json.dumps(checkpoint)
    assert "resource-durable" in serialized
    assert "img_oldsecret" not in serialized
    assert "media_oneshot" not in serialized
    assert "base64" not in serialized


@pytest.mark.asyncio
@pytest.mark.parametrize("expiry_hours", [-1, 0, 720])
async def test_question_expiry_preserves_administrator_duration(questions_db, expiry_hours):
    before = datetime.utcnow()
    _, row, created = await intent(questions_db, expiry_hours=expiry_hours)
    after = datetime.utcnow()
    assert created
    assert before + timedelta(hours=expiry_hours) <= row.expires_at <= after + timedelta(hours=expiry_hours)


@pytest.mark.asyncio
@pytest.mark.parametrize("expiry_hours", [True, "24", 1.5])
async def test_question_expiry_keeps_integer_type_validation(questions_db, expiry_hours):
    with pytest.raises(ValueError, match="Invalid question expiry"):
        await intent(questions_db, expiry_hours=expiry_hours)


@pytest.mark.asyncio
async def test_confirmed_wait_survives_restart_unknown_send_never_replays(questions_db):
    task, row = await open_question(questions_db)
    await store.initialize_question_store(session_factory=questions_db.factory)
    rows = await store.pending_for(
        platform="onebot",
        account_id="companion-bot",
        channel_id="companion-group",
        user_id="alice",
        platform_user_id="platform-alice",
        session_factory=questions_db.factory,
    )
    assert [item.question_ref for item in rows] == [row.question_ref]
    assert await store.transition(row.question_ref, ("open",), "unknown", session_factory=questions_db.factory)
    await store.initialize_question_store(session_factory=questions_db.factory)
    _, same, created = await intent(questions_db)
    assert not created
    assert same.status == "unknown"
    assert not await store.accept_answer(
        row.question_ref,
        user_id="alice",
        platform_user_id="platform-alice",
        message_id="answer",
        answer="navy",
        session_factory=questions_db.factory,
    )


@pytest.mark.asyncio
async def test_default_persona_questions_use_the_historical_snapshot_without_pinning_selection(questions_db):
    async with questions_db.factory() as db, db.begin():
        selected = await db.get(ScopePersonaSelection, questions_db.scope.id)
        await db.delete(selected)
        db.add(SessionPersonaSnapshot(session_id=questions_db.session.id, snapshot_json=json.dumps({"key": "alpha"})))
    task, row = await open_question(questions_db)
    assert task.persona_key == "alpha"
    await store.initialize_question_store(session_factory=questions_db.factory)
    pending = await store.pending_for(
        platform="onebot",
        account_id="companion-bot",
        channel_id="companion-group",
        user_id="alice",
        platform_user_id="platform-alice",
        session_factory=questions_db.factory,
    )
    assert [item.question_ref for item in pending] == [row.question_ref]
    async with questions_db.factory() as db, db.begin():
        assert await db.get(ScopePersonaSelection, questions_db.scope.id) is None
        db.add(ScopePersonaSelection(scope_id=questions_db.scope.id, persona_key="beta"))
    assert not await store.accept_answer(
        row.question_ref,
        user_id="alice",
        platform_user_id="platform-alice",
        message_id="answer-after-persona-switch",
        answer="navy",
        session_factory=questions_db.factory,
    )


@pytest.mark.asyncio
async def test_wrong_user_duplicate_late_and_reset_are_rejected(questions_db):
    _, row = await open_question(questions_db)
    assert not await store.accept_answer(
        row.question_ref,
        user_id="bob",
        platform_user_id="platform-bob",
        message_id="wrong",
        answer="navy",
        session_factory=questions_db.factory,
    )
    accepted = await asyncio.gather(
        *(
            store.accept_answer(
                row.question_ref,
                user_id="alice",
                platform_user_id="platform-alice",
                message_id="same-answer",
                answer="navy",
                session_factory=questions_db.factory,
            )
            for _ in range(2)
        )
    )
    assert sorted(accepted) == [False, True]
    assert (
        await store.cancel_questions(
            scope_id=questions_db.scope.id, reason="reset", session_factory=questions_db.factory
        )
        == 1
    )
    assert (
        await store.load_resume(row.question_ref, message_id="same-answer", session_factory=questions_db.factory)
        is None
    )


@pytest.mark.asyncio
async def test_expiry_and_persona_change_revoke_resume(questions_db):
    _, row = await open_question(questions_db)
    assert (
        await store.expire_questions(
            scope_id=questions_db.scope.id,
            now=datetime.utcnow() + timedelta(days=2),
            session_factory=questions_db.factory,
        )
        == 1
    )
    assert await store.load_resume(row.question_ref, message_id="late", session_factory=questions_db.factory) is None
    async with questions_db.factory() as db, db.begin():
        saved = await db.get(PendingQuestion, row.id)
        saved.status, saved.expires_at = "open", datetime.utcnow() + timedelta(days=1)
        selection = await db.get(ScopePersonaSelection, questions_db.scope.id)
        selection.persona_key = "beta"
    assert not await store.accept_answer(
        row.question_ref,
        user_id="alice",
        platform_user_id="platform-alice",
        message_id="new-answer",
        answer="navy",
        session_factory=questions_db.factory,
    )


@pytest.mark.asyncio
async def test_semantic_answer_uses_real_own_text_only_and_duplicate_is_consumed(
    questions_db, native_transport, monkeypatch
):
    _, row = await open_question(questions_db)
    monkeypatch.setattr("entari_plugin_llm.config.get_model_config", lambda *_args: MODEL)
    payloads = install_provider(monkeypatch, [response('{"is_answer":true,"confidence":0.99}')])
    inbound = native_transport.session(message="answer-real", content="I would like the deep navy shade.")
    assert await runtime.has_pending_for_input(inbound)
    answer = await runtime.associate_question_input(
        inbound,
        ChatIdentity("alice", "Alice", "member"),
        eligible=True,
        directed=False,
        config=config(),
        session_factory=questions_db.factory,
    )
    assert answer.resume is not None
    assert answer.resume.original_work == questions_db.access.raw_user_text
    assert len(payloads) == 1
    assert all(options["max_retries"] == 0 for options in payloads.client_options)
    assert "tools" not in payloads[0]
    assert payloads[0]["max_tokens"] == 384
    async with questions_db.factory() as db, db.begin():
        fresh = AgentTurn(session_id=questions_db.session.id, sequence=2, user_id="alice", user_name="Alice")
        db.add(fresh)
        await db.flush()
    await store.bind_resume(
        row.question_ref,
        turn_id=fresh.id,
        scope_id=questions_db.scope.id,
        session_id=questions_db.session.id,
        user_id="alice",
        platform_user_id="platform-alice",
        message_id=answer.resume.message_id,
        source_revision=answer.resume.source_revision,
        session_factory=questions_db.factory,
    )
    await store.finish_resume(row.question_ref, "completed", session_factory=questions_db.factory)
    duplicate = await runtime.associate_question_input(
        inbound,
        ChatIdentity("alice", "Alice", "member"),
        eligible=True,
        directed=True,
        config=config(),
        session_factory=questions_db.factory,
    )
    assert duplicate.consumed
    assert duplicate.resume is None
    assert len(payloads) == 1
    assert await runtime.has_pending_for_input(inbound)


@pytest.mark.asyncio
async def test_unrelated_ambiguous_wrong_user_and_quoted_content_do_not_resume(
    questions_db, native_transport, monkeypatch
):
    await open_question(questions_db)
    monkeypatch.setattr("entari_plugin_llm.config.get_model_config", lambda *_args: MODEL)
    payloads = install_provider(
        monkeypatch,
        [response('{"is_answer":false,"confidence":0.99}'), response('{"is_answer":true,"confidence":0.6}')],
    )
    for index, text in enumerate(("What is tomorrow's weather?", "Maybe we can talk about it later.")):
        result = await runtime.associate_question_input(
            native_transport.session(message=f"unrelated-{index}", content=text),
            ChatIdentity("alice", "Alice", "member"),
            eligible=True,
            directed=True,
            config=config(),
            session_factory=questions_db.factory,
        )
        assert result.resume is None
        assert not result.consumed
    wrong = native_transport.session(user="platform-bob", message="wrong-user", content="navy")
    assert not await runtime.has_pending_for_input(wrong)
    assert len(payloads) == 2
    quoted = native_transport.session(
        message="quoted-only", content='<quote id="unrelated"><author id="platform-alice"/>navy</quote>'
    )
    result = await runtime.associate_question_input(
        quoted,
        ChatIdentity("alice", "Alice", "member"),
        eligible=True,
        directed=True,
        config=config(),
        session_factory=questions_db.factory,
    )
    assert result.resume is None
    assert len(payloads) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("options", [None, ["navy", "sky"]])
async def test_native_ask_pauses_once_preserves_receipt_and_stops_sibling_tools(
    questions_db,
    native_transport,
    monkeypatch,
    options,
):
    calls = [
        tool_call("ask", {"question": "Which shade?", "options": options}, "ask-native"),
        tool_call("send_msg", {"segments": [{"type": "text", "text": "Must not run after ask."}]}, "after-ask"),
    ]
    payloads = install_provider(monkeypatch, [response(calls=calls)])
    session = native_transport.session(content=questions_db.access.raw_user_text)
    state, trace, resolution = DeliveryState(), ToolTraceRecorder(), TurnResolution()
    inputs = ImageInputs()
    inputs.bind_session(session)

    async def no_mentions(*_args):
        raise AssertionError("Question send must not invent another respondent")

    async with native_tools() as dispatcher:
        register_ask_tool(dispatcher)
        register_send_msg(dispatcher, SendMsgToolContext(no_mentions))
        schema = registered_tool("ask").function.parameters
        assert set(schema["properties"]) == {"question", "options", "allow_free_text"}
        assert "session" not in json.dumps(schema)
        await generate_chat_response(
            [{"role": "user", "content": questions_db.access.raw_user_text}],
            system="Ask only for the missing shade, then pause.",
            model="test-model",
            channel_id=session.channel.id,
            ctx=Contexts({ITEM_SESSION: session}),
            native_session=session,
            web_limits=WebAccessLimits(0, 0, 0),
            delivery_state=state,
            image_inputs=inputs,
            agent_access=questions_db.access,
            tool_trace=trace,
            resolution=resolution,
        )
    await inputs.aclose()
    assert len(payloads) == 1
    assert len(native_transport.network.wire) == 1
    assert resolution.outcome == "waiting_input"
    assert state.confirmed_deliveries == 1
    assert "Must not run" not in native_transport.network.wire[0]["content"]
    async with questions_db.factory() as db:
        row = await db.scalar(select(PendingQuestion))
        assert row.status == "open"
        assert json.loads(row.receipts_json) == ["native-receipt-1"]
        task = await db.scalar(select(QuestionTask))
        assert task.original_work == questions_db.access.raw_user_text
    await store.initialize_question_store(session_factory=questions_db.factory)
    answer_session = native_transport.session(message="answer-native", content="1" if options else "I prefer navy.")
    if not options:
        monkeypatch.setattr("entari_plugin_llm.config.get_model_config", lambda *_args: MODEL)
        install_provider(monkeypatch, [response('{"is_answer":true,"confidence":0.99}')])
    answered = await runtime.associate_question_input(
        answer_session,
        ChatIdentity("alice", "Alice", "member"),
        eligible=True,
        directed=True,
        config=config(),
        session_factory=questions_db.factory,
    )
    assert answered.resume is not None
    if options:
        assert answered.resume.selected_option == "navy"
        assert answered.resume.answer == "1"
    async with questions_db.factory() as db, db.begin():
        resumed_turn = AgentTurn(session_id=questions_db.session.id, sequence=2, user_id="alice", user_name="Alice")
        db.add(resumed_turn)
        await db.flush()
    await store.bind_resume(
        row.question_ref,
        turn_id=resumed_turn.id,
        scope_id=questions_db.scope.id,
        session_id=questions_db.session.id,
        user_id="alice",
        platform_user_id="platform-alice",
        message_id=answered.resume.message_id,
        source_revision=answered.resume.source_revision,
        session_factory=questions_db.factory,
    )
    next_payloads = install_provider(
        monkeypatch,
        [
            response(
                calls=[
                    tool_call(
                        "send_msg", {"segments": [{"type": "text", "text": "The navy design is ready."}]}, "resume-send"
                    ),
                    tool_call("finish_turn", {"outcome": "delivered"}, "resume-end"),
                ]
            )
        ],
    )
    resumed_state, resumed_resolution = DeliveryState(), TurnResolution()
    resumed_access = replace(
        questions_db.access,
        turn_id=resumed_turn.id,
        task_ref=task.task_ref,
        raw_user_text=answered.resume.original_work + "\n\n" + answered.resume.answer,
        is_operator=False,
    )
    async with native_tools() as dispatcher:
        register_ask_tool(dispatcher)
        register_send_msg(dispatcher, SendMsgToolContext(no_mentions))
        register_finish_turn(dispatcher)
        with runtime.question_resume_scope(answered.resume):
            await generate_chat_response(
                [
                    question_continuation_message(
                        {
                            "role": "user",
                            "content": json.dumps({"speaker": "Alice", "content": answered.resume.answer}),
                        },
                        answered.resume,
                    )
                ],
                system="Continue only this suspended task with current tools and permission.",
                model="test-model",
                channel_id=answer_session.channel.id,
                ctx=Contexts({ITEM_SESSION: answer_session}),
                native_session=answer_session,
                web_limits=WebAccessLimits(0, 0, 0),
                delivery_state=resumed_state,
                agent_access=resumed_access,
                resolution=resumed_resolution,
            )
    await store.finish_resume(row.question_ref, "completed", session_factory=questions_db.factory)
    assert resumed_resolution.outcome == "delivered"
    assert resumed_state.confirmed_deliveries == 1
    assert len(next_payloads) == 1
    assert len(native_transport.network.wire) == 2
    assert sum("Which shade?" in item["content"] for item in native_transport.network.wire) == 1
    assert "original_authorized_work" in json.dumps(next_payloads[0]["messages"])
    assert "send_msg" in {tool["function"]["name"] for tool in next_payloads[0]["tools"]}


@pytest.mark.asyncio
async def test_native_unknown_receipt_is_not_open_and_cannot_be_replayed(questions_db, native_transport, monkeypatch):
    native_transport.network.outcome = "unknown"
    payloads = install_provider(
        monkeypatch, [response(calls=[tool_call("ask", {"question": "Which shade?"}, "unknown-ask")])]
    )
    session = native_transport.session(content=questions_db.access.raw_user_text)
    state, resolution = DeliveryState(), TurnResolution()
    async with native_tools() as dispatcher:
        register_ask_tool(dispatcher)
        await generate_chat_response(
            [{"role": "user", "content": questions_db.access.raw_user_text}],
            system="Ask once.",
            model="test-model",
            channel_id=session.channel.id,
            ctx=Contexts({ITEM_SESSION: session}),
            native_session=session,
            web_limits=WebAccessLimits(0, 0, 0),
            delivery_state=state,
            agent_access=questions_db.access,
            resolution=resolution,
        )
    assert len(payloads) == 1
    assert len(native_transport.network.wire) == 1
    assert resolution.outcome == "waiting_input_unknown"
    await store.initialize_question_store(session_factory=questions_db.factory)
    _, row, created = await intent(questions_db)
    assert not created
    assert row.status == "unknown"
    assert state.confirmed_deliveries == 0


def test_continuation_keeps_new_actual_image_and_never_serializes_tool_calls():
    resume = SimpleNamespace(
        original_work="edit the attached source",
        question="which tone?",
        answer="use this new image",
        checkpoint={
            "effects": [{"tool": "send_msg", "effect": "confirmed"}],
            "resources": [{"resource_ref": "resource-original"}],
        },
    )
    answer = {
        "role": "user",
        "content": [
            {"type": "text", "text": json.dumps({"speaker": "Alice", "content": "use this new image"})},
            {"type": "image_url", "image_url": {"url": "data:image/png;base64,NEW-ACTUAL-PIXELS"}},
        ],
    }
    continued = question_continuation_message(answer, resume)
    assert continued["content"][-1] == answer["content"][-1]
    assert "tool_calls" not in continued
    assert "resource-original" in continued["content"][0]["text"]
    payload = json.loads(continued["content"][0]["text"])
    assert payload["speaker"] == "Alice"
    assert payload["content"] == "use this new image"
    assert payload["task_continuation"]["accepted_answer"] == "use this new image"


@pytest.mark.asyncio
async def test_unstarted_answer_correction_revokes_stale_queue_and_consumes_old_duplicates(
    questions_db, native_transport
):
    _, row = await open_question(questions_db)
    first = native_transport.session(message="queued-answer-1", content="navy")
    second = native_transport.session(message="queued-answer-2", content="sky")
    identity = ChatIdentity("alice", "Alice", "member")
    old = await runtime.associate_question_input(
        first, identity, eligible=True, directed=True, config=config(), session_factory=questions_db.factory
    )
    new = await runtime.associate_question_input(
        second, identity, eligible=True, directed=True, config=config(), session_factory=questions_db.factory
    )
    assert old.resume is not None
    assert new.resume is not None
    assert new.resume.answer == "sky"
    async with questions_db.factory() as db, db.begin():
        queued = AgentTurn(session_id=questions_db.session.id, sequence=2, user_id="alice", user_name="Alice")
        db.add(queued)
        await db.flush()
    with pytest.raises(ValueError, match="no longer authorized"):
        await store.bind_resume(
            row.question_ref,
            turn_id=queued.id,
            scope_id=questions_db.scope.id,
            session_id=questions_db.session.id,
            user_id="alice",
            platform_user_id="platform-alice",
            message_id=old.resume.message_id,
            source_revision=old.resume.source_revision,
            session_factory=questions_db.factory,
        )
    duplicate = await runtime.associate_question_input(
        first, identity, eligible=True, directed=True, config=config(), session_factory=questions_db.factory
    )
    assert duplicate.consumed
    assert duplicate.resume is None
    await store.initialize_question_store(session_factory=questions_db.factory)
    recovered = await runtime.associate_question_input(
        second, identity, eligible=True, directed=True, config=config(), session_factory=questions_db.factory
    )
    assert recovered.resume is not None
    assert recovered.resume.message_id == second.event.message.id
    await store.bind_resume(
        row.question_ref,
        turn_id=queued.id,
        scope_id=questions_db.scope.id,
        session_id=questions_db.session.id,
        user_id="alice",
        platform_user_id="platform-alice",
        message_id=new.resume.message_id,
        source_revision=new.resume.source_revision,
        session_factory=questions_db.factory,
    )
    assert not await store.accept_answer(
        row.question_ref,
        user_id="alice",
        platform_user_id="platform-alice",
        message_id="too-late",
        answer="a different shade",
        session_factory=questions_db.factory,
    )


@pytest.mark.asyncio
async def test_replay_key_uses_actual_pixels_across_new_image_capabilities(questions_db, native_transport):
    from io import BytesIO

    from PIL import Image

    from plugins.llm_chat.image_inputs import image_inputs_scope
    from plugins.llm_chat.agent_context import agent_access_scope
    from plugins.llm_chat.questions.checkpoint import canonical_arguments_digest

    def pixels(color):
        stream = BytesIO()
        Image.new("RGB", (3, 3), color).save(stream, format="PNG")
        return stream.getvalue()

    session = native_transport.session(message="real-image-answer", content="Use this source instead.")
    original, replacement = pixels("blue"), pixels("red")
    hashes = []
    refs = []
    for index, data in enumerate((original, original, replacement)):
        inputs = ImageInputs()
        inputs.bind_session(session)
        with image_inputs_scope(inputs), agent_access_scope(questions_db.access):
            ref = inputs.register_bytes(
                session,
                source="direct",
                key=("actual-image", index),
                data=data,
                no_save=True,
                source_message_id=session.event.message.id,
            )
            refs.append(ref)
            hashes.append(
                await canonical_arguments_digest(
                    session, "edit_image", {"prompt": "same edit", "source_image_ref": ref}
                )
            )
        await inputs.aclose()
    assert len(set(refs)) == 3
    assert hashes[0] == hashes[1]
    assert hashes[2] != hashes[0]


@pytest.mark.asyncio
async def test_pre_ready_lookup_does_not_resolve_identity_or_touch_database(monkeypatch, native_transport):
    monkeypatch.setattr(store, "_INITIALIZED", False)

    def unavailable():
        raise AssertionError("A pre-Ready observer must not access the database")

    monkeypatch.setattr(runtime, "get_session", unavailable)
    assert not await runtime.has_pending_for_input(native_transport.session())
    await runtime.close_question_runtime()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("native_user", "identity_user", "eligible", "accepted"),
    [
        ("platform-alice", "alice", True, True),
        ("platform-bob", "alice", True, False),
        ("platform-alice", "bob", True, False),
        ("platform-alice", "alice", False, False),
    ],
)
async def test_question_quote_requires_original_respondent_and_preserves_only_own_answer(
    questions_db, native_transport, monkeypatch, native_user, identity_user, eligible, accepted
):
    task, row = await open_question(questions_db, options=[])
    payloads = install_provider(monkeypatch, [])
    own_answer = "I prefer the deep navy shade."
    inbound = native_transport.session(
        user=native_user,
        message="quoted-answer",
        content=(
            '<quote id="question-receipt"><author id="platform-alice"/>The quoted choice is sky.</quote>' + own_answer
        ),
    )
    result = await runtime.associate_question_input(
        inbound,
        ChatIdentity(identity_user, "Member", "member"),
        eligible=eligible,
        directed=False,
        config=config(),
        session_factory=questions_db.factory,
    )
    assert not result.consumed
    if accepted:
        assert result.resume is not None
        assert result.resume.question_ref == row.question_ref
        assert result.resume.task_ref == task.task_ref
        assert result.resume.original_work == questions_db.access.raw_user_text
        assert result.resume.answer == own_answer
        assert result.resume.user_id == "alice"
        assert result.resume.platform_user_id == "platform-alice"
    else:
        assert result.resume is None
    assert payloads == []
    assert native_transport.network.wire == []
    async with questions_db.factory() as db:
        saved = await db.get(PendingQuestion, row.id)
        assert saved.status == ("answered" if accepted else "open")
        assert saved.answer_text == (own_answer if accepted else "")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "content",
    [
        '<quote id="unrelated-receipt"/>I prefer the deep navy shade.',
        '<quote id="question-receipt"><author id="platform-alice"/>I prefer navy.</quote>',
    ],
)
async def test_unmatched_or_body_only_question_quote_never_falls_back_to_classification(
    questions_db, native_transport, monkeypatch, content
):
    _, row = await open_question(questions_db, options=[])
    payloads = install_provider(monkeypatch, [])
    result = await runtime.associate_question_input(
        native_transport.session(message="not-an-own-answer", content=content),
        ChatIdentity("alice", "Alice", "member"),
        eligible=True,
        directed=True,
        config=config(),
        session_factory=questions_db.factory,
    )
    assert not result.consumed
    assert result.resume is None
    assert payloads == []
    async with questions_db.factory() as db:
        saved = await db.get(PendingQuestion, row.id)
        assert saved.status == "open"
        assert not saved.answer_message_id


@pytest.mark.asyncio
async def test_native_question_markup_is_plain_text_not_unauthorized_media(questions_db, native_transport, monkeypatch):
    question = 'Choose a color: <at id="platform-bob"/><img src="https://private.invalid/image.png"/>'
    payloads = install_provider(
        monkeypatch, [response(calls=[tool_call("ask", {"question": question}, "plain-question")])]
    )
    session = native_transport.session(content=questions_db.access.raw_user_text)
    state, resolution = DeliveryState(), TurnResolution()
    async with native_tools() as dispatcher:
        register_ask_tool(dispatcher)
        await generate_chat_response(
            [{"role": "user", "content": questions_db.access.raw_user_text}],
            system="Ask once as plain text.",
            model="test-model",
            channel_id=session.channel.id,
            ctx=Contexts({ITEM_SESSION: session}),
            native_session=session,
            web_limits=WebAccessLimits(0, 0, 0),
            delivery_state=state,
            agent_access=questions_db.access,
            resolution=resolution,
        )
    assert len(payloads) == 1
    assert resolution.outcome == "waiting_input"
    wire = native_transport.network.wire[0]["content"]
    assert "<at " not in wire
    assert "<img " not in wire
    assert "&lt;at" in wire
    assert "&lt;img" in wire
    assert state.confirmed_media_deliveries == 0
    assert state.confirmed_text_deliveries == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("deleted", [False, True])
async def test_native_answer_mutation_before_fence_cannot_execute_stale_session(
    questions_db, native_transport, deleted
):
    from satori import Event, EventType, MessageObject
    from arclet.entari.event.base import MessageDeletedEvent, MessageUpdatedEvent

    from plugins.llm_chat.conversation_journal.runtime import observe_native_event

    _, row = await open_question(questions_db)
    incoming = native_transport.session(message="mutable-answer", content="navy")
    result = await runtime.associate_question_input(
        incoming,
        ChatIdentity("alice", "Alice", "member"),
        eligible=True,
        directed=True,
        config=config(),
        session_factory=questions_db.factory,
    )
    assert result.resume is not None
    origin = Event(
        EventType.MESSAGE_DELETED if deleted else EventType.MESSAGE_UPDATED,
        datetime.now().astimezone(),
        native_transport.account.self_info,
        channel=incoming.channel,
        user=incoming.user,
        message=MessageObject(id="mutable-answer", content="sky"),
    )
    event = (MessageDeletedEvent if deleted else MessageUpdatedEvent)(native_transport.account, origin)
    await observe_native_event(event, mutation="delete" if deleted else "update", session_factory=questions_db.factory)
    async with questions_db.factory() as db, db.begin():
        pending_turn = AgentTurn(session_id=questions_db.session.id, sequence=2, user_id="alice", user_name="Alice")
        db.add(pending_turn)
        await db.flush()
    # The latest journal version fences stale evidence even before the question observer runs.
    with pytest.raises(ValueError, match="edited or deleted"):
        await store.bind_resume(
            row.question_ref,
            turn_id=pending_turn.id,
            scope_id=questions_db.scope.id,
            session_id=questions_db.session.id,
            user_id="alice",
            platform_user_id="platform-alice",
            message_id=result.resume.message_id,
            source_revision=result.resume.source_revision,
            session_factory=questions_db.factory,
        )
    assert await runtime.invalidate_question_input(event, deleted=deleted, session_factory=questions_db.factory) == 1
    duplicate = await runtime.associate_question_input(
        incoming,
        ChatIdentity("alice", "Alice", "member"),
        eligible=True,
        directed=True,
        config=config(),
        session_factory=questions_db.factory,
    )
    assert duplicate.consumed
    assert duplicate.resume is None
    async with questions_db.factory() as db:
        saved = await db.get(PendingQuestion, row.id)
        assert saved.status == "open"
        assert not saved.answer_message_id


@pytest.mark.asyncio
async def test_background_result_refresh_is_exact_task_lineage_and_preserves_unknown(questions_db):
    from plugins.llm_chat.models import AgentEvent

    checkpoint = {
        "version": 1,
        "resources": [],
        "effects": [
            {
                "execution_ref": "exact-background",
                "tool": "tag_image",
                "status": "pending",
                "effect": "none",
                "result": {},
            },
            {
                "execution_ref": "unknown-image",
                "tool": "generate_image",
                "status": "failed",
                "effect": "unknown",
                "result": {},
            },
            {"execution_ref": "other-task", "tool": "tag_image", "status": "pending", "effect": "none", "result": {}},
        ],
    }
    _, row = await open_question(questions_db, checkpoint=checkpoint)
    async with questions_db.factory() as db, db.begin():
        other = AgentTurn(session_id=questions_db.session.id, sequence=2, user_id="alice", user_name="Alice")
        db.add(other)
        await db.flush()
        for turn_id, sequence, ref, status, effect in (
            (questions_db.turn.id, 1, "exact-background", "succeeded", "confirmed"),
            (questions_db.turn.id, 2, "unknown-image", "failed", "none"),
            (other.id, 1, "other-task", "succeeded", "confirmed"),
        ):
            db.add(
                AgentEvent(
                    turn_id=turn_id,
                    sequence=sequence,
                    event_type="tool_result",
                    execution_ref=ref,
                    tool_name="tag_image",
                    status=status,
                    effect=effect,
                    payload_json=json.dumps(
                        {
                            "context_result": {"status": status, "resource_ref": "resource-stable"},
                            "audit_result": {"api_key": "must-never-resume"},
                        }
                    ),
                )
            )
    assert await store.accept_answer(
        row.question_ref,
        user_id="alice",
        platform_user_id="platform-alice",
        message_id="background-answer",
        answer="navy",
        session_factory=questions_db.factory,
    )
    task, _ = await store.load_resume(
        row.question_ref, message_id="background-answer", session_factory=questions_db.factory
    )
    effects = {item["execution_ref"]: item for item in json.loads(task.checkpoint_json)["effects"]}
    assert effects["exact-background"]["status"] == "succeeded"
    assert effects["unknown-image"]["effect"] == "unknown"
    assert effects["other-task"]["status"] == "pending"
    assert "must-never-resume" not in task.checkpoint_json


@pytest.mark.asyncio
async def test_multiple_questions_retain_original_and_prior_genuine_answers(questions_db):
    task, first = await open_question(questions_db)
    assert await store.accept_answer(
        first.question_ref,
        user_id="alice",
        platform_user_id="platform-alice",
        message_id="shade-answer",
        answer="navy",
        session_factory=questions_db.factory,
    )
    async with questions_db.factory() as db, db.begin():
        fresh = AgentTurn(session_id=questions_db.session.id, sequence=2, user_id="alice", user_name="Alice")
        db.add(fresh)
        await db.flush()
    await store.bind_resume(
        first.question_ref,
        turn_id=fresh.id,
        scope_id=questions_db.scope.id,
        session_id=questions_db.session.id,
        user_id="alice",
        platform_user_id="platform-alice",
        message_id="shade-answer",
        source_revision="",
        session_factory=questions_db.factory,
    )
    access = replace(
        questions_db.access,
        turn_id=fresh.id,
        task_ref=task.task_ref,
        authorized_work=questions_db.access.raw_user_text + "\n\nnavy",
    )
    _, second, created = await intent(questions_db, access=access, text_value="Which shape?")
    assert created
    await store.transition(second.question_ref, ("intent",), "sending", session_factory=questions_db.factory)
    await store.transition(
        second.question_ref, ("sending",), "open", receipts=["shape-receipt"], session_factory=questions_db.factory
    )
    await store.finish_resume(first.question_ref, "waiting_input", session_factory=questions_db.factory)
    assert await store.accept_answer(
        second.question_ref,
        user_id="alice",
        platform_user_id="platform-alice",
        message_id="shape-answer",
        answer="round",
        session_factory=questions_db.factory,
    )
    resumed = await runtime._resume(second.question_ref, "shape-answer", questions_db.factory)
    assert resumed.original_work == questions_db.access.raw_user_text
    assert "navy" in resumed.authorized_work
    assert resumed.answer == "round"


@pytest.mark.asyncio
async def test_native_late_question_quote_is_consumed_without_new_model(questions_db, native_transport, monkeypatch):
    await open_question(questions_db)
    await store.expire_questions(
        scope_id=questions_db.scope.id, now=datetime.utcnow() + timedelta(days=2), session_factory=questions_db.factory
    )
    late = native_transport.session(message="late-quoted-answer", content='<quote id="question-receipt"/>navy')

    async def forbidden_model(*_args, **_kwargs):
        raise AssertionError("A late question answer must never start classification or task generation")

    monkeypatch.setattr(runtime, "strict_completion", forbidden_model)
    assert await runtime.has_pending_for_input(late)
    result = await runtime.associate_question_input(
        late,
        ChatIdentity("alice", "Alice", "member"),
        eligible=True,
        directed=True,
        config=config(),
        session_factory=questions_db.factory,
    )
    assert result.consumed
    assert result.resume is None


@pytest.mark.asyncio
async def test_cancel_isolated_drains_only_target_scope_without_starting_dialogue():
    from plugins.llm_chat.companion.dialogue_manager import DialogueManager

    async def unexpected_dialogue(_batch):
        raise AssertionError("Cancelling questions must not start ordinary dialogue or a model")

    manager = DialogueManager(config(), unexpected_dialogue)
    first_entered, second_registered, other_entered = asyncio.Event(), asyncio.Event(), asyncio.Event()
    ordinary_entered, release = asyncio.Event(), asyncio.Event()
    queued_started = False

    async def first():
        first_entered.set()
        await release.wait()

    async def queued_runner():
        nonlocal queued_started
        queued_started = True

    async def queued():
        second_registered.set()
        return await manager.run_isolated(11, queued_runner)

    async def other():
        other_entered.set()
        await release.wait()

    async def ordinary():
        ordinary_entered.set()
        await release.wait()

    first_task = asyncio.create_task(manager.run_isolated(11, first))
    await first_entered.wait()
    queued_task = asyncio.create_task(queued())
    other_task = asyncio.create_task(manager.run_isolated(22, other))
    ordinary_task = asyncio.create_task(ordinary())
    manager._tasks.add(ordinary_task)
    try:
        await second_registered.wait()
        await other_entered.wait()
        await ordinary_entered.wait()
        await manager.cancel_isolated(11)
        assert first_task.cancelled()
        assert queued_task.cancelled()
        assert not queued_started
        assert 11 not in manager._isolated_tasks
        assert 11 not in manager._isolated
        assert not other_task.done()
        assert not other_task.cancelling()
        assert not ordinary_task.done()
        assert not ordinary_task.cancelling()
        assert not manager._started
        assert manager._loop is None
        await manager.cancel_isolated(999)
    finally:
        release.set()
        await asyncio.gather(first_task, queued_task, other_task, ordinary_task, return_exceptions=True)
        manager._tasks.discard(ordinary_task)
        await manager.aclose()


@pytest.mark.asyncio
async def test_cancel_isolated_from_inherited_resume_does_not_wait_on_own_ancestor():
    from plugins.llm_chat.companion.dialogue_manager import DialogueManager

    async def unexpected_dialogue(_batch):
        raise AssertionError("A question cancellation must not admit another model invocation")

    manager = DialogueManager(config(), unexpected_dialogue)
    entered, queued_registered, allow_cancel = asyncio.Event(), asyncio.Event(), asyncio.Event()
    queued_started = False

    async def runner():
        entered.set()
        await allow_cancel.wait()
        # Native tools execute in descendant tasks inheriting the owning resume scope.
        child = asyncio.create_task(manager.cancel_isolated(11))
        await asyncio.wait_for(child, timeout=2)
        assert not asyncio.current_task().cancelling()
        return "owner-remains-live"

    async def queued_runner():
        nonlocal queued_started
        queued_started = True

    async def queued():
        queued_registered.set()
        return await manager.run_isolated(11, queued_runner)

    owner = asyncio.create_task(manager.run_isolated(11, runner))
    await entered.wait()
    follower = asyncio.create_task(queued())
    try:
        await queued_registered.wait()
        allow_cancel.set()
        assert await asyncio.wait_for(owner, timeout=3) == "owner-remains-live"
        assert follower.cancelled()
        assert not queued_started
        assert 11 not in manager._isolated_tasks
        assert 11 not in manager._isolated
    finally:
        allow_cancel.set()
        await asyncio.gather(owner, follower, return_exceptions=True)
        await manager.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", ["manual_rollover", "webui_rollover"])
async def test_carried_manual_rollover_survives_sealed_reminder_session(questions_db, reason):
    _, question = await open_question(questions_db)
    async with questions_db.factory() as db, db.begin():
        old = await db.get(ContextSession, questions_db.session.id)
        old.status, old.close_reason = "closed", reason
        db.add(
            ContextSession(
                scope_id=questions_db.scope.id,
                sequence=2,
                status="sealed",
                purpose="reminder",
                reminder_task_ref="separate-reminder",
                close_reason="hard_reset",
            )
        )
        fresh_session = ContextSession(
            scope_id=questions_db.scope.id, sequence=3, purpose="chat", persona_hash=questions_db.session.persona_hash
        )
        db.add(fresh_session)
        await db.flush()
        fresh_turn = AgentTurn(session_id=fresh_session.id, sequence=1, user_id="alice", user_name="Alice")
        db.add(fresh_turn)
        await db.flush()
    assert await store.accept_answer(
        question.question_ref,
        user_id="alice",
        platform_user_id="platform-alice",
        message_id="carried-answer",
        answer="navy",
        session_factory=questions_db.factory,
    )
    await store.bind_resume(
        question.question_ref,
        turn_id=fresh_turn.id,
        scope_id=questions_db.scope.id,
        session_id=fresh_session.id,
        user_id="alice",
        platform_user_id="platform-alice",
        message_id="carried-answer",
        source_revision="",
        session_factory=questions_db.factory,
    )
    async with questions_db.factory() as db:
        saved = await db.get(PendingQuestion, question.id)
        assert saved.status == "resuming"
        assert saved.resume_turn_id == fresh_turn.id


@pytest.mark.asyncio
async def test_rejected_persona_question_never_revives_after_persona_revert(questions_db):
    _, question = await open_question(questions_db)
    async with questions_db.factory() as db, db.begin():
        selection = await db.get(ScopePersonaSelection, questions_db.scope.id)
        selection.persona_key = "beta"
    assert not await store.accept_answer(
        question.question_ref,
        user_id="alice",
        platform_user_id="platform-alice",
        message_id="rejected-persona-answer",
        answer="navy",
        session_factory=questions_db.factory,
    )
    async with questions_db.factory() as db, db.begin():
        selection = await db.get(ScopePersonaSelection, questions_db.scope.id)
        selection.persona_key = "alpha"
    assert not await store.accept_answer(
        question.question_ref,
        user_id="alice",
        platform_user_id="platform-alice",
        message_id="stale-after-revert",
        answer="navy",
        session_factory=questions_db.factory,
    )
