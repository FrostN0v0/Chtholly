"""Model-controlled native messages with ordered rich segments and plain prose bubbles."""

from __future__ import annotations

import re
from typing import Protocol
import asyncio
from dataclasses import dataclass
from collections.abc import Callable, Awaitable

from satori import (
    At,
    Bold,
    Code,
    File,
    Link,
    Text,
    Audio,
    Emoji,
    Image,
    Video,
    Italic,
    Element,
    Message,
    Spoiler,
    Underline,
    Strikethrough,
)
from pydantic import ValidationError
from arclet.entari import Session, MessageChain
from satori.element import Br
from arclet.letoderea import Subscriber
from arclet.entari.plugin.model import PluginDispatcher

from utils.satori_accounts import is_onebot

from ..steering import SteerPending, check_steer_boundary
from ._delivery import send_with_delivery
from ..core.media import has_meaningful_text
from ..core.types import JSONType
from ..core.reply_layout import prose_bubbles
from ..web.policy import WebAccessError, normalize_public_url
from ._registration import register_tool
from ..core.delivery import (
    DeliveryError,
    DeliveryRejected,
    reserve_message,
    clean_delivery_fragment,
    normalize_delivery_delay,
    release_unstarted_message,
    require_llm_chat_delivery,
)
from ..prepared_media import (
    PreparedMedia, confirm_media, consume_media, resolve_media, record_media_receipt, validate_media_delivery,
    prepared_image_delivery_scope,
)
from ._message_models import (
    MESSAGE_SEGMENTS,
    LinkSegment,
    TextSegment,
    BreakSegment,
    EmojiSegment,
    MediaSegment,
    StyleSegment,
    MentionSegment,
    MessageSegment,
)

_NATIVE_EMOJI_ID = re.compile(r"(?:0|[1-9][0-9]{0,9})\Z", re.ASCII)
_STYLES = {
    "bold": Bold,
    "italic": Italic,
    "underline": Underline,
    "strike": Strikethrough,
    "spoiler": Spoiler,
    "code": Code,
}
_MEDIA_MARKERS = {
    Image: "[image]",
    Audio: "[audio]",
    Video: "[video]",
    File: "[file]",
    Message: "[merged forward]",
}


class MentionParticipant(Protocol):
    platform_user_id: str
    display_name: str


MentionResolver = Callable[[Session, str], Awaitable[MentionParticipant | None]]


@dataclass(slots=True)
class SendMsgToolContext:
    """Runtime resolver for opaque current-channel mention targets."""

    resolve_participant: MentionResolver


def _segment_validation_error(error: ValidationError) -> str:
    """Expose bounded schema paths, never Pydantic input, context, or unknown keys."""

    fields = {"type", "text", "target", "url", "id", "media_ref", "style"}
    tags = {"text", "mention", "link", "emoji", "media", "break", "style"}
    reasons = {
        "union_tag_not_found": "missing required type tag",
        "union_tag_invalid": "unsupported type tag",
        "missing": "required field is missing",
        "extra_forbidden": "extra fields are not allowed",
        "string_type": "must be a string",
        "list_type": "must be a list",
        "literal_error": "unsupported value",
        "string_pattern_mismatch": "invalid reference or identifier format",
        "model_type": "must be a tagged segment object",
    }
    diagnostics: list[str] = []
    for item in error.errors(include_url=False, include_context=False, include_input=False)[:6]:
        path = "segments"
        location = item["loc"]
        if location and type(location[0]) is int:
            path += f"[{location[0]}]"
            # A discriminated union adds the known tag before the model field.
            tail = location[2:] if len(location) > 1 and location[1] in tags else location[1:]
            if tail and tail[0] in fields:
                path += f".{tail[0]}"
        if item["type"] in {"union_tag_not_found", "union_tag_invalid"}:
            path += ".type"
        diagnostics.append(f"{path}: {reasons.get(item['type'], 'invalid field value')}")
    return (
        "Invalid send_msg segments: " + "; ".join(diagnostics) + ". "
        'Every segment requires type, e.g. {"type":"text","text":"Hello"}, and only schema fields. '
        "Nothing was sent by this call: correct it, reuse prepared media; never repeat confirmed/unknown sends."
    )


def _clean_segments(segments: object, onebot: bool) -> tuple[list[MessageSegment], str]:
    """Validate the entire input before any resolver, reservation, or send."""

    try:
        parsed = MESSAGE_SEGMENTS.validate_python(segments, strict=True)
    except ValidationError as exc:
        raise DeliveryRejected(_segment_validation_error(exc)) from None
    if not parsed:
        raise DeliveryRejected("segments must contain at least one message segment")
    cleaned: list[MessageSegment] = []
    pending_text: list[str] = []

    def flush_text() -> None:
        if pending_text:
            cleaned.append(TextSegment(type="text", text=clean_delivery_fragment("".join(pending_text), field="text")))
            pending_text.clear()

    for segment in parsed:
        if isinstance(segment, TextSegment):
            pending_text.append(segment.text)
            continue
        flush_text()
        if isinstance(segment, StyleSegment):
            segment = StyleSegment(
                type="style", style=segment.style, text=clean_delivery_fragment(segment.text, field="style.text")
            )
        elif isinstance(segment, LinkSegment):
            try:
                url = normalize_public_url(clean_delivery_fragment(segment.url, field="link.url"))
            except WebAccessError:
                raise DeliveryRejected("link.url must be a public HTTP(S) URL") from None
            segment = LinkSegment(type="link", url=url, text=clean_delivery_fragment(segment.text, field="link.text"))
        elif isinstance(segment, EmojiSegment):
            if not onebot or _NATIVE_EMOJI_ID.fullmatch(segment.id) is None:
                raise DeliveryRejected("Native emoji requires a canonical numeric OneBot face ID of at most 10 digits")
        cleaned.append(segment)
    flush_text()
    authored = "".join(
        segment.text
        if isinstance(segment, (TextSegment, StyleSegment, LinkSegment))
        else "\n"
        if isinstance(segment, BreakSegment)
        else "\ufffc"
        for segment in cleaned
    )
    if clean_delivery_fragment(authored, field="segments") != authored:
        raise DeliveryRejected("Reserved control content cannot span message segment boundaries")
    return cleaned, authored


def _validate_media(item: PreparedMedia, onebot: bool) -> None:
    element = item.element
    if type(element) not in _MEDIA_MARKERS:
        raise DeliveryRejected("Prepared media contains an unsupported native element")
    if type(element) is not Message:
        if element.children:
            raise DeliveryRejected("Prepared media must not contain nested native elements")
        return
    if not onebot:
        raise DeliveryRejected("Merged forward delivery is unsupported on this platform")
    if (
        element.id is not None
        or element.forward is not True
        or not element.children
        or any(key not in {"id", "forward"} or value != getattr(element, key) for key, value in element._attrs.items())
    ):
        raise DeliveryRejected("Prepared merged forward has an unsafe native structure")
    for node in element.children:
        if (
            type(node) is not Message
            or node.id is not None
            or node.forward is not None
            or not node.children
            or any(key not in {"id", "forward"} or value != getattr(node, key) for key, value in node._attrs.items())
            or any(type(child) is not Text or child.children for child in node.children)
        ):
            raise DeliveryRejected("Prepared merged forward has an unsafe native structure")


def _display_name(value: object, user_id: str) -> str:
    """Never use platform identity as a visible fallback or historical mention."""

    text = str(value or "").strip()
    if not text or text == user_id or user_id in text:
        return "participant"
    try:
        cleaned = clean_delivery_fragment(text, field="mention display name")
        return cleaned if has_meaningful_text(cleaned) else "participant"
    except DeliveryError:
        return "participant"


async def _resolve_mentions(
    session: Session,
    segments: list[MessageSegment],
    runtime: SendMsgToolContext,
) -> dict[str, tuple[str, str]]:
    resolved: dict[str, tuple[str, str]] = {}
    for segment in segments:
        if not isinstance(segment, MentionSegment):
            continue
        ref = segment.target
        if ref in resolved:
            continue
        if ref == "current_user":
            user = getattr(session.event, "user", None)
            member = getattr(session.event, "member", None)
            user_id = str(getattr(user, "id", "") or "").strip()
            name = getattr(member, "nick", "") or getattr(user, "name", "") or getattr(user, "nick", "")
            is_bot = getattr(user, "is_bot", False)
        else:
            participant = await runtime.resolve_participant(session, ref)
            if participant is None:
                raise DeliveryRejected("Mention target is unavailable in the current channel")
            user_id = str(participant.platform_user_id or "").strip()
            name = participant.display_name
            is_bot = getattr(participant, "is_bot", False)
        if not user_id:
            raise DeliveryRejected("Mention target has no deliverable platform identity")
        if is_bot or user_id == str(session.account.self_id):
            raise DeliveryRejected("Mention target cannot be a bot")
        resolved[ref] = (user_id, _display_name(name, user_id))
    return resolved


def _compose(
    segments: list[MessageSegment],
    mentions: dict[str, tuple[str, str]],
    media: tuple[PreparedMedia, ...],
    onebot: bool,
) -> tuple[MessageChain, str]:
    elements: list[Element] = []
    visible: list[str] = []
    prepared = iter(media)
    for segment in segments:
        if isinstance(segment, TextSegment):
            elements.append(Text(segment.text))
            visible.append(segment.text)
        elif isinstance(segment, MentionSegment):
            user_id, name = mentions[segment.target]
            elements.append(At(user_id, name=name))
            visible.append(f"@{name}")
        elif isinstance(segment, LinkSegment):
            elements.append(Link(segment.url)(Text(segment.text)))
            visible.append(
                f"{segment.text} ({segment.url})" if onebot else segment.text or segment.url
            )
        elif isinstance(segment, EmojiSegment):
            elements.append(Emoji(segment.id))
            visible.append("[native emoji]")
        elif isinstance(segment, MediaSegment):
            item = next(prepared)
            elements.append(item.element)
            visible.append(item.history_marker or _MEDIA_MARKERS[type(item.element)])
        elif isinstance(segment, BreakSegment):
            elements.append(Br())
            visible.append("\n")
        elif isinstance(segment, StyleSegment):
            elements.append(_STYLES[segment.style](Text(segment.text)))
            visible.append(segment.text)
    return MessageChain(elements), "".join(visible)


def register_send_msg(
    dispatcher: PluginDispatcher[JSONType],
    runtime: SendMsgToolContext,
) -> Subscriber[JSONType]:
    """Register the sole model-controlled native message delivery tool."""

    async def send_msg(
        session: Session,
        segments: list[
            TextSegment | MentionSegment | LinkSegment | EmojiSegment | MediaSegment | BreakSegment | StyleSegment
        ],
        delay_seconds: float | None = None,
        reply_to_ref: str | None = None,
    ) -> JSONType:
        """Send a native message in exact segment order, or separate plain prose beats into chat bubbles.

        Every segment object MUST include its explicit type tag, including text. For example:
        {"segments":[{"type":"text","text":"Hello"}]}. A text object containing only text is invalid.
        Other complete segment shapes are {"type":"mention","target":"current_user"},
        {"type":"link","url":"https://example.org/","text":"Source"}, {"type":"emoji","id":"14"},
        {"type":"break"}, and {"type":"style","style":"bold","text":"Important"}.
        For media use {"type":"media","media_ref":<exact string returned by preparation>}; do not send
        a placeholder, infer a reference or prepare the same resource again to correct a rejected call.

        In text-only content, line breaks between ordinary conversational beats create separate bubbles.
        Keep deliberate lists, code, quotes and other structured text intact; rich segment chains stay together.
        Media can follow earlier text or be included in the same message when supported.
        Text is literal, never Satori markup. Place mentions exactly where direct address belongs; use current_user
        or an opaque current-channel participant_ref, never a raw ID.
        Only pass fields declared in this run's schema. Never pass history references or platform message IDs.
        Media references are scoped to this generation and consumed on a send attempt. On OneBot, audio,
        video, files and merged forwards must each be a standalone message.
        Links require public HTTP(S) URLs; OneBot emoji IDs must be numeric. Unsupported composites are rejected,
        never split or retried through another delivery path.
        Once your messages answer the request, finish without restating them. Add text only for a real supplement.

        Args:
            segments: Tagged text, mention, link, emoji, media, break, or style segments, in exact visible order.
            delay_seconds: Target interval from the preceding confirmed or possibly confirmed delivery.
            reply_to_ref: Exact reply_to_ref shown on the current group input you are answering.
                Use separate calls and each input's own reference for different members. In shared
                turns, omit for a group-wide message. Never use a raw ID, history reference, or guess.
        Returns:
            A confirmed receipt with the number of messages and media items delivered.
        """

        delivery_state = require_llm_chat_delivery()
        if delivery_state.delivery_attempts > delivery_state.confirmed_deliveries:
            raise DeliveryRejected("A previous delivery outcome is unknown; do not send or resend")
        onebot = is_onebot(session.account)
        parsed, authored = _clean_segments(segments, onebot)
        delay = normalize_delivery_delay(delay_seconds)
        refs = [segment.media_ref for segment in parsed if isinstance(segment, MediaSegment)]
        media = resolve_media(session, refs) if refs else ()
        if media:
            await validate_media_delivery(session, media)
        for item in media:
            _validate_media(item, onebot)
        if (
            onebot
            and len(parsed) != 1
            and any(type(item.element) in {Audio, Video, File, Message} for item in media)
        ):
            raise DeliveryRejected("OneBot audio, video, file, and merged forward require a standalone media message")
        try:
            mentions = await _resolve_mentions(session, parsed, runtime)
        except asyncio.CancelledError:
            raise
        except DeliveryError:
            raise
        except Exception as exc:
            raise DeliveryError(f"send_msg mention resolution failed: {type(exc).__name__}") from None
        plain_text = all(isinstance(item, (TextSegment, BreakSegment)) for item in parsed)
        bubbles = prose_bubbles(authored) if plain_text else ()
        if len(bubbles) > 1:
            messages = ((MessageChain([Text(bubble)]), bubble) for bubble in bubbles)
        else:
            messages = iter((_compose(parsed, mentions, media, onebot),))
        text_message = any(not isinstance(segment, (MediaSegment, BreakSegment)) for segment in parsed)
        sent = 0

        def before_start() -> None:
            consume_media(media)

        for payload, projection in messages:
            check_steer_boundary()
            state = reserve_message(projection, media_count=len(media), text_message=text_message)
            previous_attempts = state.delivery_attempts
            previous_media_receipts = state.confirmed_media_deliveries
            try:
                with prepared_image_delivery_scope(session, media):
                    await send_with_delivery(
                        session,
                        payload,
                        state,
                        delay_seconds=delay,
                        texts=(projection,),
                        media=len(media),
                        text_message=text_message,
                        before_start=before_start if media else None,
                        reply_to_ref=reply_to_ref,
                    )
            except BaseException as exc:
                if state.delivery_attempts == previous_attempts:
                    release_unstarted_message(state, projection, media_count=len(media), text_message=text_message)
                if not isinstance(exc, Exception) or isinstance(exc, SteerPending):
                    raise
                if state.delivery_attempts > state.confirmed_deliveries:
                    raise DeliveryError(
                        f"send_msg stopped after {sent} confirmed messages; the next delivery outcome is unknown; "
                        "do not resend"
                    ) from None
                if sent:
                    raise DeliveryError(f"send_msg stopped after {sent} confirmed messages; do not resend them") from None
                if isinstance(exc, DeliveryRejected):
                    raise
                raise DeliveryError(f"send_msg was not sent: {type(exc).__name__}") from None
            finally:
                if media and state.confirmed_media_deliveries > previous_media_receipts:
                    record_media_receipt(media)
            sent += 1
        if media:
            await confirm_media(media)
        return {
            "status": "delivered",
            "messages": sent,
            "media_count": len(media),
        }

    return register_tool(dispatcher, send_msg)


__all__ = ["SendMsgToolContext", "register_send_msg"]
