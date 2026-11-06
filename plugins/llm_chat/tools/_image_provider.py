"""Shared validation and provider response decoding for image model tools."""

from __future__ import annotations

from typing import Any, Protocol
from collections.abc import Mapping, Callable, Sequence, Awaitable

from arclet.entari import Session

from ._svg_output import decode_svg_source
from ..core.delivery import DeliveryError
from ..core.image_source import fetch_image_bytes
from ..core.image_options import (
    ImageSize,
    ImageQuality,
    ImageBackground,
    ImageComplexity,
    ImageOutputFormat,
    validate_image_options,
)
from ..core.native_images import normalize_native_image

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
    default_svg_model: str | None = None,
    frame_count: int | None = None,
    frame_duration_ms: int | None = None,
    operation: str = "generate",
) -> dict[str, object]:
    """Resolve per-call image controls against runtime defaults and validate their combination.

    ``None`` quality/format/compression values inherit runtime defaults. Explicit ``auto`` values
    are omitted from the provider request. Compression is meaningful only for JPEG and WebP;
    PNG, GIF and SVG requests with explicit compression are rejected rather than silently downgraded.
    """

    selected_quality = default_quality if quality is None else quality

    selected_format = default_output_format if output_format is None else output_format

    explicit_compression = output_compression is not None
    if explicit_compression:
        compression = output_compression
    elif selected_format in {"jpeg", "webp"}:
        compression = default_output_compression
    else:
        compression = None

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
    if frame_count is not None:
        options["frame_count"] = frame_count
    if frame_duration_ms is not None:
        options["frame_duration_ms"] = frame_duration_ms
    if selected_format == "svg" and default_svg_model is not None:
        options["svg_model"] = default_svg_model
    try:
        validate_image_options(options, operation=operation)
    except ValueError as exc:
        raise DeliveryError(str(exc)) from None
    return options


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


async def image_response_bytes(
    session: Session, response: object, *, output_format: ImageOutputFormat | None = None
) -> bytes:
    """Decode one bounded provider result without flattening animated image bytes."""

    source = _first_image_source(response)
    if output_format == "svg":
        return decode_svg_source(source)
    image = normalize_native_image(source)
    if image is None:
        raise DeliveryError("image provider output is invalid or exceeds the delivery size limit")
    data = bytes(image.content) if image.content is not None else None
    if data is None and image.url is not None:
        data = await fetch_image_bytes(session, image.url)
    if data is None:
        raise DeliveryError("image provider output could not be downloaded safely")
    if output_format == "gif" and not data.startswith((b"GIF87a", b"GIF89a")):
        raise DeliveryError("image provider did not return the requested GIF format")
    return data


def image_provider_extra(config: ImageModelConfig) -> dict[str, object]:
    """Forward only provider transport metadata, never arbitrary model extras."""

    allowed = {"default_headers", "extra_headers", "organization"}
    return {key: value for key, value in config.extra.items() if key in allowed}


__all__ = [
    "DEFAULT_IMAGE_SIZE",
    "ImageModelConfig",
    "ImageProvider",
    "MAX_IMAGE_PROMPT_CHARS",
    "ModelResolver",
    "image_provider_extra",
    "image_response_bytes",
    "normalize_image_prompt",
    "image_request_options",
]
