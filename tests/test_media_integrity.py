"""Exact edit sources and actual attachment delivery through native tools."""

from __future__ import annotations

from io import BytesIO
import json
import wave
from types import SimpleNamespace
import base64

from PIL import Image as PillowImage
import pytest
from satori import MessageObject
from arclet.entari import File, Text, Audio, Image, Quote, Session, MessageChain
from arclet.letoderea import Contexts
from arclet.entari.const import ITEM_SESSION
from native_chat_helpers import MODEL, response, tool_call, native_tools, install_provider

from utils.turn_resolution_core import TurnResolution, turn_resolution_scope
from plugins.llm_chat.generation import generate_chat_response
from plugins.llm_chat.web.policy import WebAccessLimits
from plugins.llm_chat.image_inputs import ImageInputs, image_inputs_scope
from plugins.llm_chat.core.delivery import DeliveryError, DeliveryState, llm_chat_delivery_scope
from plugins.llm_chat.prepared_media import prepare_media, prepared_media_scope, pending_requested_media
from plugins.llm_chat.tools.send_msg import SendMsgToolContext, register_send_msg
from plugins.llm_chat.tools.edit_image import ImageEditToolContext, register_edit_image
from plugins.llm_chat.tools.finish_turn import finish_turn, register_finish_turn
from plugins.llm_chat.core.media_delivery import build_media_intent, media_intent_scope
from plugins.llm_chat.tools._registration import register_tool
from plugins.llm_chat.channel_message_refs import ChannelMessageReferences, channel_message_scope
from plugins.llm_chat.tools.read_channel_messages import register_read_channel_messages

pytest_plugins = ["native_chat_helpers"]


def _png(color: str) -> bytes:
    with BytesIO() as output:
        PillowImage.new("RGB", (2, 2), color).save(output, "PNG")
        return output.getvalue()


def _wav() -> bytes:
    with BytesIO() as output:
        with wave.open(output, "wb") as writer:
            writer.setparams((1, 1, 8000, 4, "NONE", "not compressed"))
            writer.writeframes(b"\x80\x81\x80\x7f")
        return output.getvalue()


async def _no_mention(*_args):
    pytest.fail("These media deliveries must not resolve mentions")


@pytest.mark.parametrize("quote_available", [True, False])
async def test_sparse_quote_edit_uses_only_exact_history_image(native_transport, tmp_path, quote_available):
    original = _png("red")
    unrelated = _png("blue")
    edited = _png("green")
    text = "把引用图的背景换成绿色"
    session = native_transport.session(content=str(MessageChain([Quote("target-native"), Text(text)])))
    quote_reads = []
    source_reads = []
    uploads = []

    class History:
        async def replied_message(self, native):
            quote_reads.append(native.quote.id)
            return {"cursor": "exact-target", "image_count": 1} if quote_available else None

        async def message_image_sources(self, native, cursor):
            source_reads.append((native.channel.id, cursor))
            return [Image.of(raw=original, mime="image/png").src]

    async def edit_provider(**kwargs):
        uploads.append(kwargs["image"])
        return SimpleNamespace(data=[SimpleNamespace(b64_json=base64.b64encode(edited).decode("ascii"))])

    inputs = ImageInputs(attachment_root=tmp_path)
    inputs.register_bytes(session, source="direct", key="other", data=unrelated, index=1)
    state = DeliveryState(clock=lambda: native_transport.clock.monotonic, sleep=native_transport.clock.sleep)
    try:
        async with native_tools() as dispatcher, prepared_media_scope():
            read = register_read_channel_messages(dispatcher, History).callable_target
            edit = register_edit_image(dispatcher, ImageEditToolContext(
                lambda _: MODEL, edit_provider, pytest.fail, 2.0, "auto", "png", 90,
            )).callable_target
            send = register_send_msg(dispatcher, SendMsgToolContext(_no_mention)).callable_target
            with (
                image_inputs_scope(inputs), llm_chat_delivery_scope(state),
                media_intent_scope(build_media_intent(text, has_image_inputs=True)),
                channel_message_scope(ChannelMessageReferences()),
            ):
                with pytest.raises(DeliveryError, match="Unknown image reference"):
                    await edit(session, text, "target-native")
                result = json.loads(await read(quoted=True, session=session))
                assert quote_reads == ["target-native"]
                if not quote_available:
                    assert result["messages"] == []
                    with pytest.raises(DeliveryError, match="Unknown image reference"):
                        await edit(session, text, "image_no_longer_readable")
                    assert source_reads == uploads == native_transport.network.wire == []
                    return
                (image,) = result["messages"][0]["images"]
                prepared = await edit(session, text, image["image_ref"])
                substitute = prepare_media(
                    session, Image.of(raw=unrelated, mime="image/png"), byte_count=len(unrelated), tool_name="native_image"
                )
                with pytest.raises(DeliveryError, match="substitute"):
                    await send(session, [{"type": "media", "media_ref": substitute["media_ref"]}])
                await send(session, [{"type": "media", "media_ref": prepared["media_ref"]}])
        assert source_reads == [(session.channel.id, "exact-target")]
        assert uploads == [[original]]
        (wire,) = native_transport.network.wire
        (image,) = MessageObject("sent", wire["content"]).message
        assert base64.b64decode(image.src.split(",", 1)[1]) == edited
    finally:
        await inputs.aclose()


@pytest.mark.parametrize("quoted", [False, True])
@pytest.mark.parametrize("batch", [False, True])
async def test_two_authorized_edits_keep_independent_pixels_and_receipts(native_transport, tmp_path, quoted, batch):
    text = "双人照和三人照都换成《海虎》画风"
    content = MessageChain([Quote("question", content=[Text("改哪张？")]), Text(text)]) if quoted else text
    session = native_transport.session(content=str(content))
    inputs = ImageInputs(attachment_root=tmp_path)
    first = inputs.register_bytes(session, source="channel", key="pair", data=_png("red"))
    second = inputs.register_bytes(session, source="channel", key="trio", data=_png("blue"))
    uploads = []
    results = {_png("red"): _png("yellow"), _png("blue"): _png("green")}

    async def edit_provider(**kwargs):
        original, = kwargs["image"]
        uploads.append(original)
        return {"data": [{"b64_json": base64.b64encode(results[original]).decode()}]}

    state = DeliveryState(clock=lambda: native_transport.clock.monotonic, sleep=native_transport.clock.sleep)
    try:
        async with native_tools() as dispatcher, prepared_media_scope():
            edit = register_edit_image(dispatcher, ImageEditToolContext(
                lambda _: MODEL, edit_provider, pytest.fail, 2.0, "auto", "png", 90,
            )).callable_target
            send = register_send_msg(dispatcher, SendMsgToolContext(_no_mention)).callable_target
            with (
                image_inputs_scope(inputs), llm_chat_delivery_scope(state), turn_resolution_scope(TurnResolution()),
                media_intent_scope(build_media_intent(text)) as requirements,
            ):
                items = [await edit(session, text, ref) for ref in (first, second)]
                assert uploads == [_png("red"), _png("blue")]
                segments = [{"type": "media", "media_ref": item["media_ref"]} for item in items]
                if batch:
                    await send(session, segments)
                else:
                    await send(session, segments[:1])
                    with pytest.raises(DeliveryError, match="provenance"):
                        await finish_turn("delivered")
                    assert [item["media_ref"] for item in pending_requested_media(requirements)] == [items[1]["media_ref"]]
                    await send(session, segments[1:])
                assert await finish_turn("delivered") == {"outcome": "delivered"}
        assert [
            base64.b64decode(element.src.split(",", 1)[1])
            for payload in native_transport.network.wire
            for element in MessageObject("sent", payload["content"]).message if isinstance(element, Image)
        ] == [_png("yellow"), _png("green")]
    finally:
        await inputs.aclose()


@pytest.mark.parametrize(
    ("user_text", "kind"), [("请发给我音频", "audio"), ("把 TXT 文件发给我", "file"), ("画一张 SVG", "file")],
)
async def test_missed_attachment_reuses_prepared_bytes_after_text_prefix(native_transport, monkeypatch, user_text, kind):
    session = native_transport.session(content=user_text)
    if kind == "audio":
        data = _wav()
        element = Audio.of(raw=data)
    elif "SVG" in user_text:
        data = b"<svg xmlns='http://www.w3.org/2000/svg' width='1' height='1'/>"
        element = File.of(raw=data, mime="image/svg+xml", name="result.svg")
    else:
        data = b"This is the requested file.\n"
        element = File.of(raw=data, mime="text/plain", name="result.txt")
    prepares = []

    async def prepare_attachment(session: Session):
        """Prepare the test attachment for native delivery."""
        prepares.append(prepare_media(session, element, byte_count=len(data), tool_name="prepare_attachment"))
        return prepares[-1]

    def recover(payload):
        assert len(prepares) == 1
        assert [item["content"] for item in native_transport.network.wire] == ["正在处理。"]
        assert all(message.get("content") != "已经发过去了。" for message in payload["messages"])
        return response(calls=[
            tool_call("send_msg", {"segments": [{"type": "media", "media_ref": prepares[0]["media_ref"]}]}, "attach"),
            tool_call("finish_turn", {"outcome": "delivered"}, "done"),
        ])

    requests = install_provider(monkeypatch, [
        response(calls=[tool_call("prepare_external_media", {}, "prepare")]),
        response(calls=[
            tool_call("send_msg", {"segments": [{"type": "text", "text": "正在处理。"}]}, "prefix"),
            tool_call("finish_turn", {"outcome": "delivered"}, "premature"),
        ]),
        response("已经发过去了。"),
        recover,
    ])
    state = DeliveryState(clock=lambda: native_transport.clock.monotonic, sleep=native_transport.clock.sleep)
    # The isolated provider prepares attachments without a real network fetch.
    # Use the native preparation tool identity so its effect is classified correctly.
    prepare_attachment.__name__ = "prepare_external_media"
    async with native_tools() as dispatcher:
        register_tool(dispatcher, prepare_attachment)
        register_send_msg(dispatcher, SendMsgToolContext(_no_mention))
        register_finish_turn(dispatcher)
        await generate_chat_response(
            [{"role": "user", "content": user_text}], system="Send the requested attachment.", model="test-model",
            channel_id=session.channel.id, ctx=Contexts({ITEM_SESSION: session}), web_limits=WebAccessLimits(0, 0, 0),
            delivery_state=state, media_intent=build_media_intent(user_text),
        )
    assert len(requests) == 4
    prefix, attachment = native_transport.network.wire
    assert prefix["content"] == "正在处理。"
    (actual,) = MessageObject("sent", attachment["content"]).message
    assert actual.tag == kind
    assert base64.b64decode(actual.src.split(",", 1)[1]) == data


@pytest.mark.parametrize("result", ["unknown", "empty"])
async def test_unconfirmed_attachment_is_not_replayed_or_replaced_by_a_claim(native_transport, monkeypatch, result):
    text = "发一条语音给我"
    native_transport.network.outcome = result
    session = native_transport.session(content=text)
    data = _wav()
    prepared = {}

    async def prepare_attachment(session: Session):
        """Prepare the audio attachment without sending it."""
        prepared.update(prepare_media(session, Audio.of(raw=data), byte_count=len(data), tool_name="prepare_attachment"))
        return prepared

    def send(_payload):
        return response(calls=[
            tool_call("send_msg", {"segments": [{"type": "media", "media_ref": prepared["media_ref"]}]}, "send"),
        ])

    calls = install_provider(monkeypatch, [
        response(calls=[tool_call("prepare_external_media", {}, "prepare")]), send, response("语音已经发过去了。"),
    ])
    state = DeliveryState(clock=lambda: native_transport.clock.monotonic, sleep=native_transport.clock.sleep)
    prepare_attachment.__name__ = "prepare_external_media"
    async with native_tools() as dispatcher:
        register_tool(dispatcher, prepare_attachment)
        register_send_msg(dispatcher, SendMsgToolContext(_no_mention))
        with pytest.raises(RuntimeError, match="outcome is unknown"):
            await generate_chat_response(
                [{"role": "user", "content": text}], system="Send the requested voice clip.", model="test-model",
                channel_id=session.channel.id, ctx=Contexts({ITEM_SESSION: session}), web_limits=WebAccessLimits(0, 0, 0),
                delivery_state=state, media_intent=build_media_intent(text),
            )
    assert len(calls) == 3
    assert len(native_transport.network.wire) == state.delivery_attempts == 1
    assert not state.confirmed_media_deliveries
