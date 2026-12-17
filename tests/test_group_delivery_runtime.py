"""Native Entari delivery contracts for reply attribution and cancellation."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, cast
import asyncio
from datetime import datetime
from contextvars import ContextVar
from io import BytesIO
import wave
from unittest.mock import AsyncMock

import pytest
from satori import At, File, Text, User, Audio, Event, Image, Login, Quote, Channel, Message, EventType, ChannelType
from satori.const import Api
from satori.model import MessageObject
from arclet.entari import Session, MessageChain, MessageCreatedEvent
from satori.client import Account, ApiInfo
import pytest_asyncio
from arclet.letoderea import BLOCK, Scope, Contexts, es
from arclet.entari.config import EntariConfig
from arclet.entari.session import EntariProtocol
from arclet.entari.event.api import SendRequest
from satori.adapters.onebot11.message import OneBot11MessageEncoder

from plugins.llm_chat.steering import SteerPending, current_steering
from plugins.llm_chat.channel_turns import steer_participant_turn
from plugins.llm_chat.core.delivery import DeliveryRejected, DeliveryState, llm_chat_delivery_scope
from plugins.llm_chat.group_delivery import (
    group_delivery_scope,
    install_group_delivery,
)
from plugins.llm_chat.prepared_media import prepare_media, prepared_media_scope
from plugins.llm_chat.tools.send_msg import SendMsgToolContext, register_send_msg
from plugins.llm_chat.turn_lifecycle import ActiveChatTurn
from plugins.llm_chat.tools._delivery import send_with_delivery

_OWNER: ContextVar[str] = ContextVar("test_delivery_owner", default="outside")


class _ToolDispatcher:
    plugin = SimpleNamespace(module=SimpleNamespace(__name__=__name__))

    def __call__(self, function: Any) -> Any:
        return function


async def _no_participant(_session: Session, _reference: str) -> None:
    return None


_send_msg = cast(Any, register_send_msg(cast(Any, _ToolDispatcher()), SendMsgToolContext(_no_participant)))


class Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.now += seconds
        await asyncio.sleep(0)


@pytest_asyncio.fixture
async def transport(monkeypatch, tmp_path):
    if not hasattr(EntariConfig, "instance"):
        config = tmp_path / "entari.yml"
        config.write_text("basic: {}\nplugins: {}\n", encoding="utf-8")
        EntariConfig.instance = EntariConfig.load(config)
    clock = Clock()
    login = Login(sn=0, platform="onebot", adapter="onebot", user=User("10", name="Bot"))
    account = Account(login, ApiInfo(), [], EntariProtocol)
    network = SimpleNamespace(wire=[], hold="", entered=asyncio.Event(), gate=asyncio.Event(), outcome="success")
    prepared = {}
    observer = Scope.of()

    async def capture(event: SendRequest) -> None:
        if event.account is account:
            prepared[str(event.message)] = event.message

    observer.register(capture, event=SendRequest, priority=-1000)

    async def call_api(action, params):
        if action == Api.CHANNEL_GET:
            return {"id": params["channel_id"], "type": ChannelType.TEXT.value}
        assert action == Api.MESSAGE_CREATE
        message = prepared[params["content"]]
        network.wire.append((message, _OWNER.get()))
        if network.hold and message.extract_plain_text() == network.hold:
            network.entered.set()
            await network.gate.wait()
        if network.outcome == "empty":
            return []
        return [{"id": f"sent-{len(network.wire)}", "content": params["content"]}]

    monkeypatch.setattr(account.protocol, "call_api", call_api)

    def session(message_id="incoming", *, user="20", channel="100", direct=False):
        origin = Event(
            EventType.MESSAGE_CREATED,
            datetime.now(),
            account.self_info,
            channel=Channel(channel, ChannelType.DIRECT if direct else ChannelType.TEXT),
            user=User(user, name="Same name"),
            message=MessageObject(message_id, "Question"),
        )
        return Session(account, MessageCreatedEvent(account, origin))

    def state():
        return DeliveryState(clock=clock, sleep=clock.sleep)

    dispose = install_group_delivery(clock=clock, sleep=clock.sleep, transport_timeout=0.2)
    try:
        yield SimpleNamespace(account=account, login=login, session=session, state=state, clock=clock, network=network)
    finally:
        await dispose()
        disposals = observer.dispose()
        if disposals:
            await asyncio.gather(*disposals)
        await account.protocol.session.close()


def quotes(chain: MessageChain) -> list[str]:
    return [element.id for element in chain if isinstance(element, Quote)]


def active_turn(session: Session, state: DeliveryState) -> ActiveChatTurn:
    return ActiveChatTurn(
        channel_id=session.channel.id,
        user_message_id=1,
        delivery_state=state,
        append_history=AsyncMock(),
        delete_history=AsyncMock(),
        warn=pytest.fail,
    )


async def test_native_reply_target_is_immutable_and_continuation_is_not_requoted(transport) -> None:
    session, state = transport.session("original"), transport.state()
    token = _OWNER.set("original-owner")
    try:
        with group_delivery_scope(session):
            session.event.message.id = "changed-after-claim"
            await send_with_delivery(session, "first", state, texts=["first"])
            clone = Session(session.account, session.event)
            await send_with_delivery(clone, "second", state, texts=["second"])
    finally:
        _OWNER.reset(token)
    wire = transport.network.wire
    assert [quotes(chain) for chain, _ in wire] == [["original"], []]
    assert [owner for _, owner in wire] == ["original-owner", "original-owner"]
    assert not any(chain.get(At) for chain, _ in wire)
    assert state.delivery_attempts == state.confirmed_deliveries == 2
    assert state.delivered_texts == ["first", "second"]


async def test_slow_uninterrupted_send_msg_calls_quote_only_the_first(transport) -> None:
    session, state = transport.session("original"), transport.state()
    texts = ["Conclusion.", "Reason.", "Next step.", "One caveat.", "Final detail."]
    with group_delivery_scope(session), llm_chat_delivery_scope(state):
        async with prepared_media_scope():
            for index, text in enumerate(texts):
                transport.clock.now += 30.0 if index == 4 else 5.0
                await _send_msg(session, [{"type": "text", "text": text}])
    wire = [chain for chain, _ in transport.network.wire]
    assert [chain.extract_plain_text() for chain in wire] == texts
    assert [quotes(chain) for chain in wire] == [["original"], [], [], [], []]
    assert state.delivered_texts == texts
    assert state.confirmed_deliveries == len(texts)


async def test_same_channel_incoming_and_unrelated_outgoing_break_continuity(transport) -> None:
    session, state = transport.session("question-a"), transport.state()
    with group_delivery_scope(session):
        await send_with_delivery(session, "a1", state)
        await transport.session("other-channel", channel="200").send("elsewhere")
        await send_with_delivery(session, "a2", state)
        await es.publish(transport.session("unaddressed", user="30").event)
        await send_with_delivery(session, "a3", state)
        await transport.session("other-command", user="40").send("notice")
        await send_with_delivery(session, "a4", state)
    replies = {chain.extract_plain_text(): quotes(chain) for chain, _ in transport.network.wire}
    assert replies == {
        "a1": ["question-a"],
        "elsewhere": [],
        "a2": [],
        "a3": ["question-a"],
        "notice": [],
        "a4": ["question-a"],
    }


async def test_distinct_same_named_people_and_private_messages_keep_separate_targets(transport) -> None:
    first = transport.session("first-request", user="20")
    second = transport.session("second-request", user="30")
    for session, text in ((first, "first"), (second, "second")):
        with group_delivery_scope(session):
            await send_with_delivery(session, text, transport.state())
    direct = transport.session("private-request", channel="private:20", direct=True)
    with group_delivery_scope(direct):
        await send_with_delivery(direct, "private", transport.state())
    assert [quotes(chain) for chain, _ in transport.network.wire] == [["first-request"], ["second-request"], []]


async def test_deferred_child_of_closed_scope_cannot_fall_back_to_unscoped_send(transport) -> None:
    session, state = transport.session(), transport.state()
    gate = asyncio.Event()

    async def deferred() -> None:
        await gate.wait()
        await send_with_delivery(session, "stale", state)

    with group_delivery_scope(session):
        child = asyncio.create_task(deferred())
    gate.set()
    with pytest.raises(asyncio.CancelledError):
        await child
    assert transport.network.wire == []
    assert state.delivery_attempts == state.confirmed_deliveries == 0


async def test_steering_revises_queued_reply_without_cancelling_started_other_user_send(transport) -> None:
    transport.network.hold = "holding"
    states = {}
    queued, rejected = asyncio.Event(), asyncio.Event()

    async def handler(session, _ctx):
        state = states.setdefault(session.event.message.id, transport.state())
        steering = current_steering()
        assert steering is not None

        async def process(entry):
            return {"role": "user", "content": entry.session.event.message.id}

        steering.processor = process
        with group_delivery_scope(session):
            text = "holding" if session.event.message.id == "other-user" else session.event.message.id
            if text == "old-request":
                queued.set()
            try:
                await send_with_delivery(session, text, state, texts=[text])
            except SteerPending:
                rejected.set()
                assert state.delivery_attempts == 0
                supplements = await steering.drain()
                text = " + ".join([text, *[message["content"] for message in supplements]])
                await send_with_delivery(session, text, state, texts=[text])
        return BLOCK

    wrapped = steer_participant_turn(handler)
    other = asyncio.create_task(wrapped(transport.session("other-user", user="30"), Contexts()))
    await transport.network.entered.wait()
    old = asyncio.create_task(wrapped(transport.session("old-request"), Contexts()))
    await queued.wait()
    newer = asyncio.create_task(wrapped(transport.session("new-request"), Contexts()))
    try:
        assert await asyncio.wait_for(newer, timeout=1) is BLOCK
        assert not other.done()
        assert not old.done()
        assert states["old-request"].delivery_attempts == 0
        transport.network.gate.set()
        await asyncio.wait_for(asyncio.gather(other, old), timeout=1)
    finally:
        for task in (other, old, newer):
            if not task.done():
                task.cancel()
        await asyncio.gather(other, old, newer, return_exceptions=True)
    assert rejected.is_set()
    assert set(states) == {"other-user", "old-request"}
    wire = transport.network.wire
    assert [chain.extract_plain_text() for chain, _ in wire] == ["holding", "old-request + new-request"]
    assert [quotes(chain) for chain, _ in wire] == [["other-user"], ["old-request"]]
    assert states["old-request"].delivery_attempts == states["old-request"].confirmed_deliveries == 1


async def test_transport_timeout_is_unknown_once_and_releases_the_channel(transport) -> None:
    transport.network.hold = "timeout"
    first, failed = transport.session("first"), transport.state()
    with group_delivery_scope(first), pytest.raises(asyncio.TimeoutError):
        await send_with_delivery(first, "timeout", failed, texts=["timeout"])
    assert failed.delivery_attempts == 1
    assert failed.confirmed_deliveries == 0
    assert failed.delivered_texts == []
    second, succeeded = transport.session("second", user="30"), transport.state()
    with group_delivery_scope(second):
        await send_with_delivery(second, "next", succeeded, texts=["next"])
    assert [chain.extract_plain_text() for chain, _ in transport.network.wire] == ["timeout", "next"]
    assert quotes(transport.network.wire[-1][0]) == ["second"]
    assert succeeded.delivery_attempts == succeeded.confirmed_deliveries == 1


async def test_empty_receipts_cannot_be_recorded_as_success(transport) -> None:
    transport.network.outcome = "empty"
    session, state = transport.session(), transport.state()
    from plugins.llm_chat.core.delivery import DeliveryError

    with group_delivery_scope(session), pytest.raises(DeliveryError):
        await send_with_delivery(session, "unconfirmed", state, texts=["unconfirmed"])
    assert state.delivery_attempts == 1
    assert state.confirmed_deliveries == 0
    assert state.delivered_texts == []


@pytest.mark.parametrize("kind", ["audio", "forward", "file"])
async def test_special_media_completes_without_quotes_or_synthetic_text(transport, kind) -> None:
    raw = b""
    if kind == "audio":
        with BytesIO() as buffer:
            with wave.open(buffer, "wb") as audio:
                audio.setnchannels(1)
                audio.setsampwidth(2)
                audio.setframerate(8000)
                audio.writeframes(b"\x00\x00" * 80)
            raw = buffer.getvalue()
        payload = MessageChain([Audio.of(raw=raw, mime="audio/wav")])
        expected_action = "send_group_msg"
    elif kind == "file":
        raw = b"archive"
        payload = MessageChain([File.of(raw=raw, mime="application/zip", name="source.zip")])
        expected_action = "upload_group_file"
    else:
        payload = MessageChain(
            [Message(forward=True, content=[Message(content=[Text(text)]) for text in ["first node", "second node"]])]
        )
        expected_action = "send_group_forward_msg"
    session, state = transport.session("media-request"), transport.state()
    turn = active_turn(session, state)
    marker = f"[{kind}]"
    with group_delivery_scope(session), llm_chat_delivery_scope(state):
        async with prepared_media_scope():
            prepared = prepare_media(
                session, payload[0], byte_count=len(raw), tool_name="prepare_media", history_marker=marker
            )
            assert transport.network.wire == []
            assert state.delivery_attempts == state.confirmed_deliveries == 0
            await _send_msg(session, [{"type": "media", "media_ref": prepared["media_ref"]}])
            assert await turn.deliver_model_reply(session, "")
    assert len(transport.network.wire) == 1
    assert quotes(transport.network.wire[0][0]) == []
    assert state.delivery_attempts == state.confirmed_deliveries == 1
    assert state.delivered_texts == [marker]
    calls = []

    class Network:
        async def call_api(self, action, params):
            calls.append((action, params))
            return {"message_id": str(len(calls))}

    for message, _ in transport.network.wire:
        encoder = OneBot11MessageEncoder(transport.login, Network(), "100")
        await encoder.send(str(message))
    assert [action for action, _ in calls] == [expected_action]
    if kind == "audio":
        assert [part["type"] for part in calls[0][1]["message"]] == ["record"]


async def test_image_after_text_and_audio_preserves_model_order(transport) -> None:
    session, state = transport.session("media"), transport.state()
    with group_delivery_scope(session), llm_chat_delivery_scope(state):
        async with prepared_media_scope():
            audio = prepare_media(
                session,
                Audio.of(raw=b"audio", mime="audio/wav"),
                byte_count=5,
                tool_name="prepare_audio",
                history_marker="[audio]",
            )
            image = prepare_media(
                session,
                Image.of(raw=b"image", mime="image/png"),
                byte_count=5,
                tool_name="prepare_image",
                history_marker="[image]",
            )
            await _send_msg(session, [{"type": "text", "text": "Listen first"}])
            await _send_msg(session, [{"type": "media", "media_ref": audio["media_ref"]}])
            await _send_msg(session, [{"type": "media", "media_ref": image["media_ref"]}])
            assert await active_turn(session, state).deliver_model_reply(session, "")
    wire = transport.network.wire
    assert len(wire) == 3
    assert wire[0][0].extract_plain_text() == "Listen first"
    assert wire[1][0].get(Audio)
    assert wire[2][0].get(Image)
    assert [quotes(chain) for chain, _ in wire] == [["media"], [], []]
    assert state.confirmed_media_deliveries == 2
    assert state.delivered_texts == ["Listen first", "[audio]", "[image]"]


@pytest.mark.parametrize("platform", ["onebot", "onebot11", "qq-client"])
async def test_audio_keeps_a_real_final_explanation_and_quotes_only_that_text(transport, platform) -> None:
    transport.login.platform = platform
    session, state = transport.session("voice-and-explanation"), transport.state()
    explanation = "The spoken phrase uses a formal register."
    with group_delivery_scope(session), llm_chat_delivery_scope(state):
        async with prepared_media_scope():
            audio = prepare_media(
                session,
                Audio.of(raw=b"audio", mime="audio/wav"),
                byte_count=5,
                tool_name="prepare_audio",
                history_marker="[audio]",
            )
            with pytest.raises(DeliveryRejected, match="standalone media message"):
                await _send_msg(session, [
                    {"type": "text", "text": "Intro"},
                    {"type": "media", "media_ref": audio["media_ref"]},
                ])
            await _send_msg(session, [{"type": "media", "media_ref": audio["media_ref"]}])
            assert await active_turn(session, state).deliver_model_reply(session, explanation)
    wire = transport.network.wire
    assert [quotes(chain) for chain, _ in wire] == [[], ["voice-and-explanation"]]
    assert wire[0][0].get(Audio)
    assert wire[1][0].extract_plain_text() == explanation
    assert state.confirmed_media_deliveries == 1
    assert state.delivery_attempts == state.confirmed_deliveries == 2
    assert state.delivered_texts == ["[audio]", explanation]


async def test_old_runtime_disposal_does_not_close_replacement_delivery(transport) -> None:
    old = install_group_delivery(clock=transport.clock, sleep=transport.clock.sleep)
    replacement = install_group_delivery(clock=transport.clock, sleep=transport.clock.sleep)
    session, state = transport.session("replacement"), transport.state()
    try:
        with group_delivery_scope(session):
            await send_with_delivery(session, "first", state)
            await old()
            await send_with_delivery(session, "second", state)
        assert [quotes(chain) for chain, _ in transport.network.wire] == [["replacement"], []]
    finally:
        await replacement()
        await old()
