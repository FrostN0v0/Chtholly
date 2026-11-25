"""Allowlisted reading DTOs from bounded, same-event message snapshots."""

from __future__ import annotations

import json
from collections import Counter
from dataclasses import dataclass, field
from typing import Literal, NotRequired, TypedDict

from .core.image_origin import ImageOrigin

_IMAGE_LIMIT = 12
_INDEX_LIMIT = 38  # Includes the native input audit's direct and forward slots.
_NODE_LIMIT = 12
_DEPTH_LIMIT = 3
_NODE_CHARS = 1200
_CONTEXT_CHARS = 3600
_UNAVAILABLE = {
    "[Reply content unavailable]", "[Forwarded content unavailable]", "[Empty forwarded message]",
    "[Additional forwarded content omitted by configured limits]", "[引用原消息未记录]", "[合并转发内容未记录]",
}


class ReadingImage(TypedDict):
    url: str
    alt: str
    index: int | None
    origin: NotRequired[ImageOrigin]


class ReadingContextMessage(TypedDict):
    speaker: str | None
    role: Literal["assistant", "participant", "unknown"]
    content: str
    images: list[ReadingImage]
    reply_to: ReadingContextMessage | None
    forwarded_messages: list[ReadingContextMessage]
    truncated: bool


@dataclass(frozen=True)
class Attachment:
    ref: str
    source: str | None
    image: ReadingImage


def _object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("ambiguous snapshot field")
        result[key] = value
    return result


def decode_prefix(raw: bytes | None, limit: int) -> tuple[object, bool]:
    if raw is None:
        return None, False
    if len(raw) <= limit:
        try:
            return json.loads(raw, object_pairs_hook=_object), False
        except (ValueError, RecursionError):
            pass
    return None, True


def snapshot_text(value: object) -> str | None:
    if isinstance(value, str):
        try:
            value.encode("utf-8")
        except UnicodeError:
            return None
        return value
    return None


_ImageKey = tuple[str, int]
_ImageClaim = tuple[_ImageKey, object]


@dataclass
class _Node:
    value: dict[str, object]
    keys: list[_ImageClaim] = field(default_factory=list)
    reply: _Node | None = None
    forwards: list[_Node] = field(default_factory=list)
    truncated: bool = False


class _Context:
    def __init__(self, *, delivery: bool, incomplete: bool, visible_inputs: set[int]):
        self.delivery = delivery
        self.visible_inputs = visible_inputs
        self.root = _Node({}, truncated=incomplete)
        self.claims: Counter[_ImageKey] = Counter()
        self.nodes = 0
        self.chars = _CONTEXT_CHARS
        self.ownership_complete = not incomplete

    def _omit(self, owner: _Node) -> None:
        owner.truncated = True
        self.ownership_complete = False

    def _keys(self, owner: _Node, raw: object, source: str) -> None:
        if raw is None:
            return
        if not isinstance(raw, list) or len(raw) > _INDEX_LIMIT:
            self._omit(owner)
            return
        for_direct = source == "direct"
        for item in raw:
            ref = None
            if for_direct and isinstance(item, dict) and item.get("source") == "quoted":
                # The input manifest can also describe the ordinary reply.
                continue
            if self.delivery:
                index = item
            elif isinstance(item, dict) and item.get("source", None if for_direct else source) == source:
                index = item.get("index")
                ref = item.get("attachment_ref")
                if item.get("status") in ("unavailable", "omitted") or item.get("no_save") is True:
                    ref = False
            else:
                index = None
            if type(index) is not int or not 0 < index <= 2**53 - 1:
                owner.truncated = True
                continue
            key = (source, index)
            self.claims[key] += 1
            owner.keys.append((key, ref))

    def _node(self, owner: _Node, raw: object, source: str, depth: int) -> _Node | None:
        if not isinstance(raw, dict) or self.nodes >= _NODE_LIMIT or depth > _DEPTH_LIMIT:
            self._omit(owner)
            return None
        self.nodes += 1
        text = raw.get("content")
        pointer = raw.get("reply_to_sequence") if self.delivery else None
        if pointer is not None and (type(pointer) is not int or pointer not in self.visible_inputs):
            # Never surface a copied reply body linked to an ineligible input,
            # and never fetch a referenced input's body, even if it is visible.
            owner.truncated = True
            if raw.get("image_indexes") or raw.get("reply_to") or raw.get("forwarded_messages"):
                self.ownership_complete = False
            return None
        if (
            raw.get("no_save") is True or raw.get("content_available") is False
            or raw.get("content_status") == "unavailable"
            or (isinstance(text, str) and text.strip() in _UNAVAILABLE)
        ):
            self._omit(owner)
            return None
        node = _Node(raw, truncated=raw.get("truncated") is True or (text is not None and not isinstance(text, str)))
        if self.delivery and type(raw.get("reply_to_sequence")) is int and not text:
            # A pointer is not retained content and must not be resolved here.
            node.truncated = True
        self._keys(node, raw.get("image_indexes" if self.delivery else "images"), source)
        self.children(node, raw.get("reply_to"), raw.get("forwarded_messages"), depth=depth + 1)
        return node

    def children(self, owner: _Node, reply: object, forwards: object, *, depth: int = 1) -> None:
        # Input forward indexes are node-local, unlike output indexes. A repeated
        # claim in any retained node makes that source/index ambiguous for all.
        if reply is not None:
            owner.reply = self._node(owner, reply, "delivery" if self.delivery else "quoted", depth)
        if forwards is None:
            return
        if not isinstance(forwards, list):
            self._omit(owner)
            return
        for item in forwards[:_NODE_LIMIT]:
            child = self._node(owner, item, "delivery" if self.delivery else "forward", depth)
            if child is not None:
                owner.forwards.append(child)
        if len(forwards) > _NODE_LIMIT:
            self._omit(owner)

    def project(
        self, attachments: list[Attachment], *, complete_attachments: bool, declared_direct: bool,
    ) -> tuple[list[ReadingImage], ReadingContextMessage | None, list[ReadingContextMessage]]:
        by_key: dict[_ImageKey, list[Attachment]] = {}
        direct: list[ReadingImage] = []
        for attachment in attachments:
            source = "delivery" if self.delivery else attachment.source
            index = attachment.image["index"]
            if not self.delivery and not declared_direct and source == "direct" and complete_attachments:
                direct.append(attachment.image)
            if source not in {"direct", "quoted", "forward", "delivery"} or index is None:
                continue
            key = (source, index)
            by_key.setdefault(key, []).append(attachment)
        verified = {
            key: matches[0] for key, matches in by_key.items()
            if (self.ownership_complete or key[0] == "direct") and complete_attachments
            and self.claims[key] == len(matches) == 1
        }
        remaining = _IMAGE_LIMIT
        order = {item.ref: index for index, item in enumerate(attachments)}

        def owned(node: _Node, *, parent_image_order: bool = False) -> list[ReadingImage]:
            nonlocal remaining
            matches = [
                match for key, ref in node.keys
                if (match := verified.get(key)) is not None and (ref is None or ref == match.ref)
            ]
            if parent_image_order:
                matches.sort(key=lambda match: order[match.ref])
            images = [match.image for match in matches[:remaining]]
            node.truncated |= len(images) != len(node.keys)
            remaining -= len(images)
            return images

        def child(node: _Node, parent: _Node) -> ReadingContextMessage | None:
            raw = node.value.get("content")
            decoded = snapshot_text(raw)
            node.truncated |= raw is not None and decoded is None
            text = decoded or ""
            limit = min(_NODE_CHARS, self.chars)
            node.truncated |= len(text) > limit
            text = text[:limit]
            self.chars -= len(text)
            images = owned(node)
            reply, forwards = children(node)
            parent.truncated |= node.truncated
            if not (text.strip() or images or reply or forwards):
                return None
            raw_name = node.value.get("speaker")
            display_name = snapshot_text(raw_name)
            name = display_name.strip() if display_name else ""
            if len(name) > 160 or (raw_name is not None and display_name is None):
                parent.truncated = node.truncated = True
            role = node.value.get("speaker_role", node.value.get("role"))
            return {
                "speaker": name[:160] or None,
                "role": "assistant" if role == "assistant" else (
                    "participant" if role in ("participant", "user") else "unknown"
                ),
                "content": text, "images": images, "reply_to": reply, "forwarded_messages": forwards,
                "truncated": node.truncated,
            }

        def children(node: _Node) -> tuple[ReadingContextMessage | None, list[ReadingContextMessage]]:
            reply = child(node.reply, node) if node.reply is not None else None
            forwards = [value for item in node.forwards if (value := child(item, node)) is not None]
            return reply, forwards

        if self.delivery or declared_direct:
            direct = owned(self.root, parent_image_order=True)
        else:
            self.root.truncated |= len(direct) > remaining
            direct = direct[:remaining]
            remaining -= len(direct)
        reply, forwards = children(self.root)
        return direct, reply, forwards


def project_context(
    *, kind: str, reply: object, forwards: object, indexes: object, incomplete: bool,
    attachments: list[Attachment], complete_attachments: bool, input_images: object, declared_direct: bool,
    visible_inputs: set[int],
) -> tuple[list[ReadingImage], ReadingContextMessage | None, list[ReadingContextMessage], bool]:
    if not kind:
        # Old rows have no nested ownership scheme. Never promote a quoted or
        # forwarded attachment into their message body.
        images = [item.image for item in attachments if item.source not in {"quoted", "forward"}]
        return images[:_IMAGE_LIMIT], None, [], not complete_attachments or len(images) > _IMAGE_LIMIT
    context = _Context(delivery=kind == "delivery", incomplete=incomplete, visible_inputs=visible_inputs)
    if context.delivery:
        context._keys(context.root, indexes, "delivery")
    elif declared_direct:
        context._keys(context.root, input_images, "direct")
    context.children(context.root, reply, forwards)
    direct, reply_to, forwarded = context.project(
        attachments, complete_attachments=complete_attachments, declared_direct=declared_direct,
    )
    return direct, reply_to, forwarded, context.root.truncated or not complete_attachments
