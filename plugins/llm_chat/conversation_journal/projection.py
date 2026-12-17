"""Loss-aware message text projection with no transport URLs or image pixels."""

from __future__ import annotations

import re
import json
from typing import TYPE_CHECKING
import hashlib
from datetime import UTC, datetime
from dataclasses import replace, dataclass
from collections.abc import Iterable

from satori.parser import Element as RawElement, parse
from satori.element import Text, Quote

from utils.message_images import message_image_source

from ..core.image_origin import MAX_RECEIPT_IMAGES

if TYPE_CHECKING:
    from satori import MessageObject
    from arclet.entari import MessageChain

_URL = re.compile(r"(?:[a-z][a-z0-9+.-]*://|data:|blob:|mailto:)[^\s<>\"']+", re.IGNORECASE)
_CAPABILITY = re.compile(r"\b(?:image|media|resource|attachment)_[a-zA-Z0-9_-]{12,}\b")
_NO_SAVE = re.compile(
    r"不要(?:保存|收藏|收录)|禁止(?:保存|收藏|收录)|do\s+not\s+(?:save|collect)|no[- ]save", re.IGNORECASE
)


def utc_naive(moment: datetime | None) -> datetime:
    if moment is None:
        return datetime.utcnow()
    return moment.astimezone(UTC).replace(tzinfo=None) if moment.tzinfo else moment


def safe_text(text: object) -> str:
    value = str(text or "")
    return _CAPABILITY.sub("[resource reference]", _URL.sub("[link redacted]", value))


@dataclass(frozen=True, slots=True)
class MessageProjection:
    content: str
    image_count: int
    reply_to_native_id: str
    no_save: bool
    fingerprint: str
    content_available: bool = True


def incoming_message_elements(message: MessageObject) -> tuple[MessageChain, str]:
    """Match native event construction without gather's mutable addressing edits."""
    from arclet.entari import MessageChain

    chain = MessageChain(message.message)
    quote = chain.get_first(Quote) if chain.has(Quote) else None
    return (
        chain.exclude(Quote) if quote is not None else chain,
        str(quote.id or "") if quote is not None else "",
    )


def _attribute(element: object, name: str) -> object:
    return element.attrs.get(name) if isinstance(element, RawElement) else getattr(element, name, None)


def project(
    elements: Iterable[object], *, reply_to: str = "", no_save: bool = False, image_sources: list[str] | None = None,
) -> MessageProjection:
    parts: list[str] = []
    image_count = 0
    native_reply = reply_to
    native_hash = hashlib.sha256()

    def walk(items: Iterable[object]) -> None:
        nonlocal image_count, native_reply
        for element in items:
            tag = element.tag() if isinstance(element, RawElement) else getattr(element, "tag", "")
            if tag == "text":
                text = _attribute(element, "text")
                parts.append(safe_text(text))
                native_hash.update(str(text).encode())
            elif tag == "quote":
                native_reply = str(_attribute(element, "id") or native_reply)
                parts.append("[Reply]")
            elif (source := message_image_source(element)) is not None:
                image_count += 1
                parts.append("[Image]")
                if image_sources is not None and not isinstance(element, RawElement):
                    source = getattr(element, "_attrs", {}).get("src", source)
                if image_sources is not None and len(image_sources) < MAX_RECEIPT_IMAGES:
                    image_sources.append(source if isinstance(source, str) else "")
                native_hash.update(str(source or "").encode())
            elif tag == "at":
                parts.append("@" + safe_text(_attribute(element, "name") or "member"))
                native_hash.update(
                    str(
                        _attribute(element, "id") or _attribute(element, "role") or _attribute(element, "type") or ""
                    ).encode()
                )
            elif tag in {"audio", "video", "file"}:
                parts.append("[" + tag.title() + "]")
                native_hash.update(str(_attribute(element, "src") or "").encode())
            else:
                walk(getattr(element, "children", ()) or ())

    walk(elements)
    content = "".join(parts)
    forbidden = bool(no_save or _NO_SAVE.search(content))
    fingerprint = hashlib.sha256(
        json.dumps(
            [content, image_count, native_reply, forbidden, native_hash.hexdigest()],
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode()
    ).hexdigest()
    return MessageProjection(content, image_count, native_reply, forbidden, fingerprint)


def receipt_projection(content: str, *, image_sources: list[str] | None = None) -> MessageProjection:
    # Parse protocol syntax directly: typed reconstruction is unnecessary and can
    # reject valid boolean attributes such as a merged-forward message's flag.
    if content:
        return project(parse(content), image_sources=image_sources)
    return replace(project([Text("[已确认发送；协议未返回消息正文]")]), content_available=False)
