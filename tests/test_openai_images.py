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


@pytest.mark.parametrize(
    "extra_options",
    [
        {"provider_extra": {"danger": True}},
        {"stream": False},
        {"partial_images": 0},
        {"prompt_rewriter": False},
        {"svg": {"model": "author-model"}},
        {"mask": _PNG},
    ],
)
@pytest.mark.asyncio
async def test_arbitrary_provider_kwargs_are_rejected(extra_options: dict[str, object]) -> None:
    with pytest.raises(OpenAIImageAdapterError, match="unsupported image provider options"):
        await generate_image(
            model="gpt-image-2.6-sunburst",
            prompt="no escape hatch",
            api_key="test-secret",
            api_base="https://image.example/v1",
            max_retries=0,
            **extra_options,
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["generate", "edit"])
@pytest.mark.parametrize(("frame_count", "frame_duration_ms"), [(2, 20), (9, 200), (16, 2000)])
async def test_gif_frame_controls_reach_native_json_and_multipart(
    operation: str, frame_count: int, frame_duration_ms: int
) -> None:
    requests: list[httpx.Request] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, json=_RESPONSE, request=request)

    transport = _TrackingTransport(handler)
    options: dict[str, object] = {
        "model": "openai/gpt-image-2.6-sunburst",
        "prompt": "a fox blinks in a seamless loop",
        "api_key": "test-secret",
        "api_base": "https://image.example/v1",
        "output_format": "gif",
        "size": "512x512",
        "complexity": "high",
        "frame_count": frame_count,
        "frame_duration_ms": frame_duration_ms,
        "transport": transport,
    }
    if operation == "edit":
        options["image"] = [_PNG, _JPEG]
        await edit_image(**options)
        request = requests[0]
        assert request.url.path == "/v1/images/edits"
        fields = _multipart_fields(request)
        scalar_fields = [
            (name, payload.decode("utf-8")) for name, filename, _mime, payload in fields if filename is None
        ]
        assert len(scalar_fields) == len(dict(scalar_fields))
        assert dict(scalar_fields) == {
            "model": "gpt-image-2.6-sunburst",
            "prompt": options["prompt"],
            "n": "1",
            "output_format": "gif",
            "size": "512x512",
            "complexity": "high",
            "frame_count": str(frame_count),
            "frame_duration_ms": str(frame_duration_ms),
        }
        assert [payload for name, _filename, _mime, payload in fields if name == "image[]"] == [_PNG, _JPEG]
    else:
        await generate_image(**options)
        request = requests[0]
        assert request.url.path == "/v1/images/generations"
        assert json.loads(request.content) == {
            "model": "gpt-image-2.6-sunburst",
            "prompt": options["prompt"],
            "n": 1,
            "output_format": "gif",
            "size": "512x512",
            "complexity": "high",
            "frame_count": frame_count,
            "frame_duration_ms": frame_duration_ms,
        }
    assert transport.calls == 1
    assert transport.closed


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["generate", "edit"])
@pytest.mark.parametrize("size", ["2048x2048", "3840x2160", "2160x3840"])
async def test_custom_2k_and_4k_sizes_are_preserved_on_the_wire(operation: str, size: str) -> None:
    requests: list[httpx.Request] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, json=_RESPONSE, request=request)

    transport = _TrackingTransport(handler)
    options: dict[str, object] = {
        "model": "gpt-image-2.6-sunburst",
        "prompt": "a detailed landscape",
        "api_key": "test-secret",
        "api_base": "https://image.example/v1",
        "output_format": "png",
        "size": size,
        "transport": transport,
    }
    if operation == "edit":
        options["image"] = _PNG
        await edit_image(**options)
        fields = _multipart_fields(requests[0])
        assert [payload.decode("ascii") for name, _filename, _mime, payload in fields if name == "size"] == [size]
    else:
        await generate_image(**options)
        assert json.loads(requests[0].content)["size"] == size
    assert transport.calls == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("background", ["auto", "transparent"])
async def test_svg_generation_omits_incompatible_and_unspecified_controls(background: str) -> None:
    requests: list[httpx.Request] = []
    svg = b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 16 16"><path d="M0 0h16v16z"/></svg>'

    async def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(
            200,
            json={"created": 1, "data": [{"b64_json": base64.b64encode(svg).decode("ascii")}]},
            request=request,
        )

    transport = _TrackingTransport(handler)
    response = await generate_image(
        model="gpt-image-2.6-sunburst",
        prompt="an editable vector fox logo",
        api_key="test-secret",
        api_base="https://image.example/v1",
        size="auto",
        quality="auto",
        background=background,
        output_format="svg",
        output_compression=None,
        complexity="medium",
        frame_count=None,
        frame_duration_ms=None,
        svg_model="gpt-6.1-sol",
        transport=transport,
    )
    expected = {
        "model": "gpt-image-2.6-sunburst",
        "prompt": "an editable vector fox logo",
        "n": 1,
        "output_format": "svg",
        "svg": {"model": "gpt-6.1-sol"},
        "complexity": "medium",
    }
    if background == "transparent":
        expected["background"] = background
    assert json.loads(requests[0].content) == expected
    assert base64.b64decode(response.data[0].b64_json) == svg
    assert transport.calls == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["generate", "edit"])
async def test_gif_null_controls_leave_provider_defaults_and_background_acceptance(operation: str) -> None:
    requests: list[httpx.Request] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, json=_RESPONSE, request=request)

    transport = _TrackingTransport(handler)
    options: dict[str, object] = {
        "model": "gpt-image-2.6-sunburst",
        "prompt": "a looping animation",
        "api_key": "test-secret",
        "api_base": "https://image.example/v1",
        "output_format": "gif",
        "background": "transparent",
        "size": None,
        "quality": None,
        "complexity": None,
        "output_compression": None,
        "frame_count": None,
        "frame_duration_ms": None,
        "transport": transport,
    }
    if operation == "edit":
        options["image"] = _PNG
        await edit_image(**options)
        body = {
            name: payload.decode("utf-8")
            for name, filename, _mime, payload in _multipart_fields(requests[0])
            if filename is None
        }
        assert body.pop("n") == "1"
    else:
        await generate_image(**options)
        body = json.loads(requests[0].content)
        assert body.pop("n") == 1
    assert body == {
        "model": "gpt-image-2.6-sunburst",
        "prompt": "a looping animation",
        "output_format": "gif",
        "background": "transparent",
    }
    assert transport.calls == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["generate", "edit"])
@pytest.mark.parametrize(
    ("controls", "message"),
    [
        ({"size": "2K"}, "WIDTHxHEIGHT"),
        ({"size": "4K"}, "WIDTHxHEIGHT"),
        ({"size": "1024X1024"}, "WIDTHxHEIGHT"),
        ({"size": "0x1024"}, "positive"),
        ({"size": "1024x0"}, "positive"),
        ({"size": "1025x1024"}, "multiples of 16"),
        ({"size": "4096x2160"}, "3840"),
        ({"size": "3840x3840"}, "8294400"),
        ({"size": "1024x256"}, "aspect ratio"),
        ({"size": "256x1024"}, "aspect ratio"),
        ({"size": True}, "size must be a string"),
        ({"output_format": "gif", "frame_count": 1}, "frame_count must be an integer"),
        ({"output_format": "gif", "frame_count": 17}, "frame_count must be an integer"),
        ({"output_format": "gif", "frame_count": True}, "frame_count must be an integer"),
        ({"output_format": "gif", "frame_count": 9.0}, "frame_count must be an integer"),
        ({"output_format": "gif", "frame_duration_ms": 19}, "frame_duration_ms must be an integer"),
        ({"output_format": "gif", "frame_duration_ms": 2001}, "frame_duration_ms must be an integer"),
        ({"output_format": "gif", "frame_duration_ms": False}, "frame_duration_ms must be an integer"),
        ({"output_format": "gif", "frame_duration_ms": 200.0}, "frame_duration_ms must be an integer"),
        ({"frame_count": 9}, "only supported for gif"),
        ({"output_format": "png", "frame_duration_ms": 200}, "only supported for gif"),
        ({"output_compression": 50}, "only supported for jpeg or webp"),
        ({"output_format": "gif", "output_compression": 50}, "only supported for jpeg or webp"),
        ({"output_format": "webp", "output_compression": True}, "output_compression must be an integer"),
        ({"output_format": "webp", "output_compression": -1}, "output_compression must be an integer"),
        ({"output_format": "jpeg", "output_compression": 101}, "output_compression must be an integer"),
        ({"output_format": "webp", "output_compression": 50.0}, "output_compression must be an integer"),
        ({"quality": "ultra"}, "unsupported quality"),
        ({"background": "clear"}, "unsupported background"),
        ({"output_format": "bmp"}, "unsupported output_format"),
        ({"complexity": "max"}, "unsupported complexity"),
    ],
)
async def test_invalid_image_controls_are_rejected_before_source_inspection_or_http(
    operation: str, controls: dict[str, object], message: str
) -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("provider must not be called")

    transport = _TrackingTransport(handler)
    options: dict[str, object] = {
        "model": "gpt-image-2.6-sunburst",
        "prompt": "invalid image controls",
        "api_key": "test-secret",
        "api_base": "https://image.example/v1",
        "transport": transport,
        **controls,
    }
    adapter = generate_image
    if operation == "edit":
        options["image"] = [b"not-an-image"]
        adapter = edit_image
    with pytest.raises(OpenAIImageAdapterError, match=message):
        await adapter(**options)
    assert transport.calls == 0
    assert not transport.closed


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("adapter", "controls", "message"),
    [
        (edit_image, {"output_format": "svg"}, "svg output is only supported for image generation"),
        (generate_image, {"output_format": "svg"}, "image uploads are only supported for image edits"),
        (generate_image, {"output_format": "svg", "output_compression": 0}, "only supported for jpeg or webp"),
        (generate_image, {"output_format": "svg", "frame_count": 9}, "only supported for gif"),
    ],
)
async def test_invalid_svg_requests_are_rejected_before_source_inspection_or_http(
    adapter: Any, controls: dict[str, object], message: str
) -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("provider must not be called")

    transport = _TrackingTransport(handler)
    with pytest.raises(OpenAIImageAdapterError, match=message):
        await adapter(
            model="gpt-image-2.6-sunburst",
            prompt="a vector logo",
            image=[b"not-an-image"],
            api_key="test-secret",
            api_base="https://image.example/v1",
            transport=transport,
            **controls,
        )
    assert transport.calls == 0
    assert not transport.closed


