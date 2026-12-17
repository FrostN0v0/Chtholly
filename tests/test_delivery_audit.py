"""Confirmed output audit at the real Entari message_create/SendResponse boundary."""

from __future__ import annotations

import json
from types import SimpleNamespace
import base64
import asyncio
from pathlib import Path
from datetime import datetime, timezone, timedelta
from contextlib import asynccontextmanager
from dataclasses import asdict

import pytest
from sqlalchemy import select
from satori import (
    At,
    File,
    Link,
    Text,
    User,
    Audio,
    Event,
    Image,
    Login,
    Quote,
    Video,
    Author,
    Channel,
    Message,
    EventType,
    ChannelType,
)
from satori.const import Api
from satori.model import MessageObject
from arclet.entari import Session, MessageChain, MessageCreatedEvent
from satori.client import Account, ApiInfo
from satori.element import Custom
from arclet.entari.config import EntariConfig
from arclet.entari.session import COMPONENTS, EntariProtocol
from arclet.entari.event.api import SendResponse

if not hasattr(EntariConfig, "instance"):
    setattr(
        EntariConfig, "instance", EntariConfig.load(Path(__file__).resolve().parents[1] / "entari.full.example.yml")
    )

from plugins.llm_chat import delivery_audit, context_builder, session_manager, session_inspection
from plugins.llm_chat.models import AgentTurn, AgentEvent
from plugins.llm_chat.core.tool_trace import llm_chat_tool_execution_scope
from plugins.llm_chat.core.agent_trace import AgentTurnRecorder
from plugins.llm_chat.agent_attachments import store_agent_attachment, resolve_agent_attachment
from plugins.llm_chat.session_manager import ScopeIdentity
from plugins.llm_chat.conversation_journal import store as journal_store, runtime as journal_runtime
from plugins.llm_chat.conversation_journal.models import JournalMessageVersion
from plugins.llm_chat.conversation_journal.projection import project as project_journal_message
from plugins.llm_chat.core.delivery import DeliveryState, llm_chat_delivery_scope
from plugins.llm_chat.core.image_origin import MAX_ORIGIN_PROMPT, image_origin
from plugins.llm_chat.prepared_media import prepare_media, prepared_media_scope
from plugins.llm_chat.tools.generate_image import ImageGenerationToolContext, register_generate_image
from plugins.llm_chat.tools.prepare_external_media import ExternalImageToolContext, register_prepare_external_media
from plugins.llm_chat.tools.send_msg import SendMsgToolContext, register_send_msg

pytest_plugins = ["native_chat_helpers"]

_PNG = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+/p9sAAAAASUVORK5CYII=")


def _session(account, message_id="incoming-1", channel="group-1", user="actor-1"):
    origin = Event(
        EventType.MESSAGE_CREATED,
        datetime.now(),
        account.self_info,
        channel=Channel(channel, ChannelType.TEXT),
        user=User(user, name="Alice"),
        message=MessageObject(message_id, "render this"),
    )
    return Session(account, MessageCreatedEvent(account, origin))


@pytest.fixture
async def transport(monkeypatch):
    login = Login(sn=0, platform="onebot", adapter="onebot", user=User("audit-bot"))
    account = Account(login, ApiInfo(), [], EntariProtocol)
    state = SimpleNamespace(outcome="success", wire=[], gate=None, entered=asyncio.Event(), receipt_body=str)

    async def call_api(action, params):
        if action == Api.CHANNEL_GET:
            return {"id": params["channel_id"], "type": ChannelType.TEXT.value}
        assert action == Api.MESSAGE_CREATE
        state.wire.append(params)
        state.entered.set()
        if state.gate is not None:
            await state.gate.wait()
        if state.outcome == "failed":
            raise RuntimeError("transport refused message")
        if state.outcome == "empty":
            return []
        return [{"id": f"sent-{len(state.wire)}", "content": state.receipt_body(params["content"])}]

    monkeypatch.setattr(account.protocol, "call_api", call_api)
    dispose = delivery_audit.install_delivery_audit()
    try:
        yield SimpleNamespace(account=account, session=_session(account), state=state)
    finally:
        await dispose()
        await account.protocol.session.close()


def _deliveries(recorder):
    return [event for event in recorder.events if event.event_type == "message_delivery"]


def _event_rows(recorder, turn_id=1):
    rows = []
    for event in recorder.events:
        values = asdict(event)
        values["payload_json"] = json.dumps(values.pop("payload"))
        rows.append(AgentEvent(turn_id=turn_id, event_ref=f"event-{turn_id}-{event.sequence}", **values))
    return rows


def _forwarded_tree(message):
    for child in message["forwarded_messages"]:
        yield child
        yield from _forwarded_tree(child)


@pytest.mark.asyncio
async def test_rendered_png_and_text_keep_actual_receipt_time_and_private_bytes(transport, tmp_path, monkeypatch):
    clock = [1.0]
    origin = datetime(2026, 9, 10)

    class ReceiptClock:
        @staticmethod
        def utcnow():
            return origin + timedelta(seconds=clock[0])

    monkeypatch.setattr(delivery_audit, "datetime", ReceiptClock)
    monkeypatch.setattr(delivery_audit, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    stored = []

    async def sink(events):
        clock[0] += 60  # Persistence must not inflate this receipt's duration.
        stored.extend(events)

    async def render(_attrs, _children, _session):
        return MessageChain([Image.of(raw=_PNG), Text("rendered caption")])

    monkeypatch.setitem(COMPONENTS, "component:audit-renderer", render)
    recorder = AgentTurnRecorder(sink=sink)
    warnings = []
    with delivery_audit.delivery_audit_scope(transport.session, warnings.append, attachment_root=tmp_path) as audit:
        audit.bind(recorder)
        clock[0] = 6.0
        with llm_chat_tool_execution_scope("send_msg-execution"):
            result = await transport.session.send(MessageChain([Custom("audit-renderer")]))
        await audit.drain()
        first = _deliveries(recorder)[0]
        assert result[0].id == "sent-1"
        assert first in stored
        assert first.created_at == origin + timedelta(seconds=6)
        assert first.duration_ms == 5000
        assert first.payload["confirmed_at"] == first.created_at.replace(tzinfo=timezone.utc).isoformat()
        attachment = first.payload["attachments"][0]
        path = resolve_agent_attachment(attachment["attachment_ref"], attachment["mime"], root=tmp_path)
        assert path.read_bytes() == _PNG
        assert path.name.startswith("output_")
        assert attachment["mime"] == "image/png"
        assert first.execution_ref == "send_msg-execution"
        assert first.payload["content"] == "[图片 1]rendered caption"
        assert "<img" in transport.state.wire[0]["content"]
        clock[0] = 70.0
        await transport.session.send(MessageChain([Text("final outgoing reply")]))
        await audit.drain()
    first, final = _deliveries(recorder)
    assert final.execution_ref == ""
    assert final.payload["content"] == "final outgoing reply"
    assert final.duration_ms == 69000
    assert all(event.status == event.effect == "confirmed" for event in (first, final))
    assert all(not event.model_visible for event in recorder.events)
    assert "data:image" not in json.dumps([event.payload for event in stored])
    assert str(tmp_path) not in json.dumps([event.payload for event in stored])
    assert warnings == []
    # Exercise the real context projection with the actual captured private events.
    rows = []
    for event in recorder.events:
        values = asdict(event)
        values["payload_json"] = json.dumps(values.pop("payload"))
        rows.append(AgentEvent(turn_id=1, event_ref=f"event-{event.sequence}", **values))
    assert (
        context_builder._turn_messages(AgentTurn(id=1), rows, speaker_id="m_test", inline_chars=4000, validators={})
        == []
    )


@pytest.mark.asyncio
async def test_prebind_receipts_and_failed_or_empty_sends_preserve_only_confirmed_prefix(transport, tmp_path):
    recorder = AgentTurnRecorder()
    with delivery_audit.delivery_audit_scope(transport.session, lambda _: None, attachment_root=tmp_path) as audit:
        await transport.session.send(MessageChain([Image.of(raw=_PNG)]))
        await audit.drain()
        initial_time = audit.recorder.events[0].created_at
        audit.bind(recorder)
        await transport.session.send(MessageChain([Text("confirmed prefix")]))
        transport.state.outcome = "failed"
        with pytest.raises(RuntimeError, match="transport refused"):
            await transport.session.send(MessageChain([Text("not delivered")]))
        transport.state.outcome = "empty"
        assert await transport.session.send(MessageChain([Text("also not delivered")])) == []
        await audit.drain()
    assert [event.event_type for event in recorder.events] == ["turn_timing", "message_delivery", "message_delivery"]
    assert _deliveries(recorder)[0].created_at == initial_time
    assert _deliveries(recorder)[1].payload["content"] == "confirmed prefix"
    assert len(list(tmp_path.iterdir())) == 1


@pytest.mark.asyncio
async def test_cancel_before_transport_confirmation_records_no_delivery(transport, tmp_path):
    recorder = AgentTurnRecorder()
    transport.state.gate = asyncio.Event()
    with delivery_audit.delivery_audit_scope(transport.session, lambda _: None, attachment_root=tmp_path) as audit:
        audit.bind(recorder)
        sending = asyncio.create_task(transport.session.send(MessageChain([Image.of(raw=_PNG)])))
        await transport.state.entered.wait()
        sending.cancel()
        with pytest.raises(asyncio.CancelledError):
            await sending
        await audit.drain()
    assert _deliveries(recorder) == []
    assert list(tmp_path.iterdir()) == []


@pytest.mark.asyncio
async def test_generation_context_and_source_event_isolate_concurrent_sends(transport, tmp_path):
    first = transport.session
    second = _session(transport.account, message_id="incoming-2", user="actor-2")
    unrelated = _session(transport.account, message_id="unrelated")
    first_recorder, second_recorder = AgentTurnRecorder(), AgentTurnRecorder()
    barrier = asyncio.Event()

    async def send(session, recorder, text):
        with delivery_audit.delivery_audit_scope(session, lambda _: None, attachment_root=tmp_path) as audit:
            audit.bind(recorder)
            await barrier.wait()
            # Same channel/account alone is insufficient to attribute another handler's send.
            await unrelated.send(MessageChain([Text("unrelated outgoing")]))
            await session.send(MessageChain([Text(text)]))
            await audit.drain()
            return audit

    one = asyncio.create_task(send(first, first_recorder, "first user output"))
    two = asyncio.create_task(send(second, second_recorder, "second user output"))
    barrier.set()
    await asyncio.gather(one, two)
    assert [event.payload["content"] for event in _deliveries(first_recorder)] == ["first user output"]
    assert [event.payload["content"] for event in _deliveries(second_recorder)] == ["second user output"]
    assert delivery_audit.current_delivery_audit() is None
    # Entari reconstructed a different Session internally; the source event matched.
    assert len(transport.state.wire) == 4


@pytest.mark.asyncio
async def test_closed_inherited_generation_cannot_attach_late_child_sends(transport, tmp_path):
    recorder = AgentTurnRecorder()
    released = asyncio.Event()

    async def late_send():
        await released.wait()
        await transport.session.send(MessageChain([Text("after generation ended")]))

    with delivery_audit.delivery_audit_scope(transport.session, lambda _: None, attachment_root=tmp_path) as audit:
        audit.bind(recorder)
        task = asyncio.create_task(late_send())
    released.set()
    await task
    assert _deliveries(recorder) == []


@pytest.mark.asyncio
async def test_attachment_and_optional_sink_cancellation_do_not_fail_successful_send(transport, tmp_path, monkeypatch):
    warnings = []
    persisted = []
    cancelled = True

    async def sink(events):
        nonlocal cancelled
        if cancelled:
            cancelled = False
            raise asyncio.CancelledError
        persisted.extend(events)

    def storage_failure(*_args, **_kwargs):
        raise OSError("private storage unavailable")

    monkeypatch.setattr(delivery_audit, "store_agent_attachment", storage_failure)
    recorder = AgentTurnRecorder(sink=sink)
    with delivery_audit.delivery_audit_scope(transport.session, warnings.append, attachment_root=tmp_path) as audit:
        audit.bind(recorder)
        assert await transport.session.send(MessageChain([Image.of(raw=_PNG), Text("still delivered")]))
        await audit.drain()
        first = _deliveries(recorder)[0]
        assert first.payload["attachments"] == []
        assert first.payload["media"][0]["capture_status"] == "failed"
        assert first.payload["capture_status"] == "partial"
        assert await transport.session.send(MessageChain([Text("later confirmed")]))
        await audit.drain()
    assert [event.payload["content"] for event in persisted if event.event_type == "message_delivery"] == [
        "[图片 1]still delivered",
        "later confirmed",
    ]
    assert len(transport.state.wire) == 2
    assert warnings
    assert list(tmp_path.iterdir()) == []


@pytest.mark.asyncio
async def test_pending_audit_never_blocks_sender_or_swallows_generation_cancellation(transport, tmp_path):
    entered, released, returned = asyncio.Event(), asyncio.Event(), asyncio.Event()
    persisted = []

    async def sink(events):
        entered.set()
        await released.wait()
        persisted.extend(events)

    recorder = AgentTurnRecorder(sink=sink)

    async def generation():
        with delivery_audit.delivery_audit_scope(transport.session, lambda _: None, attachment_root=tmp_path) as audit:
            audit.bind(recorder)
            try:
                result = await transport.session.send(MessageChain([Image.of(raw=_PNG)]))
                assert result[0].id == "sent-1"
                returned.set()
                await asyncio.Event().wait()
                await transport.session.send(MessageChain([Text("must not send after cancellation")]))
            finally:
                await audit.drain()

    sending = asyncio.create_task(generation())
    try:
        # Receipt return must not depend on releasing the optional storage sink.
        await asyncio.wait_for(returned.wait(), timeout=2)
        await entered.wait()
        sending.cancel()
        released.set()
        with pytest.raises(asyncio.CancelledError):
            await sending
    finally:
        released.set()
        if not sending.done():
            sending.cancel()
        await asyncio.gather(sending, return_exceptions=True)
    delivery = _deliveries(recorder)[0]
    assert delivery in persisted
    assert delivery.status == delivery.effect == "confirmed"
    attachment = delivery.payload["attachments"][0]
    assert (
        resolve_agent_attachment(attachment["attachment_ref"], attachment["mime"], root=tmp_path).read_bytes() == _PNG
    )
    assert len(transport.state.wire) == 1


@pytest.mark.asyncio
async def test_projection_keeps_forward_order_and_never_labels_quote_images_as_sent(transport, tmp_path):
    recorder = AgentTurnRecorder()
    warnings = []
    payload = MessageChain(
        [
            Quote("quoted-id", content=[Image.of(raw=_PNG), Text("quoted content")]),
            Message(
                forward=True,
                content=[
                    Message(content=[Author("private-author-id", name="Bob"), Text("first child"), At("actor-1")]),
                    Message(
                        content=[
                            Text(
                                "second child https://example.org/docs "
                                "https://example.com/private?token=hidden internal:secret-reference"
                            ),
                            Text(
                                " https://example.org/p/ABCDEFGHIJKLMNOPQRSTUVWX "
                                "https://example.org/image.png?token=hidden "
                            ),
                            Link("https://example.org/guide"),
                            Image.of(raw=_PNG),
                        ]
                    ),
                ],
            ),
            Audio.of(url="file:///private/audio.wav"),
            File.of(url="https://example.com/private-file?token=hidden"),
            Video.of(url="internal:private-video"),
        ]
    )
    with delivery_audit.delivery_audit_scope(transport.session, warnings.append, attachment_root=tmp_path) as audit:
        audit.bind(recorder)
        await transport.session.send(payload)
        await audit.drain()
    assert warnings == []
    (event,) = _deliveries(recorder)
    message = event.payload["message"]
    assert event.payload["content"] == "[语音][文件][视频]"
    assert message["reply_to"]["content"] == "[引用图片未记录]quoted content"
    first, second = [child for child in _forwarded_tree(message) if child["content"]]
    assert (first["speaker"], first["role"], first["content"]) == ("Bob", "participant", "first child@Alice")
    text = second["content"]
    assert text.startswith("second child")
    assert "https://example.org/docs" in text
    assert "https://example.org/guide" in text
    assert "https://example.com/private?token=[REDACTED]" in text
    assert message["image_indexes"] == []
    assert first["image_indexes"] == []
    assert message["reply_to"]["image_indexes"] == []
    assert second["image_indexes"] == [1]
    projected = session_inspection.project_outputs(_event_rows(recorder))
    (output,) = [row["message"] for row in projected]
    assert output["images"] == []
    assert output["reply_to"]["images"] == []
    owners = [(child["content"], image["index"]) for child in _forwarded_tree(output) for image in child["images"]]
    assert owners == [(second["content"], 1)]
    (attachment,) = event.payload["attachments"]
    assert attachment["index"] == 1
    assert resolve_agent_attachment(attachment["attachment_ref"], attachment["mime"], root=tmp_path).read_bytes() == _PNG
    assert {item["kind"] for item in event.payload["media"]} == {"audio", "file", "video"}
    serialized = json.dumps({"delivery": event.payload, "outputs": projected})
    assert all(
        secret not in serialized
        for secret in (
            "actor-1",
            "private-author-id",
            "quoted-id",
            "hidden",
            "secret-reference",
            "ABCDEFGHIJKLMNOPQRSTUVWX",
            "image.png",
            "file://",
            "internal:",
            "base64",
        )
    )
    assert "sent-1" not in json.dumps(projected)


@pytest.mark.asyncio
async def test_remote_capture_budget_keeps_inline_images_and_never_uses_arbitrary_download(
    transport, tmp_path, monkeypatch
):
    calls = []
    # Inline disk scheduling must not exhaust the intentionally tiny remote timeout.
    clock = [0.0]

    async def remote(source):
        calls.append(source)
        clock[0] = 1.0
        await asyncio.Event().wait()

    async def forbidden_download(*_args, **_kwargs):
        raise AssertionError("audit must not use unrestricted Session.download")

    monkeypatch.setattr(delivery_audit, "_fetch_public_direct_image", remote)
    monkeypatch.setattr(delivery_audit, "_REMOTE_CAPTURE_SECONDS", 0.01)
    monkeypatch.setattr(delivery_audit, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    monkeypatch.setattr(Session, "download", forbidden_download)
    recorder = AgentTurnRecorder()
    with delivery_audit.delivery_audit_scope(transport.session, lambda _: None, attachment_root=tmp_path) as audit:
        audit.bind(recorder)
        await transport.session.send(
            MessageChain(
                [
                    Image.of(raw=_PNG),
                    Image.of(url="https://example.com/output.png"),
                    Image.of(raw=_PNG),
                    Image.of(url="file:///private/secret.png"),
                    Image.of(url="internal:secret"),
                ]
            )
        )
        await transport.session.send(MessageChain([Text("next confirmed bubble")]))
        await audit.drain()
    delivery = _deliveries(recorder)[0]
    assert [item["index"] for item in delivery.payload["attachments"]] == [1, 3]
    assert calls == ["https://example.com/output.png"]
    assert len(delivery.payload["media"]) == 3
    assert delivery.payload["capture_status"] == "partial"
    assert [event.payload["content"] for event in _deliveries(recorder)][1:] == ["next confirmed bubble"]


@pytest.mark.asyncio
async def test_preappend_failure_compensates_only_new_orphan_files(transport, tmp_path, monkeypatch):
    recorder = AgentTurnRecorder()
    with delivery_audit.delivery_audit_scope(transport.session, lambda _: None, attachment_root=tmp_path) as audit:
        audit.bind(recorder)
        await transport.session.send(MessageChain([Image.of(raw=_PNG)]))
        await audit.drain()
        existing = list(tmp_path.iterdir())
        previous_append = recorder.append

        def refuse_new_delivery(event_type, **kwargs):
            if event_type == "message_delivery":
                raise OSError("append unavailable")
            return previous_append(event_type, **kwargs)

        monkeypatch.setattr(recorder, "append", refuse_new_delivery)
        assert await transport.session.send(MessageChain([Image.of(raw=_PNG)]))
        await audit.drain()
    assert list(tmp_path.iterdir()) == existing
    assert existing[0].read_bytes() == _PNG
    assert len(_deliveries(recorder)) == 1
    assert len(transport.state.wire) == 2


@pytest.mark.asyncio
async def test_unbound_scope_discards_attachments_even_when_capture_finishes_after_close(
    transport, tmp_path, monkeypatch
):
    entered, released = asyncio.Event(), asyncio.Event()

    async def remote(_source):
        entered.set()
        await released.wait()
        return _PNG, "image/png"

    monkeypatch.setattr(delivery_audit, "_fetch_public_direct_image", remote)
    try:
        with delivery_audit.delivery_audit_scope(transport.session, lambda _: None, attachment_root=tmp_path) as audit:
            await transport.session.send(
                MessageChain([Image.of(raw=_PNG), Image.of(url="https://example.com/output.png")])
            )
            await entered.wait()
        released.set()
        await audit.drain()
    finally:
        released.set()
    assert list(tmp_path.iterdir()) == []


@pytest.mark.asyncio
async def test_private_url_receipt_never_opens_an_audit_network_client(transport, tmp_path, monkeypatch):
    from plugins.llm_chat.web import reference_capture

    opened = []

    def forbidden_client(*_args, **_kwargs):
        opened.append(True)
        raise AssertionError("private source must be rejected before opening a client")

    monkeypatch.setattr(reference_capture, "ClientSession", forbidden_client)
    recorder = AgentTurnRecorder()
    with delivery_audit.delivery_audit_scope(transport.session, lambda _: None, attachment_root=tmp_path) as audit:
        audit.bind(recorder)
        await transport.session.send(MessageChain([Image.of(url="http://127.0.0.1/secret.png")]))
        await audit.drain()
    delivery = _deliveries(recorder)[0]
    assert delivery.status == "confirmed"
    assert delivery.payload["attachments"] == []
    assert delivery.payload["media"][0]["capture_status"] == "failed"
    assert opened == []
    assert list(tmp_path.iterdir()) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("structured", [False, True])
async def test_native_root_quote_binds_only_exact_input_and_keeps_source_image_owner(transport, tmp_path, structured):
    attachment = store_agent_attachment(_PNG, kind="input", source="direct", index=1, root=tmp_path)
    recorder = AgentTurnRecorder()
    original = "original root input"
    content = (
        json.dumps({"speaker": "Alice", "content": original, "images": [{"index": 1}]}) if structured else original
    )
    recorder.record_user_input(
        content, user_name="Alice", fresh_context=True, attachments=[attachment], structured=structured
    )
    source_sequence = recorder.events[0].sequence
    with delivery_audit.delivery_audit_scope(transport.session, lambda _: None, attachment_root=tmp_path) as audit:
        audit.bind(recorder)
        await transport.session.send(MessageChain([Quote("incoming-1"), Text("actual reply body")]))
        await audit.drain()
    delivery = _deliveries(recorder)[0]
    assert delivery.payload["message"]["reply_to"]["reply_to_sequence"] == source_sequence
    assert delivery.payload["attachments"] == []
    assert delivery.payload["content"] == "actual reply body"
    rows = _event_rows(recorder)
    source = next(event for event in rows if event.sequence == source_sequence)
    projected = session_inspection.project_outputs(rows)[0]
    output = projected["message"]
    assert (output["content"], output["role"], output["images"]) == ("actual reply body", "assistant", [])
    assert projected["structure_status"] == "recorded"
    reply = output["reply_to"]
    assert (reply["content"], reply["speaker"], reply["role"]) == (original, "Alice", "participant")
    assert reply["event_ref"] == source.event_ref
    image = reply["images"][0]
    assert image["event_ref"] == source.event_ref
    assert (
        image["url"] == f"/api/llm-chat/sessions/events/{source.event_ref}/attachments/{attachment['attachment_ref']}"
    )
    assert f"/events/{output['event_ref']}/" not in image["url"]
    assert "incoming-1" not in json.dumps(delivery.payload)
    assert len(transport.state.wire) == 1


@pytest.mark.asyncio
async def test_native_companion_quote_keeps_exact_accepted_participant_not_root(transport, tmp_path):
    recorder = AgentTurnRecorder()
    for source_id, speaker, speaker_id, text in (
        ("incoming-1", "Alice", "m_alice", "root must not be substituted"),
        ("accepted-companion-message", "Bob", "m_bob", "Bob's exact accepted input"),
    ):
        recorder.append(
            "user_input",
            role="user",
            payload={
                "content": json.dumps({"speaker": "untrusted name", "content": text}),
                "speaker": speaker,
                "input_format": "structured_user_turn",
                "host_author": {
                    "version": 1,
                    "source_message_id": source_id,
                    "display_name": speaker,
                    "speaker_id": speaker_id,
                },
            },
        )
    bob_sequence = recorder.events[1].sequence
    with delivery_audit.delivery_audit_scope(transport.session, lambda _: None, attachment_root=tmp_path) as audit:
        audit.bind(recorder)
        await transport.session.send(MessageChain([Quote("accepted-companion-message"), Text("reply to Bob")]))
        # This later input cannot change a source snapshot already taken at SendResponse.
        recorder.record_user_input("later nearby input", user_name="Bob", fresh_context=False)
        await audit.drain()
    delivery = _deliveries(recorder)[0]
    assert delivery.payload["message"]["reply_to"]["reply_to_sequence"] == bob_sequence
    rows = _event_rows(recorder)
    output = session_inspection.project_outputs(rows)[0]["message"]
    reply = output["reply_to"]
    assert (reply["speaker"], reply["speaker_id"], reply["content"], reply["role"]) == (
        "Bob",
        "m_bob",
        "Bob's exact accepted input",
        "participant",
    )
    assert reply["event_ref"] == next(event.event_ref for event in rows if event.sequence == bob_sequence)
    assert all(raw not in json.dumps(delivery.payload) for raw in ("accepted-companion-message", "incoming-1"))
    assert len(transport.state.wire) == 1


@pytest.mark.asyncio
async def test_native_unknown_quote_never_guesses_root_or_nearby_author(transport, tmp_path):
    recorder = AgentTurnRecorder()
    recorder.record_user_input("root original", user_name="Alice", fresh_context=True)
    recorder.append(
        "user_input",
        role="user",
        payload={"content": "nearby same author", "speaker": "Alice", "steer_sequence": 2},
    )
    with delivery_audit.delivery_audit_scope(transport.session, lambda _: None, attachment_root=tmp_path) as audit:
        audit.bind(recorder)
        await transport.session.send(MessageChain([Quote("unknown-private-id"), Text("own body")]))
        await audit.drain()
    delivery = _deliveries(recorder)[0]
    assert "reply_to_sequence" not in delivery.payload["message"]["reply_to"]
    output = session_inspection.project_outputs(_event_rows(recorder))[0]["message"]
    assert output["content"] == "own body"
    reply = output["reply_to"]
    assert (reply["content"], reply["speaker"], reply["role"], reply["images"]) == (
        "[引用原消息未记录]",
        None,
        "unknown",
        [],
    )
    assert reply["event_ref"] == output["event_ref"]
    assert "unknown-private-id" not in json.dumps(delivery.payload)


@pytest.mark.asyncio
async def test_native_nested_forward_keeps_authors_roles_order_and_actual_media_ownership(
    transport, tmp_path, monkeypatch, chat_db
):
    async def forbidden_download(*_args, **_kwargs):
        raise AssertionError("admin structure capture must not download quote or forward archives")

    await journal_store.initialize_journal_store(session_factory=chat_db.factory)
    await session_manager.get_or_create_scope(
        ScopeIdentity(
            transport.account.platform,
            transport.account.self_id,
            transport.session.channel.id,
            transport.session.channel.id,
            "Delivery audit group",
        )
    )

    monkeypatch.setattr(Session, "download", forbidden_download)
    monkeypatch.setattr(delivery_audit, "_fetch_public_direct_image", forbidden_download)
    recorder = AgentTurnRecorder()
    warnings = []
    chain = MessageChain(
        [
            Text("own outer body"),
            Quote(
                "unknown",
                content=[
                    Author("quoted-author", name="Quoted"),
                    Text("inline original"),
                    Image.of(url="https://example.org/quoted.png"),
                ],
            ),
            Message(
                forward=True,
                content=[
                    Message(
                        content=[
                            Author("bob-private-id", name="Bob"),
                            Text("first"),
                            Audio.of(url="file:///secret.wav"),
                        ]
                    ),
                    Message(
                        content=[
                            Author(transport.account.self_id, name="Sent Bot"),
                            Text("second"),
                            Image.of(raw=_PNG),
                            Message(
                                forward=True,
                                content=[
                                    Message(
                                        content=[
                                            Author("carol-private-id", name="Carol"),
                                            Text("third"),
                                            Image.of(raw=_PNG),
                                            File.of(url="internal:secret"),
                                        ]
                                    ),
                                ],
                            ),
                        ]
                    ),
                ],
            ),
            Message("opaque-forward-private-id", forward=True),
            Image.of(raw=_PNG),
        ]
    )
    with delivery_audit.delivery_audit_scope(transport.session, warnings.append, attachment_root=tmp_path) as audit:
        audit.bind(recorder)
        receipts = await transport.session.send(chain)
        await audit.drain()
    assert warnings == []
    (delivery,) = _deliveries(recorder)
    assert [image["index"] for image in delivery.payload["attachments"]] == [1, 2, 3]
    await journal_runtime.observe_receipts(
        SendResponse(
            transport.account,
            transport.session.channel.id,
            MessageChain("aggregate body is not an individual receipt"),
            receipts,
            transport.session,
        ),
        session_factory=chat_db.factory,
    )
    async with chat_db.factory() as db:
        (version,) = (await db.scalars(select(JournalMessageVersion))).all()
    assert version.fingerprint == delivery.payload["native_message_fingerprints"][receipts[0].id]
    assert version.fingerprint == project_journal_message(chain.content).fingerprint
    assert version.content == "own outer body[Reply]first[Audio]second[Image]third[Image][File][Image]"
    assert version.image_count == 3
    assert version.content_available is True
    projected = session_inspection.project_outputs(_event_rows(recorder))
    (output,) = [row["message"] for row in projected]
    assert output["content"] == "own outer body[图片 3]"
    assert [image["index"] for image in output["images"]] == [3]
    forwarded = list(_forwarded_tree(output))
    first, second, nested = [child for child in forwarded if child["speaker"] is not None]
    assert [(child["speaker"], child["role"], child["content"]) for child in (first, second, nested)] == [
        ("Bob", "participant", "first[语音]"),
        ("Sent Bot", "assistant", "second[图片 1]"),
        ("Carol", "participant", "third[图片 2][文件]"),
    ]
    assert first["images"] == []
    assert [(child["speaker"], image["index"]) for child in forwarded for image in child["images"]] == [
        ("Sent Bot", 1),
        ("Carol", 2),
    ]
    (opaque,) = [child for child in forwarded if child["content"] == "[合并转发内容未记录]"]
    assert opaque["images"] == []
    assert output["reply_to"]["content"] == "inline original[引用图片未记录]"
    assert output["reply_to"]["speaker"] == "Quoted"
    assert output["reply_to"]["images"] == []
    for image in output["images"] + [image for child in forwarded for image in child["images"]]:
        assert image["event_ref"] == output["event_ref"]
        assert f"/events/{output['event_ref']}/attachments/output_" in image["url"]
    assert all(not event.model_visible for event in recorder.events)
    assert {media["kind"] for media in delivery.payload["media"]} == {"audio", "file"}
    serialized = json.dumps({"delivery": delivery.payload, "outputs": projected, "journal_content": version.content})
    assert all(
        secret not in serialized
        for secret in (
            "bob-private-id",
            "carol-private-id",
            "opaque-forward-private-id",
            "quoted-author",
            "https://example.org/quoted.png",
            "file://",
            "internal:",
            "base64",
        )
    )
    assert "sent-1" not in json.dumps(projected)


@pytest.mark.parametrize(
    ("source_turn", "source_sequence", "source_type"),
    [(2, 1, "user_input"), (1, 5, "user_input"), (1, 1, "assistant_output"), (None, 1, "user_input")],
)
def test_persisted_reply_sequence_only_resolves_earlier_input_in_same_turn(source_turn, source_sequence, source_type):
    source = AgentEvent(
        turn_id=source_turn,
        sequence=source_sequence,
        event_ref="not-the-source",
        event_type=source_type,
        payload_json=json.dumps({"content": "must never be guessed", "speaker": "Alice"}),
    )
    delivery = AgentEvent(
        turn_id=1,
        sequence=4,
        event_ref="delivery",
        event_type="message_delivery",
        status="confirmed",
        effect="confirmed",
        payload_json=json.dumps(
            {
                "message": {
                    "role": "assistant",
                    "content": "own body",
                    "reply_to": {"reply_to_sequence": source_sequence},
                }
            }
        ),
    )
    output = session_inspection.project_outputs([source, delivery])[0]["message"]
    assert output["content"] == "own body"
    assert output["reply_to"]["content"] == "[引用原消息未记录]"
    assert output["reply_to"]["event_ref"] == "delivery"


def test_old_confirmed_delivery_missing_structure_stays_explicitly_unrecorded():
    delivery = AgentEvent(
        turn_id=1,
        sequence=2,
        event_ref="old-delivery",
        event_type="message_delivery",
        status="confirmed",
        effect="confirmed",
        payload_json=json.dumps({"content": "old flattened content", "capture_status": "complete"}),
    )
    output = session_inspection.project_outputs([delivery])[0]
    assert output["source"] == "message_delivery"
    assert output["structure_status"] == "not_recorded"
    assert output["capture_status"] == "complete"
    assert output["content"] == "old flattened content"
    assert output["message"]["reply_to"] is None
    assert output["message"]["forwarded_messages"] == output["message"]["images"] == []


class _OriginToolDispatcher:
    plugin = SimpleNamespace(module=SimpleNamespace(__name__=__name__))

    def __call__(self, function):
        return function


async def _no_origin_mention(_session, _ref):
    raise AssertionError("The message has no mention")


async def test_page_image_can_be_inspected_edited_and_sent_from_one_download(
    transport, tmp_path, monkeypatch, chat_db,
):
    from functools import partial

    from plugins.llm_chat.agent_context import AgentAccessContext, agent_access_scope
    from plugins.llm_chat.core.media_delivery import MediaIntent, media_intent_scope
    from plugins.llm_chat.image_inputs import ImageInputError, ImageInputs, image_inputs_scope
    from plugins.llm_chat.image_resources import store as resources
    from plugins.llm_chat.config import LLMChatConfig
    from plugins.llm_chat.tools import prepare_external_media as external
    from plugins.llm_chat.tools.edit_image import ImageEditToolContext, register_edit_image
    from plugins.llm_chat.tools.inspect_image import register_inspect_image
    from plugins.llm_chat.tools.prepare_image_ref import register_prepare_image_ref
    from plugins.llm_chat.tools._web_context import WebToolContext
    from plugins.llm_chat.tools.read_web_page import register_read_web_page
    from plugins.llm_chat.web import content_reader
    from plugins.llm_chat.web.content_http import PublicResponse
    from plugins.llm_chat.web.policy import DEFAULT_WEB_ACCESS_LIMITS, llm_chat_web_access_scope

    page_url = "https://source.example.org/post"
    downloads = []
    edit_inputs = []

    async def fetch_page(url, **_kwargs):
        assert url == page_url
        preceding = "".join(f'<img src="/earlier-{number}.png" alt="Image {number}">' for number in range(1, 6))
        html = f'<main>{preceding}<img src="/photo.png" alt="Selected"><img src="/gone.png" alt="Vanished"></main>'
        return PublicResponse(page_url, 200, "text/html", "utf-8", html.encode())

    class Client:
        def __init__(self, *, connector, **_kwargs):
            self.connector = connector

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            await self.connector.close()

        @asynccontextmanager
        async def get(self, url, **_kwargs):
            downloads.append(url)
            if url.endswith("/gone.png"):
                yield SimpleNamespace(status=404)
                return

            async def chunks(_size):
                yield _PNG

            yield SimpleNamespace(status=200, content_length=len(_PNG), content=SimpleNamespace(iter_chunked=chunks))

    async def edit_provider(**request):
        edit_inputs.append(request["image"])
        return SimpleNamespace(data=[SimpleNamespace(b64_json=base64.b64encode(_PNG).decode("ascii"))])

    monkeypatch.setattr(content_reader, "fetch_public", fetch_page)
    monkeypatch.setattr(external, "ClientSession", Client)
    dispatcher = _OriginToolDispatcher()
    config = LLMChatConfig()
    read = register_read_web_page(dispatcher, WebToolContext(
        config, DEFAULT_WEB_ACCESS_LIMITS, None, lambda _msg: None, public_read=True,
    ))
    inspect = register_inspect_image(dispatcher, config, pytest.fail)
    prepare = register_prepare_image_ref(dispatcher)
    edit = register_edit_image(dispatcher, ImageEditToolContext(
        lambda _channel: SimpleNamespace(name="image", api_key="key", base_url="https://provider.example.org", extra={}),
        edit_provider, pytest.fail, 2.0, "auto", "png", 90,
    ))
    send = register_send_msg(dispatcher, SendMsgToolContext(_no_origin_mention))
    recorder = AgentTurnRecorder()
    session = transport.session
    scope = await session_manager.get_or_create_scope(ScopeIdentity(
        session.account.platform, session.account.self_id, session.channel.id, session.channel.id, "Web gallery",
    ))
    root = tmp_path / "work-images"
    await resources.initialize_image_resource_store(session_factory=chat_db.factory, root=root)
    monkeypatch.setattr(resources, "save_snapshot", partial(resources.save_snapshot, session_factory=chat_db.factory, root=root))
    state = DeliveryState()
    inputs = ImageInputs(attachment_root=tmp_path)
    inputs.supports_image_input = True

    async with prepared_media_scope():
        with (
            llm_chat_web_access_scope(),
            llm_chat_delivery_scope(state),
            image_inputs_scope(inputs),
            delivery_audit.delivery_audit_scope(session, pytest.fail, attachment_root=tmp_path) as audit,
        ):
            audit.bind(recorder)
            result = await read(page_url, "The sixth picture", session=session)
            assert result["url"] == page_url and not downloads
            selected, vanished = result["images"][5:]
            assert selected["url"] == "https://source.example.org/photo.png" and selected["alt"] == "Selected"
            ref = selected["image_ref"]
            with pytest.raises(ImageInputError, match="unsuccessful HTTP status"):
                await inspect(vanished["image_ref"], session=session)
            assert not _deliveries(recorder)

            await inspect(ref, session=session)
            (observed,) = inputs.drain_inspections()
            assert observed.image_ref == ref and observed.data == _PNG
            user = AgentAccessContext(scope.id, 1, 1, str(session.user.id), raw_user_text="把网页的第6张原图修改成夜景")
            with agent_access_scope(user), media_intent_scope(MediaIntent(media_requested=True, requires_source_edit=True)):
                edited = await edit(session, "改成夜景", source_image_ref=ref)
            assert edited["status"] == "prepared" and edit_inputs == [[_PNG]]
            prepared = await prepare(ref, session=session)
            assert not _deliveries(recorder)
            await send(session, [{"type": "media", "media_ref": prepared["media_ref"]}])
            await audit.drain()
    await inputs.aclose()

    assert state.confirmed_media_deliveries == 1
    (delivery,) = _deliveries(recorder)
    assert delivery.status == "confirmed"
    (attachment,) = delivery.payload["attachments"]
    assert attachment["origin"] == {"kind": "web", "site": "source.example.org"}
    async with prepared_media_scope():
        with llm_chat_delivery_scope(DeliveryState()), image_inputs_scope(ImageInputs()):
            with pytest.raises(ImageInputError, match="Unknown image reference"):
                await prepare(ref, session=session)
    assert downloads == ["https://source.example.org/gone.png", "https://source.example.org/photo.png"]


@pytest.mark.asyncio
@pytest.mark.parametrize("same_pixels", [False, True])
async def test_confirmed_image_origins_follow_elements_and_only_unambiguous_receipt_slots(
    transport, tmp_path, monkeypatch, same_pixels,
):
    from plugins.llm_chat.tools import prepare_external_media as external

    recorder = AgentTurnRecorder()
    dispatcher = _OriginToolDispatcher()
    web_data = _PNG if same_pixels else _PNG + b"web output"
    fetched = []

    class Client:
        def __init__(self, *, connector, **_kwargs):
            self.connector = connector

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            await self.connector.close()

        @asynccontextmanager
        async def get(self, url, **_kwargs):
            fetched.append(url)
            if len(fetched) == 1:
                yield SimpleNamespace(status=302, headers={"Location": "https://cdn.example.org/private-image.png"})
            else:
                async def chunks(_size):
                    yield web_data

                yield SimpleNamespace(status=200, content_length=len(web_data),
                                      content=SimpleNamespace(iter_chunked=chunks))

    monkeypatch.setattr(external, "ClientSession", Client)
    actual_prompt = "Watercolor mountains and birds in morning light. " * 20
    actual_prompt = actual_prompt.strip()

    async def generate(**request):
        assert request["prompt"] == actual_prompt
        return {"data": [{"b64_json": base64.b64encode(_PNG).decode()}]}

    model = SimpleNamespace(name="private-provider-model", api_key="private-provider-key", base_url=None, extra={})
    generate_image = register_generate_image(dispatcher, ImageGenerationToolContext(
        lambda _: model, generate, generate, pytest.fail, 1.0, "auto", "png", 90,
    ))
    prepare_web = register_prepare_external_media(dispatcher, ExternalImageToolContext(pytest.fail))
    send = register_send_msg(dispatcher, SendMsgToolContext(_no_origin_mention))
    # Platform echoes the two images in a different order from their request.
    transport.state.receipt_body = lambda body: str(MessageChain(reversed(MessageChain.of(body).content)))
    session = transport.session
    async with prepared_media_scope():
        with delivery_audit.delivery_audit_scope(session, pytest.fail, attachment_root=tmp_path) as audit:
            audit.bind(recorder)
            with llm_chat_delivery_scope(DeliveryState()):
                generated = await generate_image(session, f"  {actual_prompt} ")
                web = await prepare_web(session, "https://example.org/image.png")
                assert not _deliveries(recorder)
                await send(session, [{"type": "media", "media_ref": item["media_ref"]} for item in (web, generated)])
            await audit.drain()

    assert fetched == ["https://example.org/image.png", "https://cdn.example.org/private-image.png"]
    (delivery,) = _deliveries(recorder)
    generated_origin = {"kind": "generated", "prompt": actual_prompt[:MAX_ORIGIN_PROMPT], "prompt_truncated": True}
    web_origin = {"kind": "web", "site": "cdn.example.org"}
    assert [item["origin"] for item in delivery.payload["attachments"]] == [web_origin, generated_origin]
    if same_pixels:
        assert "receipt_image_origins" not in delivery.payload
    else:
        assert [(item["index"], item["origin"]) for item in delivery.payload["receipt_image_origins"]] == [
            (0, generated_origin), (1, web_origin),
        ]
    serialized = json.dumps(delivery.payload)
    assert all(value not in serialized for value in ("private-image.png", "private-provider", "base64", "media_"))


@pytest.mark.asyncio
async def test_confirmed_protected_image_and_unsafe_prompt_do_not_become_reader_metadata(transport, tmp_path):
    recorder = AgentTurnRecorder()
    send = register_send_msg(_OriginToolDispatcher(), SendMsgToolContext(_no_origin_mention))
    session = transport.session
    async with prepared_media_scope():
        with delivery_audit.delivery_audit_scope(session, pytest.fail, attachment_root=tmp_path) as audit:
            audit.bind(recorder)
            with llm_chat_delivery_scope(DeliveryState()):
                protected = prepare_media(
                    session, Image.of(raw=_PNG), byte_count=len(_PNG), tool_name="prepare_image_ref",
                    no_save=True, origin=image_origin("original"),
                )
                data = _PNG + b"edited output"
                private_prompt = "Draw a tree using https://cdn.example.org/x?token=private-secret"
                edited = prepare_media(
                    session, Image.of(raw=data), byte_count=len(data), tool_name="edit_image",
                    origin=image_origin("edited", prompt=private_prompt),
                )
                await send(session, [{"type": "media", "media_ref": item["media_ref"]} for item in (protected, edited)])
            await audit.drain()

    (delivery,) = _deliveries(recorder)
    assert [(item["index"], item["origin"]) for item in delivery.payload["attachments"]] == [(2, {"kind": "edited"})]
    assert [(item["index"], item["origin"]) for item in delivery.payload["receipt_image_origins"]] == [
        (1, {"kind": "edited"}),
    ]
    assert "private-secret" not in json.dumps(delivery.payload)


@pytest.mark.asyncio
async def test_prebind_quote_without_recorded_source_does_not_gain_guessed_link_later(transport, tmp_path):
    recorder = AgentTurnRecorder()
    recorder.record_user_input("root recorded after receipt boundary", user_name="Alice", fresh_context=True)
    with delivery_audit.delivery_audit_scope(transport.session, lambda _: None, attachment_root=tmp_path) as audit:
        await transport.session.send(MessageChain([Quote("incoming-1"), Text("prebind receipt")]))
        await audit.drain()
        audit.bind(recorder)
    delivery = _deliveries(recorder)[0]
    assert "reply_to_sequence" not in delivery.payload["message"]["reply_to"]
    output = session_inspection.project_outputs(_event_rows(recorder))[0]["message"]
    assert output["reply_to"]["content"] == "[引用原消息未记录]"
    assert output["reply_to"]["speaker"] is None


@pytest.mark.asyncio
async def test_private_sent_structure_keeps_text_element_and_depth_bounds(transport):
    projection = delivery_audit._Projection(transport.session)
    projection.walk([Text("文" * 1000)] * 1100)
    assert len(projection.content()) == 50_000
    assert projection.structure()["truncated"] is True
    assert projection.partial
    nested: Text | Message = Text("beyond depth limit")
    for _ in range(20):
        nested = Message(content=[nested])
    deep = delivery_audit._Projection(transport.session)
    deep.walk([nested])
    assert deep.partial
    assert "beyond depth limit" not in json.dumps(deep.structure())


def test_output_structure_uses_only_receipt_authorized_indexed_images():
    delivery = AgentEvent(
        turn_id=1,
        sequence=1,
        event_ref="delivery-owner",
        event_type="message_delivery",
        status="confirmed",
        effect="confirmed",
        payload_json=json.dumps(
            {
                "content": "[图片 1]",
                "message": {
                    "content": "[图片 1]",
                    "role": "assistant",
                    "image_indexes": [1],
                    "event_ref": "wrong-owner",
                    "speaker_id": "not-host-recorded",
                    "images": [{"url": "https://unowned.invalid/private.png"}],
                },
            }
        ),
    )
    output = session_inspection.project_outputs([delivery])[0]["message"]
    assert output["images"] == []
    assert output["truncated"] is True
    assert output["event_ref"] == "delivery-owner"
    assert "speaker_id" not in output
    assert "unowned.invalid" not in json.dumps(output)
