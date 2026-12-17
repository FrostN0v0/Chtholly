"""Image sources carried by Satori messages and QQ sticker elements."""

from __future__ import annotations

from collections.abc import Iterable

from satori.parser import Element as RawElement
from satori.element import Image, Custom, Element

_STICKER_SOURCES = {"onebot:mface": "url", "qq:sticker": "src"}


def message_image_source(element: object) -> str | None:
    """Return None for non-images and an empty source for unavailable image positions."""
    if isinstance(element, Image):
        source = element.src
    elif isinstance(element, RawElement):
        tag = element.tag()
        field = "src" if tag in {"img", "image"} else _STICKER_SOURCES.get(tag)
        if field is None:
            return None
        source = element.attrs.get(field)
    elif isinstance(element, Custom):
        field = _STICKER_SOURCES.get(element.tag)
        if field is None:
            return None
        try:
            source = element[field]
        except KeyError:
            return ""
    else:
        return None
    return source if isinstance(source, str) else ""


def collect_top_level_images(elements: Iterable[Element]) -> list[Image]:
    """Read one message body without taking images from nested quotes or forwards."""
    images: list[Image] = []
    for element in elements:
        if isinstance(element, Image):
            images.append(element)
        elif (source := message_image_source(element)) is not None:
            images.append(Image(src=source))
    return images
