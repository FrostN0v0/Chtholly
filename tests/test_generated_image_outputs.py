"""Byte-preserving native SVG-file and animated GIF preparation regressions."""

from __future__ import annotations

from io import BytesIO
from types import SimpleNamespace
import base64
from typing import Any, cast
from pathlib import Path

from PIL import Image as PillowImage
import pytest
from satori import File, Image
from arclet.entari import Session, MessageChain
from arclet.entari.config import EntariConfig

if not hasattr(EntariConfig, "instance"):
    EntariConfig.instance = EntariConfig.load(Path(__file__).resolve().parents[1] / "entari.full.example.yml")

from plugins.llm_chat.image_inputs import ImageInputs, image_inputs_scope
from plugins.llm_chat.core.delivery import DeliveryError, DeliveryState, llm_chat_delivery_scope
from plugins.llm_chat.prepared_media import resolve_media, list_prepared_media, prepared_media_scope
from plugins.llm_chat.tools.send_msg import SendMsgToolContext, register_send_msg
from plugins.llm_chat.tools._rendering import prepare_image_bytes
from plugins.llm_chat.core.image_source import IMAGE_FETCH_MAX_BYTES
from plugins.llm_chat.tools._svg_output import prepare_svg_file, decode_svg_source
from plugins.llm_chat.core.media_delivery import MediaIntent, ImageProvenance, media_intent_scope
from plugins.llm_chat.tools._image_provider import image_response_bytes

_SVG = (
    '\ufeff<?xml version="1.0" encoding="UTF-8"?>\r\n'
    '<svg xmlns="http://www.w3.org/2000/svg" xmlns:xlink="http://www.w3.org/1999/xlink" '
    'viewBox="0 0 64 64" width="64" height="64">\r\n'
    '  <title>原始矢量 &amp; gradients</title>\r\n'
    '  <!-- Keep source whitespace, Unicode and comments exactly. -->\r\n'
    '  <style><![CDATA[/* vector palette */ .ink {fill:url("#paint"); stroke:#123; stroke-width:2} '
    'text {font-family:"Noto Sans", sans-serif; font-size:12px}]]></style>\r\n'
    '  <defs><linearGradient id="paint"><stop offset="0" stop-color="#fff"/>'
    '<stop offset="1" stop-color="#126"/></linearGradient>'
    '<linearGradient id="inherited" xlink:href="#paint"/>'
    '<clipPath id="clip"><rect width="60" height="60"/></clipPath>'
    '<filter id="shadow"><feGaussianBlur stdDeviation="1"/></filter>'
    '<path id="outline" d="M2 2 L60 2 L32 60 Z"/></defs>\r\n'
    '  <g style="--accent:#f60; color:var(--accent)" clip-path="url(#clip)">'
    '<use class="ink" href="#outline" filter="url(\'#shadow\')"/>'
    '<text x="10" y="30">SVG</text></g>\r\n'
    '</svg>\r\n'
).encode("utf-8")


def _provider_source(data: bytes) -> str:
    return "base64://" + base64.b64encode(data).decode("ascii")


class _Session:
    def __init__(self, *, user: str = "user") -> None:
        self.account = SimpleNamespace(platform="qq-client", adapter="onebot", self_id="bot")
        self.channel = SimpleNamespace(id="room")
        self.user = SimpleNamespace(id=user)
        self.event = SimpleNamespace(message=SimpleNamespace(id="request"))
        self.sent: list[MessageChain] = []

    async def send(self, payload: MessageChain) -> list[object]:
        self.sent.append(payload)
        raise AssertionError("Preparation and rejected composites must never send")


class _Dispatcher:
    plugin = SimpleNamespace(module=SimpleNamespace(__name__=__name__))

    def __call__(self, function: Any) -> Any:
        return function


async def _no_participant(_session: Session, _reference: str) -> None:
    return None


@pytest.mark.parametrize(
    "data",
    [
        _SVG,
        b'<svg xmlns="http://www.w3.org/2000/svg"><path d="M0 0L1 1"/></svg>',
        b'<s:svg xmlns:s="http://www.w3.org/2000/svg"><s:circle r="1"/></s:svg>',
        b'<svg><defs><path id="p" d="M0 0L1 1"/></defs><use href="#p"/></svg>',
        b'<svg><style>.ink{fill:u/**/rl("#paint")}</style><path fill="url(#paint)"/></svg>',
    ],
)
def test_svg_provider_decoding_preserves_original_bytes(data: bytes) -> None:
    assert decode_svg_source(_provider_source(data)) == data


@pytest.mark.parametrize(
    "source",
    [
        "",
        "https://example.org/generated.svg",
        "file:///private/generated.svg",
        "C:\\private\\generated.svg",
        "data:image/svg+xml;base64," + base64.b64encode(_SVG).decode("ascii"),
        base64.b64encode(_SVG).decode("ascii"),
        "<svg/>",
        "base64://not!base64",
        "base64://",
    ],
)
def test_svg_refuses_non_provider_or_invalid_sources(source: str) -> None:
    with pytest.raises(DeliveryError) as error:
        decode_svg_source(source)
    if source:
        assert source not in str(error.value)
    assert "<svg" not in str(error.value)


@pytest.mark.parametrize(
    "data",
    [
        b"not XML",
        b"<svg>",
        b"<svg/><svg/>",
        b"<html><svg/></html>",
        b'<svg xmlns="https://example.org/not-svg"/>',
        b"<svg>\xff</svg>",
        b'<?xml version="1.0" encoding="ISO-8859-1"?><svg/>',
        b'<?xml version="1.1"?><svg/>',
        b'<!DOCTYPE svg SYSTEM "https://example.org/external.dtd"><svg/>',
        b'<!DOCTYPE svg [<!ENTITY secret "private-provider-output">]><svg>&secret;</svg>',
        b'<!DOCTYPE svg [<!ENTITY x SYSTEM "file:///private/secret">]><svg>&x;</svg>',
        b"<svg>&undefined;</svg>",
        b'<?xml-stylesheet href="https://example.org/style.css"?><svg/>',
        b"<svg><script>private-provider-output</script></svg>",
        b'<svg xmlns:x="http://www.w3.org/2000/svg"><x:script/></svg>',
        b'<svg onload="private-provider-output"/>',
        b'<svg><path OnClick="private-provider-output"/></svg>',
        b'<svg><foreignObject><div xmlns="http://www.w3.org/1999/xhtml"/></foreignObject></svg>',
        b'<svg><image href="data:image/png;base64,AAAA"/></svg>',
        b'<svg><filter><feImage href="#other"/></filter></svg>',
        b'<svg><animate attributeName="opacity" values="0;1" dur="1s"/></svg>',
        b'<svg><set attributeName="href" to="https://example.org/file"/></svg>',
        b'<svg><use href="https://example.org/image.svg#p"/></svg>',
        b'<svg><use href="//example.org/image.svg#p"/></svg>',
        b'<svg><use href="relative.svg#p"/></svg>',
        b'<svg xmlns:xlink="http://www.w3.org/1999/xlink"><use xlink:href="file:///private/p"/></svg>',
        b'<svg xml:base="https://example.org/"><use href="#p"/></svg>',
        b'<svg xmlns:x="https://example.org/attrs" x:href="#p"/>',
        b'<svg><style type="text/xsl">path{fill:red}</style></svg>',
        b'<svg><style>@import "https://example.org/style.css";</style></svg>',
        b"<svg><style>@font-face{font-family:X;src:url(https://example.org/font)}</style></svg>",
        b"<svg><style>path{fill:url(https://example.org/paint)}</style></svg>",
        b'<svg><path style="fill:URL(\'data:image/png;base64,AAAA\')"/></svg>',
        b'<svg><path fill="url(relative.svg#paint)"/></svg>',
        b'<svg><path filter="url(file:///private/paint)"/></svg>',
        b'<svg color-profile="url(https://example.org/profile.icc)"/>',
        b'<svg><path style="fill:u\\72l(https://example.org/paint)"/></svg>',
        b'<svg><path style="fill:u/**/rl(https://example.org/paint)"/></svg>',
        b'<svg><path style="fill:url/**/(https://example.org/paint)"/></svg>',
        b'<svg><path style="fill:&#117;rl(https://example.org/paint)"/></svg>',
        b'<svg><path style="fill:image(\'https://example.org/raster.png\')"/></svg>',
        b'<svg><path style="fill:expression(private-provider-output)"/></svg>',
        b'<svg><path style="fill:attr(data-url url)" data-url="https://example.org/paint"/></svg>',
        b'<svg><path style="animation:spin 1s infinite"/></svg>',
        b'<svg><path style="transition/**/:fill 1s"/></svg>',
        b"<svg><style>path{fill:red}/* unclosed</style></svg>",
        b'<svg><path style="fill:url(#unterminated"/></svg>',
    ],
)
def test_svg_refuses_malformed_active_or_external_content_without_leaking(data: bytes) -> None:
    source = _provider_source(data)
    with pytest.raises(DeliveryError) as error:
        decode_svg_source(source)
    diagnostic = str(error.value)
    assert "private-provider-output" not in diagnostic
    assert source not in diagnostic
    assert "<svg" not in diagnostic
    assert "https://" not in diagnostic
    assert "file:///" not in diagnostic


def test_svg_reuses_the_ten_mebibyte_decoding_bound() -> None:
    oversized_source = "base64://" + "A" * (((IMAGE_FETCH_MAX_BYTES + 2) // 3) * 4 + 4)
    with pytest.raises(DeliveryError, match="size limit"):
        decode_svg_source(oversized_source)


@pytest.mark.asyncio
async def test_svg_file_is_unconfirmed_generation_local_and_not_an_image_asset(tmp_path: Path) -> None:
    native = _Session()
    session = cast(Session, native)
    state = DeliveryState()
    provenance = ImageProvenance(kind="generated")
    inputs = ImageInputs(attachment_root=tmp_path / "audit")
    inputs.bind_session(session)
    send_msg = cast(Any, register_send_msg(cast(Any, _Dispatcher()), SendMsgToolContext(_no_participant)))
    try:
        with (
            llm_chat_delivery_scope(state),
            image_inputs_scope(inputs),
            media_intent_scope(MediaIntent(media_requested=True)) as requirements,
        ):
            async with prepared_media_scope():
                prepared = prepare_svg_file(session, _SVG, tool_name="generate_image", provenance=provenance)
                media_ref = str(prepared["media_ref"])
                item, = resolve_media(session, [media_ref])
                assert prepared["status"] == "prepared"
                assert prepared["kind"] == "file"
                assert prepared["output_format"] == "svg"
                assert prepared["mime"] == "image/svg+xml"
                assert prepared["filename"] == "generated.svg"
                assert "image_ref" not in prepared
                assert "resource_ref" not in prepared
                assert type(item.element) is File
                assert item.element.title == "generated.svg"
                header, _, payload = item.element.src.partition(",")
                assert header == "data:image/svg+xml;base64"
                assert base64.b64decode(payload, validate=True) == _SVG
                assert item.byte_count == len(_SVG)
                assert item.provenance is provenance
                assert not item.consumed
                assert not item.confirmed
                assert item.image_ref == item.resource_ref == ""
                assert not requirements.confirmed
                assert inputs.source_count("generated") == 0
                assert inputs.input_views() == []
                assert list(tmp_path.iterdir()) == []
                assert native.sent == state.delivered_texts == []
                assert state.delivery_attempts == state.confirmed_deliveries == state.confirmed_media_deliveries == 0
                assert state.media_messages == 0
                assert list_prepared_media()[0]["media_ref"] == media_ref
                with pytest.raises(DeliveryError, match="another conversation"):
                    resolve_media(cast(Session, _Session(user="other-user")), [media_ref])
                with pytest.raises(DeliveryError, match="standalone"):
                    await send_msg(
                        session,
                        [{"type": "text", "text": "SVG"}, {"type": "media", "media_ref": media_ref}],
                    )
                assert native.sent == []
                assert state.delivery_attempts == state.media_messages == 0
                assert resolve_media(session, [media_ref])[0] is item
            with pytest.raises(DeliveryError, match="active generation"):
                resolve_media(session, [media_ref])
            async with prepared_media_scope():
                assert list_prepared_media() == []
                with pytest.raises(DeliveryError, match="unavailable, expired"):
                    resolve_media(session, [media_ref])
    finally:
        await inputs.aclose()


@pytest.mark.asyncio
async def test_svg_preparation_validates_public_byte_entry_before_storing() -> None:
    session = cast(Session, _Session())
    with llm_chat_delivery_scope(DeliveryState()):
        async with prepared_media_scope():
            for data in (b'<svg onload="private-provider-output"/>', b"not XML", b" " * (IMAGE_FETCH_MAX_BYTES + 1)):
                with pytest.raises(DeliveryError):
                    prepare_svg_file(session, data, tool_name="generate_image", provenance=None)
                assert list_prepared_media() == []


def _animated_gif() -> bytes:
    with PillowImage.new("RGB", (16, 16), "red") as first, PillowImage.new("RGB", (16, 16), "blue") as second:
        output = BytesIO()
        first.save(output, format="GIF", save_all=True, append_images=[second], duration=[100, 200], loop=0, disposal=2)
        return output.getvalue()


@pytest.mark.asyncio
async def test_real_two_frame_gif_survives_response_and_image_preparation_unchanged() -> None:
    original = _animated_gif()
    response = {"data": [{"b64_json": base64.b64encode(original).decode("ascii")}]}
    native = _Session()
    session = cast(Session, native)
    state = DeliveryState()
    provenance = ImageProvenance(kind="generated")
    decoded = await image_response_bytes(session, response, output_format="gif")
    assert decoded == original
    with llm_chat_delivery_scope(state):
        async with prepared_media_scope():
            prepared = await prepare_image_bytes(
                session, decoded, warn=lambda _: None, tool_name="generate_image", provenance=provenance
            )
            item, = resolve_media(session, [str(prepared["media_ref"])])
            assert prepared["kind"] == "image"
            assert type(item.element) is Image
            header, _, payload = item.element.src.partition(",")
            assert header == "data:image/gif;base64"
            retained = base64.b64decode(payload, validate=True)
            assert retained == original
            assert item.byte_count == len(original)
            assert item.provenance is provenance
            assert not item.confirmed
            assert not item.consumed
            assert native.sent == state.delivered_texts == []
            assert state.delivery_attempts == state.confirmed_media_deliveries == state.media_messages == 0
            with PillowImage.open(BytesIO(retained)) as animation:
                assert animation.format == "GIF"
                assert animation.n_frames == 2
                assert animation.info["loop"] == 0
                assert animation.info["duration"] == 100
                assert animation.convert("RGB").getpixel((0, 0)) == (255, 0, 0)
                animation.seek(1)
                assert animation.info["duration"] == 200
                assert animation.convert("RGB").getpixel((0, 0)) == (0, 0, 255)


@pytest.mark.asyncio
async def test_requested_animation_rejects_a_static_png_response() -> None:
    output = BytesIO()
    with PillowImage.new("RGB", (16, 16), "blue") as image:
        image.save(output, format="PNG")
    response = {"data": [{"b64_json": base64.b64encode(output.getvalue()).decode("ascii")}]}
    with pytest.raises(DeliveryError):
        await image_response_bytes(cast(Session, _Session()), response, output_format="gif")
