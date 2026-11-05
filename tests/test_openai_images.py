"""Wire-level tests for the native OpenAI Images adapters."""

from __future__ import annotations

import json
from email import policy
import base64
from typing import Any
import asyncio
from email.parser import BytesParser

import httpx
from openai import APIStatusError
import pytest

from plugins.llm_chat.tools._openai_images import OpenAIImageAdapterError, edit_image, generate_image

_PNG = b"\x89PNG\r\n\x1a\nprovider-png"
_JPEG = b"\xff\xd8\xffprovider-jpeg"
_RESPONSE = {"created": 1, "data": [{"b64_json": base64.b64encode(_PNG).decode("ascii")}]}


class _TrackingTransport(httpx.AsyncBaseTransport):
    def __init__(self, handler: Any) -> None:
        self._inner = httpx.MockTransport(handler)
        self.calls = 0
        self.closed = False

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        self.calls += 1
        return await self._inner.handle_async_request(request)

    async def aclose(self) -> None:
        self.closed = True
        await self._inner.aclose()


def _multipart_fields(request: httpx.Request) -> list[tuple[str, str | None, str | None, bytes]]:
    content_type = request.headers["content-type"]
    body = request.content
    message = BytesParser(policy=policy.default).parsebytes(
        f"Content-Type: {content_type}\r\n\r\n".encode("ascii") + body
    )
    fields: list[tuple[str, str | None, str | None, bytes]] = []
    for part in message.iter_parts():
        name = part.get_param("name", header="Content-Disposition")
        filename = part.get_filename()
        fields.append((str(name), filename, part.get("Content-Type"), part.get_payload(decode=True) or b""))
    return fields


@pytest.mark.asyncio
async def test_generate_sends_native_json_with_exact_options_and_closes_owned_client() -> None:
    requests: list[httpx.Request] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, json=_RESPONSE, request=request)

    transport = _TrackingTransport(handler)
    response = await generate_image(
        model="openai/gpt-image-2.6-sunburst",
        prompt="a blue fox",
        api_key="test-secret",
        api_base="https://image.example/v1/",
        timeout=12.5,
        n=1,
        max_retries=0,
        size="1536x1024",
        quality="xhigh",
        background="transparent",
        output_format="webp",
        output_compression=0,
        complexity="high",
        organization="org-test",
        default_headers={"X-Default": "yes"},
        extra_headers={"X-Request": "yes"},
        transport=transport,
    )

    assert response.data[0].b64_json == _RESPONSE["data"][0]["b64_json"]
    assert transport.closed
    assert len(requests) == 1
    request = requests[0]
    assert str(request.url) == "https://image.example/v1/images/generations"
    assert request.headers["authorization"] == "Bearer test-secret"
    assert request.headers["x-default"] == "yes"
    assert request.headers["x-request"] == "yes"
    assert request.headers["openai-organization"] == "org-test"
    assert json.loads(request.content) == {
        "model": "gpt-image-2.6-sunburst",
        "prompt": "a blue fox",
        "n": 1,
        "size": "1536x1024",
        "quality": "xhigh",
        "background": "transparent",
        "output_format": "webp",
        "output_compression": 0,
        "complexity": "high",
    }


@pytest.mark.asyncio
async def test_edit_preserves_order_bytes_and_sniffed_mime_in_multipart() -> None:
    requests: list[httpx.Request] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, json=_RESPONSE, request=request)

    transport = _TrackingTransport(handler)
    response = await edit_image(
        model="gpt-image-2.6-sunburst",
        prompt="combine the references",
        image=[_PNG, _JPEG],
        api_key="test-secret",
        api_base="https://image.example/v1",
        max_retries=0,
        quality="max",
        background="opaque",
        output_format="webp",
        output_compression=0,
        complexity="medium",
        transport=transport,
    )

    assert response.data[0].b64_json == _RESPONSE["data"][0]["b64_json"]
    assert transport.closed
    assert len(requests) == 1
    fields = _multipart_fields(requests[0])
    images = [field for field in fields if field[0] == "image[]"]
    assert [(filename, mime, payload) for _, filename, mime, payload in images] == [
        ("image-1.png", "image/png", _PNG),
        ("image-2.jpg", "image/jpeg", _JPEG),
    ]
    values = {name: payload.decode("utf-8") for name, filename, _mime, payload in fields if filename is None}
    assert values == {
        "prompt": "combine the references",
        "model": "gpt-image-2.6-sunburst",
        "n": "1",
        "quality": "max",
        "background": "opaque",
        "output_format": "webp",
        "output_compression": "0",
        "complexity": "medium",
    }


@pytest.mark.asyncio
async def test_http_error_is_not_retried() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, json={"error": {"message": "temporary"}}, request=request)

    transport = _TrackingTransport(handler)
    with pytest.raises(APIStatusError):
        await generate_image(
            model="gpt-image-2.6-sunburst",
            prompt="one request",
            api_key="test-secret",
            api_base="https://image.example/v1",
            max_retries=0,
            transport=transport,
        )
    assert transport.calls == 1
    assert transport.closed


@pytest.mark.asyncio
async def test_cancellation_closes_owned_client() -> None:
    entered = asyncio.Event()
    release = asyncio.Event()

    async def handler(request: httpx.Request) -> httpx.Response:
        entered.set()
        await release.wait()
        return httpx.Response(200, json=_RESPONSE, request=request)

    transport = _TrackingTransport(handler)
    task = asyncio.create_task(
        generate_image(
            model="gpt-image-2.6-sunburst",
            prompt="cancel me",
            api_key="test-secret",
            api_base="https://image.example/v1",
            max_retries=0,
            transport=transport,
        )
    )
    await entered.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert transport.closed


@pytest.mark.asyncio
async def test_transparent_jpeg_rejected_before_source_inspection_or_http() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("provider must not be called")

    transport = _TrackingTransport(handler)
    with pytest.raises(OpenAIImageAdapterError, match="transparent"):
        await edit_image(
            model="gpt-image-2.6-sunburst",
            prompt="invalid output",
            image=[b"not-an-image"],
            api_key="test-secret",
            api_base="https://image.example/v1",
            max_retries=0,
            background="transparent",
            output_format="jpeg",
            transport=transport,
        )
    assert transport.calls == 0
    assert not transport.closed


@pytest.mark.asyncio
async def test_png_compression_is_rejected_before_provider_call() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("provider must not be called")

    transport = _TrackingTransport(handler)
    with pytest.raises(OpenAIImageAdapterError, match="only supported for jpeg or webp"):
        await generate_image(
            model="gpt-image-2.6-sunburst",
            prompt="invalid compression",
            api_key="test-secret",
            api_base="https://image.example/v1",
            max_retries=0,
            output_format="png",
            output_compression=0,
            transport=transport,
        )
    assert transport.calls == 0
    assert not transport.closed


@pytest.mark.asyncio
async def test_arbitrary_provider_kwargs_are_rejected() -> None:
    with pytest.raises(OpenAIImageAdapterError, match="unsupported image provider options"):
        await generate_image(
            model="gpt-image-2.6-sunburst",
            prompt="no escape hatch",
            api_key="test-secret",
            api_base="https://image.example/v1",
            max_retries=0,
            provider_extra={"danger": True},
        )
