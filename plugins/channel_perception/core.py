"""Pure normalization helpers for channel perception."""

from __future__ import annotations

import re
from dataclasses import dataclass
from collections.abc import Iterable

from satori.element import At, File, Text, Audio, Quote, Video, Element

from utils.channel_text import clean_text
from utils.message_images import message_image_source

_MEDIA_MARKERS = {
    Audio: "[Audio]",
    Video: "[Video]",
    File: "[File]",
}
_WHITESPACE_RE = re.compile(r"\s+")
MAX_NORMALIZED_CONTENT_CHARS = 10_000


@dataclass(frozen=True, slots=True)
class NativeMention:
    position: int
    kind: str
    target_id: str
    display_name: str


@dataclass(frozen=True, slots=True)
class NormalizedMessage:
    content: str
    reply_to_message_id: str
    image_count: int
    mentions: tuple[NativeMention, ...] = ()


def collect_image_sources(elements: Iterable[Element]) -> list[str]:
    """Collect original image positions without persisting transport sources."""
    sources: list[str] = []
    for element in elements:
        if isinstance(element, Quote):
            continue
        if (source := message_image_source(element)) is not None:
            sources.append(clean_text(source))
        elif element.children:
            sources.extend(collect_image_sources(element.children))
    return sources


def _render_elements(
    elements: Iterable[Element],
    text_parts: list[str],
    mentions: list[NativeMention],
) -> tuple[str, int]:
    reply_to = ""
    image_count = 0
    for element in elements:
        if isinstance(element, Text):
            text_parts.append(element.text)
            continue
        if isinstance(element, At):
            kind = element.type if element.type in {"all", "here"} else "role" if element.role else "member"
            mentions.append(
                NativeMention(
                    len(mentions),
                    kind,
                    clean_text(element.role if kind == "role" else element.id),
                    clean_text(element.name),
                )
            )
            label = clean_text(element.name) or "member"
            text_parts.append(f"@{label}")
            continue
        if isinstance(element, Quote):
            reply_to = clean_text(element.id) or reply_to
            text_parts.append("[Reply]")
            continue
        if message_image_source(element) is not None:
            text_parts.append("[Image]")
            image_count += 1
            continue
        if element.tag in {"onebot:file", "milky:file"}:
            text_parts.append("[File]")
            continue
        marker = next((value for cls, value in _MEDIA_MARKERS.items() if isinstance(element, cls)), None)
        if marker is not None:
            text_parts.append(marker)
            continue
        if element.children:
            nested_reply, nested_images = _render_elements(element.children, text_parts, mentions)
            reply_to = nested_reply or reply_to
            image_count += nested_images
    return reply_to, image_count


def normalize_message(elements: Iterable[Element], *, max_chars: int) -> NormalizedMessage:
    text_parts: list[str] = []
    mentions: list[NativeMention] = []
    reply_to, image_count = _render_elements(elements, text_parts, mentions)
    content = _WHITESPACE_RE.sub(" ", " ".join(text_parts)).strip()
    limit = min(MAX_NORMALIZED_CONTENT_CHARS, max(1, int(max_chars)))
    if len(content) > limit:
        content = "." * limit if limit <= 3 else f"{content[: limit - 3].rstrip()}..."
    return NormalizedMessage(
        content=content,
        reply_to_message_id=reply_to,
        image_count=image_count,
        mentions=tuple(mentions),
    )
