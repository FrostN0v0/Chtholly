"""Import-safe image control types and provider-independent host limits."""

from __future__ import annotations

import re
from typing import Literal, get_args
from collections.abc import Mapping

ImageSize = str
ImageQuality = Literal["auto", "low", "medium", "high", "xhigh", "max"]
ImageBackground = Literal["auto", "opaque", "transparent"]
ImageOutputFormat = Literal["png", "jpeg", "webp", "gif", "svg"]
ImageEditOutputFormat = Literal["png", "jpeg", "webp", "gif"]
ImageComplexity = Literal["low", "medium", "high"]

_STRING_OPTIONS = {
    "quality": get_args(ImageQuality),
    "background": get_args(ImageBackground),
    "output_format": get_args(ImageOutputFormat),
    "complexity": get_args(ImageComplexity),
}
_SIZE_PATTERN = re.compile(r"([0-9]+)x([0-9]+)")
_MAX_EDGE = 3840
_MAX_PIXELS = 8_294_400


def _validate_size(value: object) -> None:
    if value is None or value == "auto":
        return
    if not isinstance(value, str):
        raise ValueError("size must be a string")
    match = _SIZE_PATTERN.fullmatch(value)
    if match is None:
        raise ValueError("size must be 'auto' or WIDTHxHEIGHT")
    width, height = (int(dimension) for dimension in match.groups())
    if width <= 0 or height <= 0:
        raise ValueError("image dimensions must be positive")
    if width > _MAX_EDGE or height > _MAX_EDGE:
        raise ValueError(f"image dimensions must not exceed {_MAX_EDGE} pixels per edge")
    if width % 16 or height % 16:
        raise ValueError("image dimensions must be multiples of 16")
    if width > 3 * height or height > 3 * width:
        raise ValueError("image aspect ratio must be between 1:3 and 3:1")
    if width * height > _MAX_PIXELS:
        raise ValueError(f"image dimensions must not exceed {_MAX_PIXELS} total pixels")


def validate_image_options(options: Mapping[str, object], *, operation: str = "generate") -> None:
    """Validate image controls only, leaving transport and unknown keys to callers.

    Omitted or null controls retain provider defaults. These are host bounds,
    not a promise that a selected model accepts every bounded combination.
    """

    _validate_size(options.get("size"))
    for key, allowed in _STRING_OPTIONS.items():
        value = options.get(key)
        if value is None:
            continue
        if not isinstance(value, str):
            raise ValueError(f"{key} must be a string")
        if value not in allowed:
            raise ValueError(f"unsupported {key} value")

    output_format = options.get("output_format")
    if operation == "edit" and output_format == "svg":
        raise ValueError("svg output is only supported for image generation, not image edits")

    svg_model = options.get("svg_model")
    if svg_model is not None:
        if output_format != "svg":
            raise ValueError("svg_model is only supported for svg output")
        if not isinstance(svg_model, str) or not svg_model.strip() or svg_model != svg_model.strip():
            raise ValueError("svg_model must be a non-empty model identifier")

    compression = options.get("output_compression")
    if compression is not None:
        if type(compression) is not int or not 0 <= compression <= 100:
            raise ValueError("output_compression must be an integer between 0 and 100")
        if output_format not in ("jpeg", "webp"):
            raise ValueError("output_compression is only supported for jpeg or webp output")
    if options.get("background") == "transparent" and output_format == "jpeg":
        raise ValueError("transparent image output cannot use jpeg")

    for key, minimum, maximum in (("frame_count", 2, 16), ("frame_duration_ms", 20, 2000)):
        value = options.get(key)
        if value is None:
            continue
        if output_format != "gif":
            raise ValueError(f"{key} is only supported for gif output")
        if type(value) is not int or not minimum <= value <= maximum:
            raise ValueError(f"{key} must be an integer between {minimum} and {maximum}")


__all__ = [
    "ImageBackground",
    "ImageComplexity",
    "ImageEditOutputFormat",
    "ImageOutputFormat",
    "ImageQuality",
    "ImageSize",
    "validate_image_options",
]
