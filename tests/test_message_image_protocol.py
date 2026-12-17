"""Exact journal-image reads through real native parsing and isolated transports."""

from __future__ import annotations

from copy import deepcopy
import zlib
import base64
import socket
import struct
from pathlib import Path
from datetime import datetime
from dataclasses import replace
from collections.abc import AsyncIterator

import pytest
from satori import User, Event, Login, LoginStatus, MessageObject
from satori.const import Api
from arclet.entari import MessageCreatedEvent
from satori.client import Account, ApiInfo
from arclet.entari.config import EntariConfig
from arclet.entari.session import EntariProtocol

if not hasattr(EntariConfig, "instance"):
    EntariConfig.instance = EntariConfig.load(Path(__file__).resolve().parents[1] / "entari.full.example.yml")

from plugins.llm_chat.web import reference_capture
from plugins.llm_chat.message_images import protocol
from plugins.llm_chat.core.image_source import IMAGE_FETCH_MAX_BYTES
from plugins.llm_chat.web.public_resolver import PublicResolver
from plugins.llm_chat.message_images.source import MessageImageSource
from plugins.llm_chat.web.screenshot_models import WebScreenshotError
from plugins.llm_chat.conversation_journal.projection import project, receipt_projection


def pixel(red: int, green: int, blue: int) -> bytes:
    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))

    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0))
        + chunk(b"IDAT", zlib.compress(bytes((0, red, green, blue))))
        + chunk(b"IEND", b"")
    )


RED, BLUE = pixel(255, 0, 0), pixel(0, 0, 255)


def inline(data: bytes) -> str:
    return "data:image/png;base64," + base64.b64encode(data).decode("ascii")


def native_message(content: str) -> dict:
    return {
        "id": "native-1",
        "content": content,
        "channel": {"id": "room-1", "type": 0},
        "user": {"id": "alice"},
        "member": {"user": {"id": "alice"}},
    }


class IsolatedProtocol(EntariProtocol):
    """Replace only native API I/O; inherited message_get parses real Satori input."""

    def __init__(self, account):
        super().__init__(account)
        self.response = native_message(f'<img src="{inline(RED)}"/>')
        self.calls = []
        self.failure = None
        self.wait = None
        self.entered = None

    async def call_api(self, action, params=None, multipart=False, method="POST"):
        assert action == Api.MESSAGE_GET, "Image reads must never send or call a model"
        assert multipart is False
        assert method == "POST"
        self.calls.append(dict(params))
        if self.entered is not None:
            self.entered.set()
        if self.wait is not None:
            await self.wait.wait()
        if self.failure is not None:
            raise self.failure
        return deepcopy(self.response)


@pytest.fixture
async def accounts() -> AsyncIterator:
    opened = []

    def create(*, platform="onebot", account_id="bot", proxy_urls=()):
        account = Account(
            Login(sn=0, platform=platform, user=User(id=account_id), status=LoginStatus.ONLINE),
            ApiInfo(host="127.0.0.1", port=5140),
            list(proxy_urls),
            IsolatedProtocol,
        )
        account.connected.set()
        opened.append(account)
        return account

    try:
        yield create
    finally:
        for account in opened:
            await account.protocol.session.close()


def source_for(account, *, index=0, direction="incoming", **changes) -> MessageImageSource:
    message = MessageObject.parse(deepcopy(account.protocol.response))
    if direction == "incoming":
        event = MessageCreatedEvent(
            account,
            Event(
                type="message-created",
                timestamp=datetime(2026, 11, 3),
                login=account.self_info,
                channel=message.channel,
                user=message.user,
                message=message,
            ),
        )
        projection = project(event.content, reply_to=event.quote.id if event.quote is not None else "")
    else:
        projection = receipt_projection(message.content)
    source = MessageImageSource(
        scope_id=1,
        message_ref="message-native-1",
        revision=3,
        index=index,
        platform=account.platform,
        account_id=account.self_id,
        channel_id="room-1",
        native_message_id="native-1",
        speaker_id="alice" if direction == "incoming" else account.self_id,
        direction=direction,
        fingerprint=projection.fingerprint,
        image_count=projection.image_count,
        reply_to_native_id=projection.reply_to_native_id,
    )
    return replace(source, **changes)


async def read(account, source, *, downloader=None):
    return await protocol.fetch_message_image(
        source, account_resolver=lambda platform, account_id: account, downloader=downloader
    )


@pytest.mark.parametrize("platform", ["onebot", "milky"])
async def test_native_message_image_positions_preserve_distinct_original_bytes(accounts, platform):
    account = accounts(platform=platform)
    url = inline(BLUE)
    sticker = (
        f'<onebot:mface url="{url}"/>' if platform == "onebot"
        else f'<qq:sticker src="{url}"><img src="{url}"/></qq:sticker>'
    )
    account.protocol.response = native_message(
        f'<quote id="quoted"><img src="{inline(BLUE)}"/></quote>'
        f'<img src="{inline(RED)}"/><b>{sticker}</b>'
    )
    first, second = source_for(account), source_for(account, index=1)
    assert first.image_count == second.image_count == 2
    assert first.reply_to_native_id == "quoted"
    assert await read(account, first) == (RED, "image/png")
    assert await read(account, second) == (BLUE, "image/png")
    assert account.protocol.calls == [
        {"channel_id": "room-1", "message_id": "native-1"},
        {"channel_id": "room-1", "message_id": "native-1"},
    ]


async def test_native_receipt_projection_keeps_reply_marker_but_excludes_quote_pixels(accounts):
    account = accounts()
    account.protocol.response = native_message(
        f'<quote id="quoted"><img src="{inline(RED)}"/></quote><onebot:mface url="{inline(BLUE)}"/>'
    )
    account.protocol.response["user"] = {"id": "bot"}
    account.protocol.response["member"] = {"user": {"id": "bot"}}
    source = source_for(account, direction="outgoing")
    assert source.image_count == 1
    assert await read(account, source) == (BLUE, "image/png")
    assert await read(account, replace(source, reply_to_native_id="different")) is None


@pytest.mark.parametrize("mutation", ["message", "channel", "sender", "member", "body", "image", "quote"])
async def test_changed_native_identity_or_projection_is_unavailable_before_download(accounts, mutation):
    account = accounts()
    source = source_for(account)
    if mutation == "message":
        account.protocol.response["id"] = "different-message"
    elif mutation == "channel":
        account.protocol.response["channel"]["id"] = "different-room"
    elif mutation == "sender":
        account.protocol.response["user"]["id"] = "mallory"
    elif mutation == "member":
        account.protocol.response["member"]["user"]["id"] = "mallory"
    elif mutation == "body":
        account.protocol.response["content"] += "edited text"
    elif mutation == "image":
        account.protocol.response["content"] = f'<img src="{inline(BLUE)}"/>'
    else:
        account.protocol.response["content"] = '<quote id="changed"/>' + account.protocol.response["content"]

    async def forbidden(*args):
        pytest.fail("Mismatched native identity must not start a resource read")

    assert await read(account, source, downloader=forbidden) is None


@pytest.mark.parametrize(
    "changes",
    [
        {"scope_id": 0},
        {"scope_id": True},
        {"revision": 0},
        {"revision": True},
        {"index": -1},
        {"index": True},
        {"index": 1},
        {"index": 32},
        {"image_count": 0},
        {"image_count": 2},
        {"fingerprint": "old-body"},
        {"platform": "other-platform"},
        {"account_id": "other-account"},
        {"channel_id": "other-room"},
        {"speaker_id": "other-speaker"},
        {"direction": "outgoing"},
    ],
)
async def test_invalid_scope_snapshot_and_revision_body_cannot_substitute_a_resource(accounts, changes):
    account = accounts()
    assert await read(account, replace(source_for(account), **changes)) is None


async def test_same_visible_text_with_rotated_transport_url_does_not_establish_old_revision(accounts):
    account = accounts()
    account.protocol.response = native_message('<img src="https://cdn.example.org/image.png?expires=1"/>')
    source = source_for(account)
    account.protocol.response["content"] = '<img src="https://cdn.example.org/image.png?expires=2"/>'
    newer = source_for(account)
    assert newer.image_count == source.image_count
    assert newer.fingerprint != source.fingerprint
    assert await read(account, source) is None


async def test_native_missing_optional_identity_uses_exact_scoped_message_get(accounts):
    account = accounts()
    source = source_for(account)
    for key in ("channel", "user", "member"):
        account.protocol.response.pop(key)
    assert await read(account, source) == (RED, "image/png")


async def test_image_limit_does_not_shift_positions_or_treat_forward_ids_as_fetches(accounts):
    account = accounts()
    account.protocol.response = native_message(
        '<message id="arbitrary-forward"/>' + f'<img src="{inline(RED)}"/>' * 32 + f'<img src="{inline(BLUE)}"/>'
    )
    source = source_for(account, index=31)
    assert source.image_count == 33
    assert await read(account, source) == (RED, "image/png")
    assert await read(account, replace(source, index=32)) is None
    assert account.protocol.calls == [{"channel_id": "room-1", "message_id": "native-1"}]


async def test_missing_account_disconnected_message_and_resource_are_safe_unavailability(accounts, caplog):
    account = accounts()
    source = source_for(account)
    assert await protocol.fetch_message_image(source, account_resolver=lambda *args: None) is None
    assert account.protocol.calls == []
    account.connected.clear()
    assert await read(account, source) is None
    assert account.protocol.calls == []
    account.connected.set()
    account.protocol.failure = RuntimeError("secret-body https://private.invalid/?token=hidden")
    assert await read(account, source) is None
    account.protocol.failure = None
    account.protocol.response = None
    assert await read(account, source) is None
    account.protocol.response = native_message(f'<img src="{inline(RED)}"/>')

    async def failed_download(*args):
        raise RuntimeError("secret-source https://private.invalid/?token=hidden")

    assert await read(account, source, downloader=failed_download) is None
    assert "secret-" not in caplog.text
    assert "private.invalid" not in caplog.text


async def test_online_direct_adapter_does_not_require_connected_event(accounts):
    from entari_plugin_server.patch import DirectAdapterServer

    account = accounts()
    account.connected.clear()
    account.protocol.server = DirectAdapterServer()
    assert await read(account, source_for(account)) == (RED, "image/png")
    account.self_info.status = LoginStatus.OFFLINE
    assert await read(account, source_for(account)) is None


@pytest.mark.parametrize(
    "url",
    [
        "file:///etc/passwd",
        "C:/private/image.png",
        "http://127.0.0.1/image.png",
        "http://[::1]/image.png",
        "http://169.254.169.254/latest/meta-data",
        "http://192.168.1.1/image.png",
        "https://localhost/image.png",
        "https://cdn.local/image.png",
        "http://2130706433/image.png",
        "https://user:password@cdn.example.org/image.png",
        "data:image/svg+xml;base64,PHN2Zy8+",
        "internal:onebot/other-bot/image/1",
        "internal:other-platform/bot/image/1",
        "internal:onebot/bot/../secret",
        "internal:onebot/bot/%2e%2e/secret",
        "internal:onebot/bot/path\\secret",
    ],
)
async def test_untrusted_resource_urls_never_reach_even_an_injected_downloader(accounts, url):
    account = accounts()
    account.protocol.response = native_message(f'<img src="{url}"/>')

    async def forbidden(*args):
        pytest.fail("Unsafe URLs must be rejected before transport I/O")

    assert await read(account, source_for(account), downloader=forbidden) is None


@pytest.mark.parametrize(
    "data",
    [b"", b"<svg xmlns='http://www.w3.org/2000/svg'/>", b"<html>bad</html>", RED + b"x" * IMAGE_FETCH_MAX_BYTES],
    ids=["empty", "svg", "html", "oversized"],
)
async def test_injected_download_bytes_still_require_supported_mime_and_bounded_size(accounts, data):
    account = accounts()
    account.protocol.response = native_message('<img src="https://cdn.example.org/image.png"/>')

    async def download(native_account, url):
        assert native_account is account
        assert url == "https://cdn.example.org/image.png"
        return data

    assert await read(account, source_for(account), downloader=download) is None


async def test_inline_source_is_decoded_strictly_and_size_bounded(accounts):
    account = accounts()
    for url in ("data:image/png;base64,%%%", "base64://%%%", inline(RED + b"x" * IMAGE_FETCH_MAX_BYTES)):
        account.protocol.response = native_message(f'<img src="{url}"/>')
        assert await read(account, source_for(account)) is None


class HTTPResponse:
    def __init__(self, chunks=(RED,), *, status=200, mime="image/png", length=None, location=None):
        self.status = status
        self.content_length = length
        self.headers = {"Content-Type": mime}
        if location is not None:
            self.headers["Location"] = location
        self.content = self
        self.chunks = chunks
        self.consumed = 0

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        pass

    async def iter_chunked(self, size):
        assert size == 64 * 1024
        for chunk in self.chunks:
            self.consumed += 1
            yield chunk

    async def read(self):
        pytest.fail("Image transport must consume bounded chunks, not an aggregate body")


class IsolatedHTTP:
    def __init__(self, responses):
        self.responses = iter(responses)
        self.options = []
        self.requests = []

    def __call__(self, **options):
        self.options.append(options)
        return self

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        connector = self.options[-1].get("connector")
        if connector is not None:
            await connector.close()

    def request(self, method, url, **options):
        assert method == "GET"
        assert options["allow_redirects"] is False
        self.requests.append(str(url))
        return next(self.responses)

    def get(self, url, **options):
        return self.request("GET", url, **options)


@pytest.mark.parametrize("url", ["internal:onebot/bot/image/1", "http://adapter.internal/resources/1"])
async def test_native_guarded_proxy_is_streamed_only_at_configured_endpoint(accounts, monkeypatch, url):
    account = accounts(proxy_urls=["http://adapter.internal/resources/"])
    account.protocol.response = native_message(f'<img src="{url}"/>')
    http = IsolatedHTTP([HTTPResponse((RED[:10], RED[10:]))])
    monkeypatch.setattr(protocol, "ClientSession", http)
    assert await read(account, source_for(account)) == (RED, "image/png")
    assert http.requests == [str(account.ensure_url(url))]
    assert http.options[0]["trust_env"] is False
    assert "headers" not in http.options[0]


@pytest.mark.parametrize(
    "response",
    [
        HTTPResponse(status=302, location="http://127.0.0.1/private"),
        HTTPResponse(status=404),
        HTTPResponse(length=IMAGE_FETCH_MAX_BYTES + 1),
        HTTPResponse(mime="text/html"),
        HTTPResponse((b"not an image",)),
    ],
)
async def test_native_proxy_rejects_redirects_status_mime_and_declared_size(accounts, monkeypatch, response):
    account = accounts()
    account.protocol.response = native_message('<img src="internal:onebot/bot/image/1"/>')
    http = IsolatedHTTP([response])
    monkeypatch.setattr(protocol, "ClientSession", http)
    assert await read(account, source_for(account)) is None
    assert len(http.requests) == 1


async def test_native_proxy_stream_stops_at_size_limit_before_remaining_body(accounts, monkeypatch):
    account = accounts()
    account.protocol.response = native_message('<img src="internal:onebot/bot/image/1"/>')
    response = HTTPResponse((b"x" * IMAGE_FETCH_MAX_BYTES, b"y", BLUE))
    monkeypatch.setattr(protocol, "ClientSession", IsolatedHTTP([response]))
    assert await read(account, source_for(account)) is None
    assert response.consumed == 2


async def test_proxy_advertisement_cannot_match_a_different_origin(accounts):
    account = accounts(proxy_urls=["http://127.0.0.1"])
    account.protocol.response = native_message('<img src="http://127.0.0.1.evil.local/image.png"/>')
    assert await read(account, source_for(account)) is None


async def test_existing_public_transport_rejects_private_redirect_before_second_request(accounts, monkeypatch):
    account = accounts()
    account.protocol.response = native_message('<img src="https://cdn.example.org/image.png"/>')
    http = IsolatedHTTP([HTTPResponse(status=302, location="http://127.0.0.1/secret")])
    monkeypatch.setattr(reference_capture, "ClientSession", http)
    assert await read(account, source_for(account)) is None
    assert http.requests == ["https://cdn.example.org/image.png"]
    assert http.options[0].get("trust_env", False) is False


async def test_existing_public_transport_streams_and_sniffs_original_bytes(accounts, monkeypatch):
    account = accounts()
    account.protocol.response = native_message('<img src="https://cdn.example.org/image.png"/>')
    http = IsolatedHTTP([HTTPResponse((BLUE[:10], BLUE[10:]), mime="application/octet-stream")])
    monkeypatch.setattr(reference_capture, "ClientSession", http)
    assert await read(account, source_for(account)) == (BLUE, "image/png")
    assert http.requests == ["https://cdn.example.org/image.png"]


async def test_shared_public_dns_validation_rejects_mixed_public_and_private_answers():
    async def lookup(host, port, family):
        return [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("1.1.1.1", port)),
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", port)),
        ]

    resolver = PublicResolver(lookup)
    with pytest.raises(WebScreenshotError, match="non-public address"):
        await resolver.resolve("cdn.example.org", 443, socket.AF_UNSPEC)
    await resolver.close()


@pytest.mark.parametrize("stage", ["native", "download"])
async def test_cancellation_propagates_without_retry_or_send(accounts, stage):
    import asyncio

    account = accounts()
    entered, release = asyncio.Event(), asyncio.Event()
    downloader = None
    if stage == "native":
        account.protocol.entered, account.protocol.wait = entered, release
    else:

        async def download(native_account, url):
            entered.set()
            await release.wait()
            return RED

        downloader = download
    task = asyncio.create_task(read(account, source_for(account), downloader=downloader))
    try:
        await entered.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    finally:
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
    assert account.protocol.calls == [{"channel_id": "room-1", "message_id": "native-1"}]


@pytest.mark.parametrize(
    ("image_format", "mime"),
    [("JPEG", "image/jpeg"), ("PNG", "image/png"), ("WEBP", "image/webp"), ("GIF", "image/gif")],
)
async def test_supported_native_formats_return_exact_bytes_and_sniffed_mime(accounts, image_format, mime):
    from io import BytesIO

    from PIL import Image

    output = BytesIO()
    Image.new("RGB", (1, 1), (23, 45, 67)).save(output, format=image_format)
    data = output.getvalue()
    url = f"data:{mime};base64," + base64.b64encode(data).decode("ascii")
    account = accounts()
    account.protocol.response = native_message(f'<img src="{url}"/>')
    assert await read(account, source_for(account)) == (data, mime)


async def test_default_resolver_uses_exact_live_platform_and_account_and_rejects_ambiguity(accounts, monkeypatch):
    from types import SimpleNamespace

    wrong_platform = accounts(platform="other-platform")
    wrong_account = accounts(account_id="other-bot")
    matching = accounts()
    app = SimpleNamespace(accounts={"a": wrong_platform, "b": wrong_account, "c": matching})
    monkeypatch.setattr(protocol.Entari, "current", classmethod(lambda cls: app))
    source = source_for(matching)
    assert await protocol.fetch_message_image(source) == (RED, "image/png")
    assert wrong_platform.protocol.calls == wrong_account.protocol.calls == []
    assert matching.protocol.calls == [{"channel_id": "room-1", "message_id": "native-1"}]
    app.accounts["duplicate"] = accounts()
    assert await protocol.fetch_message_image(source) is None
    assert len(matching.protocol.calls) == 1


@pytest.mark.parametrize(
    "response",
    [
        HTTPResponse(mime="text/html"),
        HTTPResponse(length=IMAGE_FETCH_MAX_BYTES + 1),
        HTTPResponse((RED, b"x" * IMAGE_FETCH_MAX_BYTES, BLUE)),
    ],
)
async def test_existing_public_transport_rejects_mime_and_declared_or_streamed_overflow(
    accounts, monkeypatch, response
):
    account = accounts()
    account.protocol.response = native_message('<img src="https://cdn.example.org/image.png"/>')
    http = IsolatedHTTP([response])
    monkeypatch.setattr(reference_capture, "ClientSession", http)
    assert await read(account, source_for(account)) is None
    assert len(http.requests) == 1
    assert response.consumed <= 2


@pytest.mark.parametrize("path", ["../secret", "%2e%2e/secret", "%252e%252e/secret", "path%5csecret"])
async def test_advertised_private_proxy_cannot_escape_its_native_path(accounts, path):
    account = accounts(proxy_urls=["http://adapter.internal/resources/"])
    url = "http://adapter.internal/resources/" + path
    account.protocol.response = native_message(f'<img src="{url}"/>')

    async def forbidden(*args):
        pytest.fail("A native proxy advertisement must not permit path traversal")

    assert await read(account, source_for(account), downloader=forbidden) is None


async def test_native_addressed_body_matches_immutable_projection_not_a_stripped_legacy_snapshot(accounts):
    account = accounts()
    image = f'<img src="{inline(RED)}"/>'
    account.protocol.response = native_message('<at id="bot"/>  ' + image)
    source = source_for(account)
    assert await read(account, source) == (RED, "image/png")
    stripped = replace(source, fingerprint=receipt_projection(image).fingerprint)
    assert await read(account, stripped) is None
