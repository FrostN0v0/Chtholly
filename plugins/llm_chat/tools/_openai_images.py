"""Native OpenAI Images API adapters.

The public functions in this module intentionally accept the flat provider request
shape used by the image tools.  They create a request-local SDK client (or use an
explicitly supplied transport seam), so unloading the plugin cannot leave a
module-global HTTP client behind.
"""

from __future__ import annotations

from typing import Any, Final, cast
from collections.abc import Mapping, Sequence

import httpx
from openai import AsyncOpenAI

from ..core.image_options import validate_image_options
from ..guardrails import guarded_model_call

_ALLOWED_OPTIONS: Final[frozenset[str]] = frozenset(
    {
        "model",
        "prompt",
        "image",
        "api_key",
        "api_base",
        "timeout",
        "n",
        "max_retries",
        "size",
        "quality",
        "background",
        "output_format",
        "output_compression",
        "complexity",
        "frame_count",
        "frame_duration_ms",
        "svg_model",
        "default_headers",
        "extra_headers",
        "organization",
        "http_client",
        "transport",
    }
)

_ClientMetadata = tuple[
    str | None,
    float | httpx.Timeout | None,
    httpx.AsyncClient | None,
    httpx.AsyncBaseTransport | None,
]


class OpenAIImageAdapterError(ValueError):
    """Raised for a malformed or unsupported flat image-provider request."""


# Magic-byte checks are deliberately narrow: the image model API receives real
# raster media, never a guessed ``.png`` filename for arbitrary bytes.
def _sniff_image_type(data: bytes) -> tuple[str, str]:
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png", "png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg", "jpg"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp", "webp"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif", "gif"
    raise OpenAIImageAdapterError("image upload has an unsupported or unrecognized raster format")


def _as_uploads(value: object) -> list[tuple[str, bytes, str]]:
    """Convert the runtime's ordered raw image bytes to stable multipart files."""

    if isinstance(value, bytes):
        values: Sequence[object] = (value,)
    elif isinstance(value, (bytearray, memoryview)):
        values = (bytes(value),)
    elif isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray, memoryview)):
        values = cast(Sequence[object], value)
    else:
        raise OpenAIImageAdapterError("image must be bytes or an ordered sequence of image bytes")

    uploads: list[tuple[str, bytes, str]] = []
    for index, item in enumerate(values, start=1):
        if isinstance(item, bytes):
            data = item
        elif isinstance(item, (bytearray, memoryview)):
            data = bytes(item)
        else:
            raise OpenAIImageAdapterError("image must contain only raw image bytes")
        if not data:
            raise OpenAIImageAdapterError("image upload cannot be empty")
        mime, extension = _sniff_image_type(data)
        uploads.append((f"image-{index}.{extension}", data, mime))
    if not uploads:
        raise OpenAIImageAdapterError("at least one image upload is required")
    return uploads


def _reject_unknown(options: Mapping[str, object]) -> None:
    unknown = sorted(set(options) - _ALLOWED_OPTIONS)
    if unknown:
        raise OpenAIImageAdapterError(f"unsupported image provider options: {', '.join(unknown)}")




def _model_name(value: object) -> str:
    if not isinstance(value, str) or not value:
        raise OpenAIImageAdapterError("model must be a non-empty string")
    if value.startswith("openai/"):
        value = value.removeprefix("openai/")
    if not value or "/" in value:
        raise OpenAIImageAdapterError("unsupported image provider model prefix")
    return value


def _headers(value: object, key: str) -> Mapping[str, str] | None:
    if value is None:
        return None
    if not isinstance(value, Mapping) or not all(isinstance(k, str) and isinstance(v, str) for k, v in value.items()):
        raise OpenAIImageAdapterError(f"{key} must be a string mapping")
    return cast(Mapping[str, str], value)


def _common_request(
    options: Mapping[str, object],
    *,
    operation: str,
) -> tuple[dict[str, object], str | None, str | None, Mapping[str, str] | None, _ClientMetadata]:
    _reject_unknown(options)
    try:
        validate_image_options(options, operation=operation)
    except ValueError as exc:
        raise OpenAIImageAdapterError(str(exc)) from exc
    if operation == "generate" and options.get("image") is not None:
        raise OpenAIImageAdapterError("image uploads are only supported for image edits")
    prompt = options.get("prompt")
    if not isinstance(prompt, str) or not prompt:
        raise OpenAIImageAdapterError("prompt must be a non-empty string")
    model = _model_name(options.get("model"))
    api_key = options.get("api_key")
    if api_key is not None and not isinstance(api_key, str):
        raise OpenAIImageAdapterError("api_key must be a string")
    api_base = options.get("api_base")
    if api_base is not None and not isinstance(api_base, str):
        raise OpenAIImageAdapterError("api_base must be a string")

    max_retries = options.get("max_retries", 0)
    if type(max_retries) is not int or max_retries != 0:
        raise OpenAIImageAdapterError("image requests require max_retries=0")
    n = options.get("n", 1)
    if type(n) is not int or n != 1:
        raise OpenAIImageAdapterError("image requests require n=1")

    size = options.get("size")
    quality = options.get("quality")
    background = options.get("background")
    output_format = options.get("output_format")
    compression = options.get("output_compression")

    timeout = options.get("timeout")
    if timeout is not None and not isinstance(timeout, (int, float, httpx.Timeout)):
        raise OpenAIImageAdapterError("timeout must be a number or httpx.Timeout")
    default_headers = _headers(options.get("default_headers"), "default_headers")
    extra_headers = _headers(options.get("extra_headers"), "extra_headers")
    organization = options.get("organization")
    if organization is not None and not isinstance(organization, str):
        raise OpenAIImageAdapterError("organization must be a string")
    http_client = options.get("http_client")
    if http_client is not None and not isinstance(http_client, httpx.AsyncClient):
        raise OpenAIImageAdapterError("http_client must be an httpx.AsyncClient")
    transport = options.get("transport")
    if http_client is not None and transport is not None:
        raise OpenAIImageAdapterError("http_client and transport are mutually exclusive")

    call: dict[str, object] = {"model": model, "prompt": prompt, "n": 1}
    if size not in (None, "auto"):
        call["size"] = size
    if quality not in (None, "auto"):
        # Do not map xhigh/max to an older SDK spelling; the wire value is
        # intentionally preserved for the configured official image endpoint.
        call["quality"] = quality
    if background not in (None, "auto"):
        call["background"] = background
    if output_format is not None:
        call["output_format"] = output_format
    if compression is not None:
        call["output_compression"] = compression
    extra_body = {
        key: options[key]
        for key in ("complexity", "frame_count", "frame_duration_ms")
        if options.get(key) is not None
    }
    if options.get("svg_model") is not None:
        extra_body["svg"] = {"model": options["svg_model"]}
    if extra_body:
        # These allowlisted options precede openai==2.54.0's typed API.
        call["extra_body"] = extra_body
    if extra_headers is not None:
        call["extra_headers"] = extra_headers
    return (
        call,
        cast(str | None, api_key),
        api_base if isinstance(api_base, str) else None,
        default_headers,
        (
            organization,
            timeout,
            http_client,
            cast(httpx.AsyncBaseTransport | None, transport),
        ),
    )


async def _invoke(operation: str, options: Mapping[str, object]) -> object:
    call, api_key, api_base, default_headers, metadata = _common_request(options, operation=operation)
    organization, timeout, injected_http_client, transport = metadata
    if operation == "edit":
        # Scalar options, including SVG's generation-only constraint, have
        # already been checked before any source image bytes are inspected.
        call["image"] = _as_uploads(options.get("image"))

    owned_http_client = False
    if injected_http_client is not None:
        http_client = cast(httpx.AsyncClient, injected_http_client)
    else:
        http_client = httpx.AsyncClient(
            transport=cast(httpx.AsyncBaseTransport | None, transport),
            follow_redirects=False,
            trust_env=False,
        )
        owned_http_client = True

    try:
        client = AsyncOpenAI(
            api_key=api_key,
            base_url=api_base,
            organization=organization,
            timeout=timeout,
            max_retries=0,
            default_headers=default_headers,
            http_client=http_client,
        )
        # New image options can precede SDK type declarations; validation stays
        # strict above and dynamic typing is limited to the SDK invocation.
        request = client.images.generate if operation == "generate" else client.images.edit
        return await guarded_model_call(
            lambda: request(**cast(dict[str, Any], call)), usage=lambda response: getattr(response, "usage", None),
        )
    finally:
        if owned_http_client:
            await http_client.aclose()


async def generate_image(**kwargs: object) -> object:
    """Call the native OpenAI Images generations endpoint once."""

    return await _invoke("generate", kwargs)


async def edit_image(**kwargs: object) -> object:
    """Call the native OpenAI Images edits endpoint once with ordered uploads."""

    return await _invoke("edit", kwargs)


__all__ = ["OpenAIImageAdapterError", "edit_image", "generate_image"]
