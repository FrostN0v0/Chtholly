"""Shared validation and provider response decoding for image model tools."""

from __future__ import annotations

from typing import Any, Literal, Protocol
from collections.abc import Mapping, Callable, Sequence, Awaitable

from arclet.entari import Session

from ..core.delivery import DeliveryError
from ..core.image_source import fetch_image_bytes
from ..core.native_images import normalize_native_image

ImageSize = Literal["auto", "1024x1024", "1536x1024", "1024x1536"]
ImageQuality = Literal["auto", "low", "medium", "high", "xhigh", "max"]
ImageBackground = Literal["auto", "opaque", "transparent"]
ImageOutputFormat = Literal["png", "jpeg", "webp"]
ImageComplexity = Literal["low", "medium", "high"]

MAX_IMAGE_PROMPT_CHARS = 32_000
DEFAULT_IMAGE_SIZE: ImageSize = "auto"
_MISSING = object()


class ImageModelConfig(Protocol):
    @property
    def name(self) -> str: ...

    @property
    def api_key(self) -> str | None: ...

    @property
    def base_url(self) -> str: ...

    @property
    def extra(self) -> Mapping[str, Any]: ...


class ImageProvider(Protocol):
    def __call__(self, **kwargs: object) -> Awaitable[object]: ...


ModelResolver = Callable[[str], ImageModelConfig]


def _read(value: object, key: str) -> object:
    if isinstance(value, Mapping):
        return value.get(key, _MISSING)
    return getattr(value, key, _MISSING)


def normalize_image_prompt(value: str) -> str:
    """Validate one provider prompt without logging or exposing its content."""

    if not isinstance(value, str):
        raise DeliveryError("prompt must be a string")
    normalized = value.strip()
    if not normalized:
        raise DeliveryError("prompt is required")
    if len(normalized) > MAX_IMAGE_PROMPT_CHARS:
        raise DeliveryError(f"prompt exceeds the configured character limit ({MAX_IMAGE_PROMPT_CHARS})")
    return normalized


def image_request_options(
    size: ImageSize,
    quality: ImageQuality | None,
    background: ImageBackground,
    output_format: ImageOutputFormat | None,
    output_compression: int | None,
    complexity: ImageComplexity | None,
    *,
    default_quality: ImageQuality,
    default_output_format: ImageOutputFormat,
    default_output_compression: int,
) -> dict[str, object]:
    """Resolve per-call image controls against runtime defaults and validate their combination.

    ``None`` quality/format/compression values inherit runtime defaults. Explicit ``auto`` values
    are omitted from the provider request. Compression is meaningful only for JPEG and WebP;
    PNG requests with an explicit compression are rejected rather than silently downgraded.
    """

    if size not in {"auto", "1024x1024", "1536x1024", "1024x1536"}:
        raise DeliveryError("size must be auto, 1024x1024, 1536x1024, or 1024x1536")

    selected_quality = default_quality if quality is None else quality
    if selected_quality not in {"auto", "low", "medium", "high", "xhigh", "max"}:
        raise DeliveryError("image quality must be auto, low, medium, high, xhigh, or max")

    if background not in {"auto", "opaque", "transparent"}:
        raise DeliveryError("image background must be auto, opaque, or transparent")

    selected_format = default_output_format if output_format is None else output_format
    if selected_format not in {"png", "jpeg", "webp"}:
        raise DeliveryError("image output format must be png, jpeg, or webp")

    explicit_compression = output_compression is not None
    if explicit_compression:
        compression = normalize_output_compression(output_compression)
        if selected_format == "png":
            raise DeliveryError("image output compression requires jpeg or webp output")
    elif selected_format in {"jpeg", "webp"}:
        compression = normalize_output_compression(default_output_compression)
    else:
        compression = None

    if background == "transparent" and selected_format == "jpeg":
        raise DeliveryError("transparent background requires png or webp output")

    if complexity is not None and complexity not in {"low", "medium", "high"}:
        raise DeliveryError("image complexity must be low, medium, or high")

    options: dict[str, object] = {}
    if size != "auto":
        options["size"] = size
    if selected_quality != "auto":
        options["quality"] = selected_quality
    if background != "auto":
        options["background"] = background
    options["output_format"] = selected_format
    if compression is not None:
        options["output_compression"] = compression
    if complexity is not None:
        options["complexity"] = complexity
    return options


def normalize_output_compression(value: int) -> int:
    """Validate provider compression as an integer percentage."""

    if type(value) is not int or not 0 <= value <= 100:
        raise DeliveryError("image output compression must be an integer between 0 and 100")
    return value


def _first_image_source(response: object) -> str:
    data = _read(response, "data")
    if not isinstance(data, Sequence) or isinstance(data, (str, bytes, bytearray)) or not data:
        raise DeliveryError("image provider returned no image")
    item = data[0]
    base64_payload = _read(item, "b64_json")
    if isinstance(base64_payload, str) and base64_payload.strip():
        return f"base64://{base64_payload}"
    url = _read(item, "url")
    if isinstance(url, str) and url.strip():
        return url
    raise DeliveryError("image provider returned an unsupported image source")


async def image_response_bytes(session: Session, response: object) -> bytes:
    """Decode one safe bounded image from a LiteLLM image response."""

    image = normalize_native_image(_first_image_source(response))
    if image is None:
        raise DeliveryError("image provider output is invalid or exceeds the delivery size limit")
    if image.content is not None:
        return bytes(image.content)
    if image.url is not None:
        data = await fetch_image_bytes(session, image.url)
        if data is not None:
            return data
    raise DeliveryError("image provider output could not be downloaded safely")


def image_provider_extra(config: ImageModelConfig) -> dict[str, object]:
    """Forward only provider transport metadata, never arbitrary model extras."""

    allowed = {"default_headers", "extra_headers", "organization"}
    return {key: value for key, value in config.extra.items() if key in allowed}


__all__ = [
    "DEFAULT_IMAGE_SIZE",
    "ImageBackground",
    "ImageComplexity",
    "ImageModelConfig",
    "ImageOutputFormat",
    "ImageProvider",
    "ImageQuality",
    "ImageSize",
    "MAX_IMAGE_PROMPT_CHARS",
    "ModelResolver",
    "image_provider_extra",
    "image_response_bytes",
    "normalize_image_prompt",
    "image_request_options",
    "normalize_output_compression",
]
