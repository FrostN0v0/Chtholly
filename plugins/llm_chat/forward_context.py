"""Runtime extraction of inbound OneBot merged-forward messages."""

from __future__ import annotations

import asyncio
import re
from secrets import token_hex
from dataclasses import dataclass
from collections.abc import Callable, Iterable, Sequence

from arclet.entari import Session
from satori.element import File, Link, Text, Audio, Image, Quote, Video, Author, Custom, Element, Message

from utils.satori_accounts import is_onebot

from .config import LLMChatConfig
from .core.forward import (
    ForwardNode,
    ForwardSource,
    ForwardedMessage,
    render_forward_node,
    parse_forward_payload,
)
from .image_inputs import ImageInputError, current_image_inputs
from .content.cards import render_card, forward_card_id
from .content.native import element_files, live_message, posted_elements, fetch_forward_image, require_not_withdrawn

_FORWARD_TAGS = {"onebot:forward", "milky:forward"}
_CARD_TAGS = {"onebot:share", "onebot:json", "onebot:xml", "onebot:music", "qq:embed"}
_FORWARD_ID = re.compile(r"[A-Za-z0-9._+/=:-]{1,256}")
_MAX_FORWARD_BUNDLES = 8
_MAX_NESTED_DEPTH = 4


@dataclass(frozen=True, slots=True)
class ForwardReference:
    message_id: str
    source: ForwardSource
    depth: int = 0
    parent_node_ref: str = ""
    embedded: object = None


@dataclass(frozen=True, slots=True)
class _ResolvedNode:
    source: ForwardSource
    node: ForwardNode
    node_ref: str
    speaker_ref: str
    node_index: int
    depth: int
    parent_node_ref: str


ResolvedEntry = _ResolvedNode | ForwardedMessage


def _inline_payload(message: Message, depth: int, remaining: list[int]) -> list[dict[str, object]]:
    if depth > _MAX_NESTED_DEPTH or remaining[0] <= 0:
        return []
    nodes = []
    for child in message.children:
        if not isinstance(child, Message) or isinstance(child, Quote) or remaining[0] <= 0:
            continue
        remaining[0] -= 1
        sender: dict[str, object] = {}
        parts: list[dict[str, object]] = []
        for item in posted_elements(child.children):
            if remaining[0] <= 0:
                break
            remaining[0] -= 1
            if isinstance(item, Author):
                sender = {"user_id": item.id, "name": item.name}
            elif isinstance(item, Text):
                parts.append({"type": "text", "data": {"text": item.text}})
            elif isinstance(item, (File, Image, Audio, Video)):
                parts.append({"type": item.tag, "data": {"url": item.src, "name": item.title}})
            elif isinstance(item, Link):
                parts.append({"type": "share", "data": {"url": item.href, "title": item.dumps(strip=True)}})
            elif isinstance(item, Message) and not isinstance(item, Quote) and item.forward:
                parts.append({"type": "forward", "data": {"messages": _inline_payload(item, depth + 1, remaining)}})
            elif isinstance(item, Custom):
                if item.tag in _FORWARD_TAGS:
                    parts.append({"type": "forward", "data": item.raw().attrs})
                elif item.tag in _CARD_TAGS:
                    parts.append({"type": item.tag.split(":", 1)[1], "data": item.raw().attrs})
        nodes.append({"sender": sender, "message": parts})
    return nodes


def _references(elements: Iterable[Element], source: ForwardSource) -> list[ForwardReference]:
    refs = []
    for element in posted_elements(elements):
        if isinstance(element, Message) and not isinstance(element, Quote) and element.forward and element.children:
            refs.append(ForwardReference("", source, embedded=_inline_payload(element, 0, [512])))
        elif isinstance(element, Custom):
            if element.tag in _FORWARD_TAGS:
                identifier = str(element.raw().attrs.get("id") or "").strip()
            elif element.tag in {"onebot:json", "onebot:xml"}:
                identifier = forward_card_id(element.tag.split(":", 1)[1], element.raw().attrs)
            else:
                continue
            if _FORWARD_ID.fullmatch(identifier):
                refs.append(ForwardReference(identifier, source))
        if len(refs) >= _MAX_FORWARD_BUNDLES:
            break
    return refs


def collect_merged_forward_references(session: Session) -> list[ForwardReference]:
    """Collect current then native quoted forwards, without treating nested quotes as current."""
    refs = _references(getattr(session, "elements", ()), "direct")
    quote = session.quote
    if quote and quote.children:
        refs.extend(_references(quote.children, "quoted"))
    return refs


def _posted_view(elements: Iterable[Element], source: ForwardSource, max_chars: int) -> ForwardedMessage | None:
    if max_chars <= 0:
        return None
    files = element_files(elements)
    pieces = [f"[Attachment {index} ({source}): {file.title or 'unnamed file'}]" for index, file in enumerate(files, 1)]
    remaining = max_chars - sum(len(piece) + 1 for piece in pieces)
    for element in posted_elements(elements):
        if remaining <= 0:
            break
        if isinstance(element, Link):
            card = render_card("link", {"href": element.href, "title": element.dumps(strip=True)})
        elif isinstance(element, Custom) and element.tag in _CARD_TAGS:
            card = render_card(element.tag.split(":", 1)[1], element.raw().attrs)
        else:
            continue
        if card:
            part = f"[Shared link or card: {card}]"
            if len(part) <= remaining:
                pieces.append(part)
                remaining -= len(part) + 1
    if not pieces:
        return None
    return {"speaker": "Posted content", "content": " ".join(pieces)[:max_chars], "source": source}


async def _fetch_forward_payload(session: Session, message_id: str, timeout: float) -> object:
    if session.account.platform == "milky":
        return await asyncio.wait_for(
            session.internal("milky/get_forwarded_messages", forward_id=message_id), timeout=timeout,
        )
    return await asyncio.wait_for(
        session.internal("get_forward_msg", message_id=message_id),
        timeout=timeout,
    )


def _limit_total_chars(
    messages: Sequence[ForwardedMessage],
    max_total_chars: int,
) -> tuple[list[ForwardedMessage], bool]:
    remaining = max_total_chars
    bounded: list[ForwardedMessage] = []
    truncated = False
    for message in messages:
        if remaining <= 0:
            truncated = True
            break
        content = message["content"]
        if len(content) > remaining:
            content = f"{content[:remaining - 1]}…"
            truncated = True
        bounded.append({**message, "content": content})
        remaining -= len(content)
    return bounded, truncated or len(bounded) < len(messages)


async def resolve_merged_forward_messages(
    config: LLMChatConfig,
    session: Session,
    warn: Callable[[str], None],
    *,
    quoted_body: Sequence[Element] | None = None,
) -> list[ForwardedMessage]:
    """Fetch, recursively normalize, and bound merged-forward context for one user turn."""

    direct = getattr(session, "elements", ())
    if quoted_body is not None:
        quoted = quoted_body
        initial = _references(direct, "direct") + _references(quoted, "quoted")
    else:
        quote = session.quote
        quoted = quote.children if quote else ()
        initial = collect_merged_forward_references(session)
        quote_id = getattr(quote, "id", "")
        if quote_id and (
            not quoted or (is_onebot(session.account) and (
                any(reference.source == "quoted" for reference in initial)
                or _posted_view(quoted, "quoted", config.context.forward.max_chars_per_message) is not None
            ))
        ):
            try:
                async with asyncio.timeout(min(4.0, config.context.forward.fetch_timeout)):
                    await require_not_withdrawn(session, quote_id)
                    quoted = (await live_message(session, quote_id)).message
            except Exception as exc:
                quoted = ()
                warn(f"quoted content could not be verified: {type(exc).__name__}")
            initial = [reference for reference in initial if reference.source == "direct"]
            initial.extend(_references(quoted, "quoted"))
    if not initial and not direct and not quoted:
        return []

    max_messages = config.context.forward.max_messages
    max_chars = config.context.forward.max_chars_per_message
    seen: set[str] = set()
    resolved: list[ResolvedEntry] = [
        view for elements, source in ((direct, "direct"), (quoted, "quoted"))
        if (view := _posted_view(elements, source, max_chars)) is not None
    ]
    bundles = 0
    omitted_nodes = 0
    omitted_nested = 0
    speakers: dict[str, str] = {}

    async def resolve_reference(reference: ForwardReference) -> None:
        nonlocal bundles, omitted_nodes, omitted_nested

        if reference.message_id and reference.message_id in seen:
            omitted_nested += 1
            return
        if bundles >= _MAX_FORWARD_BUNDLES or len(resolved) >= max_messages:
            omitted_nested += 1
            return
        if reference.message_id:
            seen.add(reference.message_id)
        bundles += 1
        try:
            payload = reference.embedded
            if payload is None:
                payload = await _fetch_forward_payload(session, reference.message_id, config.context.forward.fetch_timeout)
            nodes = parse_forward_payload(payload)
        except Exception as exc:
            warn(f"merged forward fetch failed: {type(exc).__name__}")
            resolved.append(
                {
                    "speaker": "Merged forward",
                    "content": "[Forwarded content unavailable]",
                    "source": reference.source,
                }
            )
            return
        if not nodes:
            resolved.append(
                {
                    "speaker": "Merged forward",
                    "content": "[Forwarded content unavailable]",
                    "source": reference.source,
                }
            )
            return

        for index, node in enumerate(nodes):
            if len(resolved) >= max_messages:
                omitted_nodes += len(nodes) - index
                return
            node_ref = f"forward_node_{token_hex(8)}"
            speaker_ref = speakers.setdefault(node.speaker_id or node_ref, f"forward_speaker_{token_hex(8)}")
            resolved.append(
                _ResolvedNode(
                    reference.source,
                    node,
                    node_ref,
                    speaker_ref,
                    index + 1,
                    reference.depth,
                    reference.parent_node_ref,
                )
            )
            for part in node.parts:
                if part.kind != "forward":
                    continue
                if (not part.source and part.embedded is None) or reference.depth >= _MAX_NESTED_DEPTH:
                    omitted_nested += 1
                    continue
                if part.embedded is None and not _FORWARD_ID.fullmatch(part.source or ""):
                    omitted_nested += 1
                    continue
                await resolve_reference(ForwardReference(
                    part.source or "", reference.source, reference.depth + 1, node_ref, part.embedded,
                ))

    for index, reference in enumerate(initial):
        if len(resolved) >= max_messages:
            omitted_nested += len(initial) - index
            break
        await resolve_reference(reference)

    image_limit = config.context.forward.max_images
    inputs = current_image_inputs()
    registered_images = 0
    omitted_images = 0
    rendered: list[ForwardedMessage] = []
    for entry in resolved:
        if not isinstance(entry, _ResolvedNode):
            rendered.append(entry)
            continue
        message = render_forward_node(
            entry.node,
            source=entry.source,
            image_descriptions={},
            max_chars=max_chars,
        )
        message.update(
            node_ref=entry.node_ref,
            speaker_ref=entry.speaker_ref,
            node_index=entry.node_index,
            depth=entry.depth,
        )
        if entry.parent_node_ref:
            message["parent_node_ref"] = entry.parent_node_ref
        images: list[dict[str, object]] = []
        for image_index, part in enumerate((part for part in entry.node.parts if part.kind == "image"), start=1):
            view: dict[str, object] = {"index": image_index, "source": "forward", "status": "unavailable"}
            if part.source and inputs is not None and registered_images < image_limit:

                async def load(source: str = part.source) -> bytes:
                    data = await fetch_forward_image(session, source)
                    if data is None:
                        raise ImageInputError("Forwarded image could not be acquired")
                    return data

                try:
                    ref = inputs.register(
                        session,
                        source="forward",
                        key=("download", part.source),
                        load=load,
                        index=image_index,
                    )
                    view = inputs.view(ref)
                    registered_images += 1
                except ImageInputError:
                    omitted_images += 1
            elif part.source:
                view["status"] = "omitted"
                omitted_images += 1
            images.append(view)
        if images:
            message["images"] = images
        rendered.append(message)
    rendered, chars_truncated = _limit_total_chars(rendered, config.context.forward.max_total_chars)
    if omitted_nested:
        warn("merged forward nested content unavailable or exceeded recursion limits")
    if omitted_nodes or chars_truncated:
        warn("merged forward truncated by configured limits")
    if omitted_nested or omitted_nodes or chars_truncated or omitted_images:
        rendered.append(
            {
                "speaker": "Merged forward",
                "content": "[Additional forwarded content omitted by configured limits]",
                "source": initial[0].source if initial else rendered[0]["source"] if rendered else "direct",
            }
        )
    return rendered
