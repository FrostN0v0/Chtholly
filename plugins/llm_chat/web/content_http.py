"""Bounded, DNS-pinned reads; every HTTP redirect is checked before use."""

from __future__ import annotations

import json
import socket
from typing import Any
import asyncio
from dataclasses import dataclass
from urllib.parse import urljoin
from collections.abc import Mapping, Callable

from aiohttp import ClientError, ClientSession, ClientTimeout, TCPConnector

from .policy import WebAccessError, normalize_public_url
from .public_resolver import PublicResolver
from .screenshot_models import WebScreenshotError

RedirectPolicy = Callable[[str], str]
_REDIRECTS = {301, 302, 303, 307, 308}


@dataclass(frozen=True, slots=True)
class PublicResponse:
    url: str
    status: int
    mime: str
    charset: str | None
    body: bytes

    def json_object(self) -> dict[str, Any]:
        try:
            payload = json.loads(self.body)
        except (ValueError, RecursionError) as exc:
            raise WebAccessError("The source returned invalid structured content") from exc
        if not isinstance(payload, dict):
            raise WebAccessError("The source returned invalid structured content")
        return payload


async def fetch_public(
    url: str,
    *,
    max_bytes: int,
    timeout: float,
    max_redirects: int = 6,
    url_policy: RedirectPolicy = normalize_public_url,
    headers: Mapping[str, str] | None = None,
    accepts: Callable[[str], bool] | None = None,
) -> PublicResponse:
    current = url_policy(url)
    connector = TCPConnector(resolver=PublicResolver(), family=socket.AF_UNSPEC, use_dns_cache=False)
    try:
        async with (
            asyncio.timeout(timeout),
            ClientSession(
                connector=connector, trust_env=False, timeout=ClientTimeout(total=timeout),
                auto_decompress=False, headers={**(headers or {}), "Accept-Encoding": "identity"},
            ) as client,
        ):
            for step in range(max_redirects + 1):
                async with client.get(current, allow_redirects=False) as response:
                    if response.status in _REDIRECTS:
                        target = response.headers.get("Location")
                        if not target or step == max_redirects:
                            raise WebAccessError("The source exceeded the public redirect limit")
                        current = url_policy(urljoin(current, target))
                        continue
                    mime = response.headers.get("Content-Type", "").split(";", 1)[0].strip().casefold()
                    status = response.status
                    if not 200 <= status < 300 or (accepts is not None and not accepts(mime)):
                        return PublicResponse(current, status, mime, response.charset, b"")
                    encoding = response.headers.get("Content-Encoding", "identity").strip().casefold()
                    if encoding not in {"", "identity"}:
                        raise WebAccessError("The source returned unsupported HTTP compression")
                    if response.content_length is not None and response.content_length > max_bytes:
                        raise WebAccessError("The source exceeded the download limit")
                    body = bytearray()
                    async for chunk in response.content.iter_chunked(64 * 1024):
                        if len(body) + len(chunk) > max_bytes:
                            raise WebAccessError("The source exceeded the download limit")
                        body.extend(chunk)
                    return PublicResponse(current, status, mime, response.charset, bytes(body))
    except (ClientError, OSError, TimeoutError, WebScreenshotError, ValueError) as exc:
        raise WebAccessError("The source could not be fetched through the public network policy") from exc
    raise WebAccessError("The source exceeded the public redirect limit")
