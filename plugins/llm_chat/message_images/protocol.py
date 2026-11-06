"""On-demand native image reads, with exact body matching and bounded egress."""

from __future__ import annotations

from typing import TYPE_CHECKING, Protocol
from urllib.parse import unquote, urlsplit
from collections.abc import Iterable

from satori import LoginStatus, MessageObject
from aiohttp import ClientSession, ClientTimeout
from arclet.entari import Entari
from satori.parser import Element as RawElement, parse

from .source import MessageImageSource
from ..web.policy import URL_MAX_CHARS, normalize_public_url
from ..core.image_source import IMAGE_FETCH_TIMEOUT, IMAGE_FETCH_MAX_BYTES, _decode_inline_base64, raw_to_image_data_url
from ..web.reference_capture import _fetch_public_direct_image
from ..conversation_journal.projection import project, incoming_message_elements

if TYPE_CHECKING:
    from satori.client import Account

_MAX_IMAGES = 32
_MIMES = frozenset({"image/jpeg", "image/png", "image/webp", "image/gif"})
_LEAVES = frozenset({"text", "quote", "at", "audio", "video", "file"})
_INLINE_HEADERS = frozenset(f"data:{mime};base64" for mime in _MIMES)


class AccountResolver(Protocol):
    def __call__(self, platform: str, account_id: str) -> Account | None: ...


class ImageDownloader(Protocol):
    async def __call__(self, account: Account, source_url: str) -> bytes | None: ...


def _live(account: Account) -> bool:
    if account.connected.is_set():
        return True
    server = getattr(account.protocol, "server", None)
    if server is None:
        return False
    from entari_plugin_server.patch import DirectAdapterServer

    return isinstance(server, DirectAdapterServer) and account.self_info.status == LoginStatus.ONLINE


def _resolve_account(platform: str, account_id: str) -> Account | None:
    matches = [
        account
        for account in Entari.current().accounts.values()
        if account.platform == platform and account.self_id == account_id and _live(account)
    ]
    return matches[0] if len(matches) == 1 else None


def _valid_source(source: MessageImageSource) -> bool:
    return (
        type(source.scope_id) is int
        and source.scope_id > 0
        and type(source.revision) is int
        and source.revision > 0
        and type(source.index) is int
        and type(source.image_count) is int
        and 0 <= source.index < min(source.image_count, _MAX_IMAGES)
        and all(
            isinstance(value, str) and value
            for value in (
                source.message_ref,
                source.platform,
                source.account_id,
                source.channel_id,
                source.native_message_id,
                source.speaker_id,
                source.fingerprint,
            )
        )
        and source.direction in {"incoming", "outgoing"}
        and (source.speaker_id == source.account_id) == (source.direction == "outgoing")
    )


def _image_sources(elements: Iterable[object]) -> list[str]:
    sources: list[str] = []

    def walk(items: Iterable[object]) -> None:
        for element in items:
            if len(sources) >= _MAX_IMAGES:
                return
            tag = element.tag() if isinstance(element, RawElement) else getattr(element, "tag", "")
            if tag in {"img", "image"}:
                value = element.attrs.get("src") if isinstance(element, RawElement) else getattr(element, "src", "")
                sources.append(value if isinstance(value, str) else "")
            elif tag not in _LEAVES:
                walk(getattr(element, "children", ()) or ())

    walk(elements)
    return sources


def _matching_image(message: MessageObject, source: MessageImageSource) -> str | None:
    if message.id != source.native_message_id:
        return None
    if message.channel is not None and message.channel.id != source.channel_id:
        return None
    users = (message.user, getattr(message.member, "user", None))
    if any(user is not None and user.id != source.speaker_id for user in users):
        return None
    if source.direction == "incoming":
        elements, reply_to = incoming_message_elements(message)
        projection = project(elements, reply_to=reply_to)
    else:
        # Confirmed receipts use the raw protocol projection, not event content.
        elements = parse(message.content)
        projection = project(elements)
    if (
        projection.fingerprint != source.fingerprint
        or projection.image_count != source.image_count
        or projection.reply_to_native_id != source.reply_to_native_id
    ):
        return None
    sources = _image_sources(elements)
    return sources[source.index] if source.index < len(sources) else None


def _resource_kind(account: Account, url: str) -> str | None:
    if not url or len(url) > ((IMAGE_FETCH_MAX_BYTES + 2) // 3) * 4 + 256:
        return None
    if url.startswith("data:"):
        header, separator, _ = url.partition(",")
        return "inline" if separator and header.casefold() in _INLINE_HEADERS else None
    if url.startswith("base64://"):
        return "inline"
    if len(url) > URL_MAX_CHARS or any(ord(char) < 32 or char == "\\" for char in url):
        return None
    if url.startswith("internal:"):
        # The server unquotes once and dispatches by platform/self_id. Never let
        # a message choose another login, a local path, or a traversal target.
        decoded = unquote(url)
        prefix = f"internal:{account.platform}/{account.self_id}/"
        if not decoded.startswith(prefix):
            return None
        path = decoded[len(prefix) :]
        if (
            not path
            or any(part in {"", ".", ".."} for part in path.split("/"))
            or any(ord(char) < 32 or char == "\\" for char in decoded)
            or "%" in decoded
        ):
            return None
        return "proxy"
    parsed = urlsplit(url)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username or parsed.password:
        return None
    for prefix in account.proxy_urls:
        advertised = urlsplit(prefix)
        if (
            url.startswith(prefix)
            and advertised.scheme in {"http", "https"}
            and (parsed.scheme, parsed.hostname, parsed.port)
            == (advertised.scheme, advertised.hostname, advertised.port)
            and not advertised.username
            and not advertised.password
        ):
            decoded_path = unquote(parsed.path)
            if (
                any(part in {".", ".."} for part in decoded_path.split("/"))
                or any(ord(char) < 32 or char == "\\" for char in decoded_path)
                or "%" in decoded_path
            ):
                return None
            return "proxy"
    normalize_public_url(url)
    return "public"


async def _download(account: Account, source_url: str) -> bytes | None:
    kind = _resource_kind(account, source_url)
    if kind == "inline":
        payload = source_url.partition(",")[2] if source_url.startswith("data:") else source_url[9:]
        return _decode_inline_base64(payload)
    if kind == "public":
        result = await _fetch_public_direct_image(source_url)
        return result[0] if result is not None else None
    if kind != "proxy":
        return None
    # Reuse native routing, not the framework's unbounded download/read method.
    # Only the configured API origin is trusted to serve a native proxy route.
    endpoint = account.ensure_url(source_url)
    base = account.config.api_base
    if (
        endpoint.origin() != base.origin()
        or not endpoint.path.startswith(base.path.rstrip("/") + "/proxy/")
        or endpoint.user is not None
        or endpoint.password is not None
    ):
        return None
    async with ClientSession(
        timeout=ClientTimeout(total=IMAGE_FETCH_TIMEOUT), trust_env=False, auto_decompress=True
    ) as client:
        async with client.get(endpoint, allow_redirects=False) as response:
            if not 200 <= response.status < 300:
                return None
            if response.content_length is not None and response.content_length > IMAGE_FETCH_MAX_BYTES:
                return None
            content_type = response.headers.get("Content-Type", "").partition(";")[0].strip().casefold()
            if content_type and content_type not in _MIMES | {"application/octet-stream"}:
                return None
            body = bytearray()
            async for chunk in response.content.iter_chunked(64 * 1024):
                if len(body) + len(chunk) > IMAGE_FETCH_MAX_BYTES:
                    return None
                body.extend(chunk)
            return bytes(body)


async def fetch_message_image(
    source: MessageImageSource,
    *,
    account_resolver: AccountResolver | None = None,
    downloader: ImageDownloader | None = None,
) -> tuple[bytes, str] | None:
    """Read one exact authorized snapshot; ordinary failures are unavailable.

    No fallback to a newer body, quote, forward, audit, model, or send is allowed.
    Fingerprints include transport URL digests: an expired/rotated URL cannot
    establish an uncached old revision, even if the visible text is unchanged.
    The caller owns journal reauthorization and the total operation deadline.
    """
    try:
        if not _valid_source(source):
            return None
        account = (account_resolver or _resolve_account)(source.platform, source.account_id)
        if (
            account is None
            or account.platform != source.platform
            or account.self_id != source.account_id
            or not _live(account)
        ):
            return None
        message = await account.protocol.message_get(source.channel_id, source.native_message_id)
        if not isinstance(message, MessageObject):
            return None
        url = _matching_image(message, source)
        if url is None or _resource_kind(account, url) is None:
            return None
        data = await (downloader or _download)(account, url)
        if not isinstance(data, bytes) or not data or len(data) > IMAGE_FETCH_MAX_BYTES:
            return None
        data_url = raw_to_image_data_url(data[:256])
        mime = data_url[5:].partition(";")[0].casefold() if data_url else ""
        return (data, mime) if mime in _MIMES else None
    except Exception:
        # Do not expose native failures, URLs, bodies, or credentials. In Python
        # 3.11 CancelledError is a BaseException and deliberately passes through.
        return None
