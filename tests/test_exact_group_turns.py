"""Native quote, mutation, and explicit group admission regressions."""
from __future__ import annotations

import json
import asyncio
import base64
from io import BytesIO
from types import SimpleNamespace
from datetime import UTC, datetime, timedelta
from contextlib import asynccontextmanager

import pytest
import pytest_asyncio
from PIL import Image as PillowImage
from fastapi import FastAPI
from fastapi.testclient import TestClient
from satori import Event, EventType, MessageObject, User
from satori.const import Api
from satori.element import Text
from arclet.entari import Image, MessageChain, Quote
from arclet.entari.event.api import SendResponse
from arclet.entari.event.base import MessageDeletedEvent
from arclet.letoderea import BLOCK, Contexts
from native_chat_helpers import NOW, config, native_tools, scope

from plugins.llm_chat import channel_turns, session_manager, participation_admission
from plugins.llm_chat.agent_turn_setup import prepare_agent_turn
from plugins.llm_chat.chat_context import build_multimodal_user_content, register_message_image_inputs
from plugins.llm_chat.context_builder import build_baseline_fingerprint
from plugins.llm_chat.core.delivery import DeliveryState, llm_chat_delivery_scope
from plugins.llm_chat.core.user_turns import derive_speaker_id
from plugins.llm_chat.core.media_delivery import media_intent_scope
from plugins.llm_chat.core.personality import resolve_persona
from plugins.llm_chat.conversation_journal import runtime as journal, store
from plugins.llm_chat.delivery_audit import delivery_audit_scope
from plugins.llm_chat.group_delivery import group_delivery_scope
from plugins.llm_chat.identity import ChatIdentity
from plugins.llm_chat.image_inputs import ImageInputs, image_inputs_scope
from plugins.llm_chat.participation_admission import MemberAdmission
from plugins.llm_chat.prepared_media import prepared_media_scope
from plugins.llm_chat.reply_record import bind_bot_reply
from plugins.llm_chat.scope_policy_store import ScopePolicySnapshot
from plugins.llm_chat.steering import current_steering
from plugins.llm_chat.tools._delivery import send_with_delivery
from plugins.llm_chat.tools.edit_image import ImageEditToolContext, register_edit_image
from plugins.llm_chat.tools.send_msg import SendMsgToolContext, register_send_msg
from plugins.llm_chat.triggering import TriggerProbe, TriggerRuntime
from plugins.llm_chat.triggering import webui as trigger_webui
from plugins.llm_chat.triggering.config import TriggerRule, TriggerSettings

pytest_plugins = ["native_chat_helpers"]


def _deletion(session, message_id: str) -> MessageDeletedEvent:
    actor = User("other-administrator")
    return MessageDeletedEvent(session.account, Event(
        EventType.MESSAGE_DELETED, datetime.now(UTC) + timedelta(seconds=1), session.account.self_info,
        channel=session.channel, message=MessageObject(message_id, ""), user=actor, operator=actor,
    ))


@pytest.mark.asyncio
async def test_quoting_the_older_native_reply_uses_only_its_readable_prefix(chat_db, native_transport, monkeypatch):
    monkeypatch.setattr(store, "_READY", False)
    await store.initialize_journal_store(session_factory=chat_db.factory, now=NOW)
    native_scope = await scope(chat_db)
    settings = config()
    alice, bob = ChatIdentity("alice", "Alice", "alice_ref"), ChatIdentity("bob", "Bob", "bob_ref")

    async def prepare(source, text, identity=alice, admission=None):
        return await prepare_agent_turn(
            settings, source, identity, model_name="test-model", model_text=text, raw_user_text=text,
            image_inputs=ImageInputs(), content=text, current_content=None, forwarded_messages=[],
            mentioned_participants=[], warn=pytest.fail, tool_schemas=(), member_admission=admission,
            reply_to={"speaker": "bot", "speaker_role": "assistant", "content": "", "content_status": "unavailable"}
            if admission is not None else None,
        )

    async def completed(source, question, *answers, identity=alice):
        prepared = await prepare(source, question, identity)
        async with _confirmed_replies(source, prepared.agent_events, chat_db.factory) as send:
            receipts = [await send(text) for text in answers]
        await prepared.lifecycle.finalize_agent_turn("completed")
        return receipts

    carol = ChatIdentity("carol", "Carol", "carol_ref")
    previous = native_transport.session(user="platform-carol", message="previous", content="Carol's earlier input")
    await completed(previous, "Carol's earlier input", "the public note to Carol", identity=carol)
    old = native_transport.session(message="old-input", content="question about an older blue painting")
    older_id, _ = await completed(old, "question about an older blue painting", "the older answer", "later split answer")
    recent = native_transport.session(message="recent-input", content="newer unrelated question")
    newest_id, = await completed(recent, "newer unrelated question", "newest answer must stay out")

    def reply(user, message, quote_id=older_id):
        markup = str(MessageChain([Quote(quote_id), Text("continue from this")]))
        return native_transport.session(user=user, message=message, content=markup)

    def admission_for(session, snapshot):
        return MemberAdmission(snapshot, True, session.quote.id)

    alice_reply = reply("platform-alice", "alice-reply")
    policy = ScopePolicySnapshot(native_scope.id, "followup", 0, "alpha")
    renamed = ChatIdentity("alice", "Alice Now", "alice_ref")
    alice_turn = await prepare(alice_reply, "continue from this", renamed, admission_for(alice_reply, policy))
    alice_payload = json.loads(alice_turn.chat_messages[-1]["content"])
    alice_history = alice_payload["quoted_history"]
    assert [(item["speaker"], item["content"]) for item in alice_history] == [
        ("bot", "the public note to Carol"),
        ("Alice", "question about an older blue painting"),
        ("bot", "the older answer"),
    ]
    assert alice_history[0]["addressed_to"] == {
        "speaker": "Carol", "speaker_id": derive_speaker_id(native_scope.scope_ref, "carol"), "same_speaker": False,
    }
    assert alice_history[1]["speaker_id"] == alice_payload["speaker_id"]
    assert alice_payload["reply_to"]["addressed_to"] == alice_history[2]["addressed_to"] == {
        "speaker": "Alice", "speaker_id": alice_payload["speaker_id"], "same_speaker": True,
    }
    assert alice_turn.agent_access.context_read_grants == ()
    await alice_turn.lifecycle.finalize_agent_turn("cancelled")

    bob_reply = reply("platform-bob", "bob-reply")
    from plugins.llm_chat import agent_turn_setup
    from plugins.llm_chat.core.channel_context import build_channel_context
    from plugins.llm_chat.persona.memory_context import MemoryContext

    async def background(_config, session, **kwargs):
        return build_channel_context([{"cursor": "anchor", "content": "today's channel note"}], requested_messages=1)

    async def memory(_config, member_id, *_args, **_kwargs):
        return MemoryContext({}, [], [f"personal fact for {member_id}"])

    monkeypatch.setattr(agent_turn_setup, "read_channel_context", background)
    monkeypatch.setattr(agent_turn_setup, "load_memory_context", memory)
    bob_turn = await prepare(bob_reply, "continue from this", bob, admission_for(bob_reply, policy))
    bob_payload = json.loads(bob_turn.chat_messages[-1]["content"])
    assert bob_payload["speaker"] == "Bob"
    assert bob_payload["recent_channel_context"]["messages"][0]["content"] == "today's channel note"
    assert "personal fact for bob" in bob_turn.system
    assert "personal fact for alice" not in bob_turn.system
    assert bob_turn.agent_access.context_read_grants == ()
    assert [item["content"] for item in bob_payload["quoted_history"]] == ["the public note to Carol", "the older answer"]
    addressed_to = {"speaker": "Alice", "speaker_id": alice_payload["speaker_id"], "same_speaker": False}
    assert bob_payload["reply_to"]["addressed_to"] == bob_payload["quoted_history"][-1]["addressed_to"] == addressed_to
    durable = next(event for event in bob_turn.agent_events.events if event.event_type == "user_input")
    assert json.loads(durable.payload["content"])["reply_to"]["addressed_to"] == addressed_to
    await bob_turn.lifecycle.finalize_agent_turn("cancelled")

    await journal.observe_native_event(_deletion(old, older_id), mutation="delete", session_factory=chat_db.factory)
    after_delete = reply("platform-alice", "after-delete")
    missing = await prepare(after_delete, "continue from this", alice, admission_for(after_delete, policy))
    missing_payload = json.loads(missing.chat_messages[-1]["content"])
    assert "quoted_history" not in missing_payload
    assert "addressed_to" not in missing_payload["reply_to"]
    assert len(missing.chat_messages) == 1
    await missing.lifecycle.finalize_agent_turn("cancelled")

    await session_manager.seal_scope_sessions(native_scope.id)
    after_reset = reply("platform-alice", "after-reset", newest_id)
    sealed = await prepare(after_reset, "continue from this", alice, admission_for(after_reset, policy))
    sealed_payload = json.loads(sealed.chat_messages[-1]["content"])
    assert "quoted_history" not in sealed_payload
    assert "addressed_to" not in sealed_payload["reply_to"]
    await sealed.lifecycle.finalize_agent_turn("cancelled")


@asynccontextmanager
async def _confirmed_replies(session, recorder, factory, *, attachment_root=None):
    with delivery_audit_scope(session, pytest.fail, attachment_root=attachment_root) as audit:
        audit.bind(recorder)

        async def send(text):
            receipts = await session.send(text)
            await journal.observe_receipts(
                SendResponse(session.account, session.channel.id, MessageChain(text), receipts, session),
                session_factory=factory,
            )
            return receipts[0].id

        yield send
        await audit.drain()


@pytest.mark.parametrize("case", ["ready", "withdrawn", "sealed", "other_channel", "wrong_gateway_channel"])
async def test_sparse_bot_receipt_quote_edits_only_the_exact_live_image(
    case, chat_db, native_transport, monkeypatch, tmp_path,
):
    monkeypatch.setattr(store, "_READY", False)
    await store.initialize_journal_store(session_factory=chat_db.factory, now=NOW)
    account = native_transport.account
    session = native_transport.session(channel="42", message="origin", content="A picture request")
    native_scope = await session_manager.get_or_create_scope(session_manager.scope_identity(session))
    settings = config()
    persona = resolve_persona(settings.persona)
    persona_hash = build_baseline_fingerprint(
        model_name="test-model", persona=persona.baseline_text, tool_schemas=(),
    ).persona_hash
    alice = ChatIdentity("alice", "Alice", "alice_ref")
    pixel_data = base64.b64decode(
        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+/p9sAAAAASUVORK5CYII=",
    )
    image = Image.of(raw=pixel_data)
    unrelated = Image.of(url="https://images.example/not-the-reply.png")
    read_calls = []
    call_api = account.protocol.call_api

    async def gateway(action, params, **kwargs):
        if action == Api.MESSAGE_CREATE:
            receipts = await call_api(action, params)
            if len(native_transport.network.wire) == 1:
                return [{"id": "701", "content": ""}]
            return receipts
        if action == "internal/get_msg":
            read_calls.append(action)
            assert params["message_id"] == 701
            return {"message_id": 701, "message_type": "group", "group_id": 84 if case == "wrong_gateway_channel" else 42}
        if action == Api.MESSAGE_GET:
            read_calls.append(action)
            assert params == {"message_id": "701", "channel_id": "42"}
            return MessageObject.from_elements(
                "701", [image, Quote("older", content=[unrelated])],
                channel=session.channel, user=account.self_info.user,
            ).dump()
        return await call_api(action, params, **kwargs)

    async def prepare(source, identity, inputs, text, *, current_content=None, reply_to=None, admission=None):
        return await prepare_agent_turn(
            settings, source, identity, model_name="test-model", model_text=text, raw_user_text=text,
            image_inputs=inputs, content=text, current_content=current_content, forwarded_messages=[],
            mentioned_participants=[], warn=pytest.fail, tool_schemas=(), member_admission=admission, reply_to=reply_to,
        )

    monkeypatch.setattr(account.protocol, "call_api", gateway)
    original = await prepare(session, alice, ImageInputs(), "A picture request")
    async with _confirmed_replies(session, original.agent_events, chat_db.factory, attachment_root=tmp_path) as send:
        quoted_id = await send(MessageChain([image]))
    await original.lifecycle.finalize_agent_turn("completed")
    if case == "withdrawn":
        await journal.observe_native_event(_deletion(session, quoted_id), mutation="delete", session_factory=chat_db.factory)
    if case == "sealed":
        await session_manager.seal_scope_sessions(native_scope.id)
    text = "你把图里错位的舌头修一下"
    member = native_transport.session(
        channel="84" if case == "other_channel" else "42", user="platform-bob", message="reply",
        content=str(MessageChain([Quote(quoted_id, content=[unrelated]), Text(text)])),
    )
    identity = ChatIdentity("bob", "Bob", "bob_ref")
    reply, body = await bind_bot_reply(
        member, native_scope.id, quoted_id, persona_hash=persona_hash,
        warn=pytest.fail if case == "ready" else lambda _: None,
    )
    inputs = ImageInputs(attachment_root=tmp_path)
    try:
        with image_inputs_scope(inputs):
            register_message_image_inputs(member, inputs, reply_to=reply, quoted_body=body)
            current_content, _ = await build_multimodal_user_content(
                settings, member, "Bob", text, pytest.fail, reply_to=reply,
            )
            if case != "ready":
                assert "input_images" not in json.loads(current_content)
                assert read_calls == (["internal/get_msg"] if case == "wrong_gateway_channel" else [])
                return

            admission = MemberAdmission(ScopePolicySnapshot(native_scope.id, "followup", 0, "alpha"), True, quoted_id)
            turn = await prepare(
                member, identity, inputs, text, current_content=current_content, reply_to=reply, admission=admission,
            )
            content = turn.chat_messages[-1]["content"]
            assert isinstance(content, list)
            payload = json.loads(content[0]["text"])
            assert "A picture request" not in json.dumps(payload)
            (quoted_image,) = payload["reply_to"]["images"]
            assert quoted_image["observation"] == "pixels"
            assert payload["reply_to"]["addressed_to"] == {
                "speaker": "Alice", "speaker_id": derive_speaker_id(native_scope.scope_ref, "alice"),
                "same_speaker": False,
            }
            assert turn.media_intent.requires_source_edit
            assert read_calls == ["internal/get_msg", Api.MESSAGE_GET]

            with BytesIO() as output:
                PillowImage.new("RGB", (2, 2), "blue").save(output, "PNG")
                edited_data = output.getvalue()

            async def provider(**params):
                assert params["image"] == [pixel_data]

                encoded = base64.b64encode(edited_data).decode("ascii")
                return SimpleNamespace(data=[SimpleNamespace(b64_json=encoded)])

            async def no_mention(*_args):
                pytest.fail("Editing the reply should not resolve a mention")

            state = DeliveryState()
            async with native_tools() as dispatcher, prepared_media_scope():
                edit = register_edit_image(dispatcher, ImageEditToolContext(
                    lambda _: SimpleNamespace(name="image", api_key="test", base_url="https://images.example", extra={}),
                    provider, pytest.fail, 2.0, "auto", "png", 90,
                ))
                send = register_send_msg(dispatcher, SendMsgToolContext(no_mention))
                with group_delivery_scope(member), llm_chat_delivery_scope(state), media_intent_scope(turn.media_intent):
                    edited = await edit.callable_target(member, text, quoted_image["image_ref"])
                    await send.callable_target(member, [{"type": "media", "media_ref": edited["media_ref"]}])
            assert state.confirmed_media_deliveries == 1
            sent = MessageObject("edited", native_transport.network.wire[-1]["content"])
            (outgoing_image,) = (element for element in sent.message if isinstance(element, Image))
            assert base64.b64decode(outgoing_image.src.partition(",")[2]) == edited_data

            await turn.lifecycle.finalize_agent_turn("completed")
    finally:
        await inputs.aclose()


@pytest_asyncio.fixture
async def participant_runtime():
    yield
    await channel_turns.cancel_active_participant_turns()


@pytest.mark.asyncio
@pytest.mark.parametrize("withdraw_queued", [True, False])
async def test_administrator_recall_cancels_only_that_native_input(
    native_transport, participant_runtime, monkeypatch, withdraw_queued,
):
    entered, waiting, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
    calls = []
    policy = ScopePolicySnapshot(9, "directed", 0, "alpha")
    root = native_transport.session(message="root")
    queued = native_transport.session(message="queued")
    other = native_transport.session(message="other")
    recalled = queued if withdraw_queued else root
    foreign = native_transport.session(channel="different-group", message=recalled.event.message.id)

    async def current(session, _admission):
        if session is queued:
            waiting.set()
        return True

    monkeypatch.setattr(participation_admission, "admission_current", current)

    @channel_turns.steer_participant_turn
    async def run(session, _ctx):
        message_id = session.event.message.id
        calls.append((session.channel.id, message_id))
        assert current_steering().seal_input()
        if session is root:
            entered.set()
            await release.wait()  # Stand in for a suspended model request.
        with group_delivery_scope(session):
            await send_with_delivery(session, f"reply to {message_id}", None)
        return BLOCK

    def launch(session):
        return asyncio.create_task(run(session, Contexts({"$llm_chat_member_admission": MemberAdmission(policy, True)})))

    root_task = launch(root)
    await asyncio.wait_for(entered.wait(), 2)
    queued_task, other_task = launch(queued), launch(other)
    await asyncio.wait_for(waiting.wait(), 2)
    foreign_task = launch(foreign)
    channel_turns.revoke_source_message(_deletion(recalled, recalled.event.message.id))
    revoked = queued_task if withdraw_queued else root_task
    assert await asyncio.wait_for(revoked, 2) is BLOCK
    release.set()
    await asyncio.wait_for(asyncio.gather(root_task, queued_task, other_task, foreign_task), 2)

    same_group = [message for channel, message in calls if channel == root.channel.id]
    assert same_group == (["root", "other"] if withdraw_queued else ["root", "queued", "other"])
    sent = {(request["channel_id"], request["content"]) for request in native_transport.network.wire}
    assert not any(channel == root.channel.id and f"reply to {recalled.event.message.id}" in text for channel, text in sent)
    assert any(channel == foreign.channel.id and f"reply to {recalled.event.message.id}" in text for channel, text in sent)
    assert any(channel == root.channel.id and "reply to other" in text for channel, text in sent)


def test_trigger_preview_uses_live_priority_and_never_reserves_cooldown(monkeypatch):
    clock = [100.0]
    runtime = TriggerRuntime(lambda: clock[0])
    settings = TriggerSettings(rules=[
        TriggerRule(name="lower", channel_ids=["group"], keywords=["paint"], cooldown_seconds=0),
        TriggerRule(name="higher", platform="onebot", account_ids=["bot"], channel_ids=["group"], guild_ids=["guild"],
                    keywords=["paint"], pattern=r"paint\s+\d+", roles=["native:artist"], priority=10,
                    trusted_bot_ids=["known-bot"], cooldown_seconds=10),
    ])
    probe = TriggerProbe(platform="onebot", account_id="bot", channel_id="group", guild_id="guild", user_id="member",
                         text="paint 4", is_bot=False, platform_roles=["artist"])
    monkeypatch.setattr(trigger_webui, "trigger_runtime", runtime)
    app = FastAPI()
    app.include_router(trigger_webui.create_trigger_router(lambda: settings, auth_dependency=lambda: None))
    with TestClient(app) as client:
        def preview(sample):
            return client.post("/api/llm-chat/triggers/dry-run", json=sample.model_dump()).json()

        assert preview(probe)["rule"] == "higher"
        assert preview(probe)["status"] == "matched"
        assert runtime.evaluate(settings, probe, dry_run=False).status == "matched"
        assert preview(probe)["status"] == "cooldown"
        assert preview(probe)["retry_after_seconds"] == 10
        assert preview(probe.model_copy(update={"user_id": "another-member"}))["status"] == "matched"
        assert preview(probe.model_copy(update={"guild_id": "other"}))["rule"] == "lower"
        assert preview(probe.model_copy(update={"user_id": "unknown-bot", "is_bot": True}))["status"] == "unmatched"
        clock[0] += 10
        assert preview(probe.model_copy(update={"user_id": "known-bot", "is_bot": True}))["rule"] == "higher"
        assert runtime.evaluate(settings, probe, dry_run=False).status == "matched"
