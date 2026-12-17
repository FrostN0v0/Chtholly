"""Message pacing and receipt tracking for llm_chat generations."""

from __future__ import annotations

import re
import math
import time
from typing import Literal
import asyncio
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import field, dataclass
from collections.abc import Mapping, Callable, Iterator, Sequence, Awaitable

from .media import has_meaningful_text, strip_internal_media_records
from .media_delivery import strip_media_unavailable_marker
from .reply_layout import has_structured_layout

DeliveryMode = Literal["segments"]
_END_OF_RESPONSE = "[END_OF_RESPONSE]"
_TRAILING_END_OF_RESPONSE = re.compile(rf"(?:\s*{re.escape(_END_OF_RESPONSE)})+\s*$")
_INTERNAL_PARTICIPANT_REF = re.compile(r"(?<!\w)participant_[0-9a-f]{10}(?!\w)", re.IGNORECASE)
_INTERNAL_IMAGE_REF = re.compile(
    r"(?<!\w)(?:web_ref_[0-9a-f]{24}|(?:image|message|page|input|reference|output)_[0-9a-f]{32})(?!\w)",
    re.IGNORECASE,
)
_PREPARED_MEDIA_REF = re.compile(r"(?<!\w)media_[0-9a-f]{32}(?!\w)", re.IGNORECASE)


@dataclass(frozen=True)
class DeliveryLimits:
    min_interval_seconds: float
    default_interval_seconds: float
    max_interval_seconds: float


DEFAULT_DELIVERY_LIMITS = DeliveryLimits(
    min_interval_seconds=1.1,
    default_interval_seconds=1.2,
    max_interval_seconds=5.0,
)


class DeliveryError(RuntimeError):
    """A sanitized delivery validation or execution error."""


class DeliveryRejected(DeliveryError):
    """A request rejected before any transport side effect."""


@dataclass
class DeliveryState:
    limits: DeliveryLimits = DEFAULT_DELIVERY_LIMITS
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep
    clock: Callable[[], float] = time.monotonic
    mode: DeliveryMode | None = None
    text_messages: int = 0
    media_messages: int = 0
    text_chars: int = 0
    last_delivery_at: float | None = None
    delivery_attempts: int = 0
    confirmed_deliveries: int = 0
    confirmed_text_deliveries: int = 0
    confirmed_media_deliveries: int = 0
    delivered_texts: list[str] = field(default_factory=list)


_DELIVERY_STATE: ContextVar[DeliveryState | None] = ContextVar(
    "llm_chat_delivery_state",
    default=None,
)


def _clamp_float(value: float, minimum: float, maximum: float) -> float:
    return min(maximum, max(minimum, value))


def normalize_delivery_limits(
    min_interval_seconds: float,
    default_interval_seconds: float,
    max_interval_seconds: float,
) -> DeliveryLimits:
    return DeliveryLimits(min_interval_seconds, default_interval_seconds, max_interval_seconds)


def strip_trailing_end_of_response(text: str) -> str:
    """Remove one or more reserved end markers only from the response tail."""

    return _TRAILING_END_OF_RESPONSE.sub("", text)


def contains_internal_participant_reference(value: object) -> bool:
    """Detect opaque participant references inside model-authored tool arguments."""

    if isinstance(value, str):
        return _INTERNAL_PARTICIPANT_REF.search(value) is not None
    if isinstance(value, Mapping):
        return any(
            contains_internal_participant_reference(key) or contains_internal_participant_reference(item)
            for key, item in value.items()
        )
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray)):
        return any(contains_internal_participant_reference(item) for item in value)
    return False


def contains_internal_image_reference(value: object) -> bool:
    """Detect opaque image references inside model-authored values."""

    if isinstance(value, str):
        return _INTERNAL_IMAGE_REF.search(value) is not None
    if isinstance(value, Mapping):
        return any(
            contains_internal_image_reference(key) or contains_internal_image_reference(item)
            for key, item in value.items()
        )
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray)):
        return any(contains_internal_image_reference(item) for item in value)
    return False


def clean_delivery_fragment(text: object, *, field: str) -> str:
    """Validate one fragment without trimming spacing or requiring standalone meaning."""
    if not isinstance(text, str):
        raise DeliveryRejected(f"{field} must be a string")
    if _END_OF_RESPONSE in text or "[MEDIA_UNAVAILABLE]" in text or strip_internal_media_records(text) != text:
        raise DeliveryRejected("Message fragments cannot contain reserved control records")
    cleaned = _INTERNAL_PARTICIPANT_REF.sub("[member]", text)
    cleaned = _INTERNAL_IMAGE_REF.sub("[image]", cleaned)
    return _PREPARED_MEDIA_REF.sub("[media]", cleaned)


def normalize_delivery_text(text: object, *, field: str) -> str:
    """Return model-authored delivery text without internal control records."""

    if not isinstance(text, str):
        raise DeliveryRejected(f"{field} must be a string")
    normalized = strip_trailing_end_of_response(
        strip_media_unavailable_marker(strip_internal_media_records(text))
    )
    normalized = _INTERNAL_PARTICIPANT_REF.sub("该成员", normalized)
    normalized = _INTERNAL_IMAGE_REF.sub("该图片", normalized)
    normalized = _PREPARED_MEDIA_REF.sub("[media]", normalized)
    if not has_meaningful_text(normalized):
        raise DeliveryRejected("Delivery text is empty, punctuation-only, or reserved for internal control")
    trimmed = normalized.strip()
    return normalized if normalized != trimmed and has_structured_layout(normalized) else trimmed


@contextmanager
def llm_chat_delivery_scope(state: DeliveryState) -> Iterator[None]:
    """Expose one isolated delivery state during an llm_chat generation."""

    token = _DELIVERY_STATE.set(state)
    try:
        yield
    finally:
        _DELIVERY_STATE.reset(token)


def current_llm_chat_delivery() -> DeliveryState | None:
    """Return the active delivery state without requiring llm_chat scope."""

    return _DELIVERY_STATE.get()


def require_llm_chat_delivery() -> DeliveryState:
    """Reject text delivery outside the active llm_chat generation."""

    state = current_llm_chat_delivery()
    if state is None:
        raise DeliveryRejected("Delivery tools are unavailable outside llm_chat generation")
    return state


def reserve_message_for_state(
    state: DeliveryState, text: str, *, media_count: int = 0, text_message: bool = True
) -> DeliveryState:
    """Reserve a single native payload without changing its visible projection."""
    if not isinstance(text, str) or (not has_meaningful_text(text) and media_count == 0):
        raise DeliveryRejected("Message must contain visible text, a mention, emoji, or media")
    if type(media_count) is not int or media_count < 0:
        raise DeliveryRejected("Invalid media segment count")
    state.mode = "segments"
    state.text_messages += int(text_message)
    state.text_chars += len(text)
    state.media_messages += media_count
    return state


def reserve_message(text: str, *, media_count: int = 0, text_message: bool = True) -> DeliveryState:
    """Reserve one complete message atomically without rewriting its ordered projection."""
    return reserve_message_for_state(
        require_llm_chat_delivery(), text, media_count=media_count, text_message=text_message
    )


def release_unstarted_message(
    state: DeliveryState, text: str, *, media_count: int = 0, text_message: bool = True
) -> None:
    """Release only a reservation rejected before the native send boundary."""
    state.text_messages -= int(text_message)
    state.text_chars -= len(text)
    state.media_messages -= media_count
    if not state.text_messages and not state.media_messages:
        state.mode = None


def normalize_delivery_delay(delay_seconds: object) -> float | None:
    """Validate a model-provided target delay without exposing its value."""

    if delay_seconds is None:
        return None
    if isinstance(delay_seconds, bool) or not isinstance(delay_seconds, (int, float)):
        raise DeliveryRejected("delay_seconds must be a number or null")
    normalized = float(delay_seconds)
    return normalized if math.isfinite(normalized) else None


def delivery_interval_seconds(limits: DeliveryLimits, delay_seconds: float | None = None) -> float:
    if delay_seconds is None:
        return limits.default_interval_seconds
    return _clamp_float(delay_seconds, limits.min_interval_seconds, limits.max_interval_seconds)


async def wait_for_delivery(
    state: DeliveryState,
    delay_seconds: float | None = None,
) -> None:
    """Wait until the administrator-configured inter-message interval elapses."""

    if state.last_delivery_at is None:
        return
    target = delivery_interval_seconds(state.limits, delay_seconds)
    elapsed = max(0.0, state.clock() - state.last_delivery_at)
    remaining = target - elapsed
    if remaining > 0.0:
        await state.sleep(remaining)


def mark_delivery_attempt(state: DeliveryState) -> None:
    """Record a send attempt whose remote outcome may be unknown."""

    state.delivery_attempts += 1
    state.last_delivery_at = state.clock()


def mark_delivery_success(
    state: DeliveryState,
    texts: Sequence[str] = (),
    *,
    media: bool | int = False,
    text_message: bool | None = None,
) -> None:
    """Record a confirmed send and append delivered texts in order."""

    state.delivery_attempts += 1
    state.confirmed_deliveries += 1
    if text_message if text_message is not None else bool(texts):
        state.confirmed_text_deliveries += 1
    if media:
        state.confirmed_media_deliveries += int(media)
    state.last_delivery_at = state.clock()
    state.delivered_texts.extend(texts)


def render_delivered_text(state: DeliveryState) -> str:
    """Render confirmed text deliveries as one logical assistant turn."""

    return "\n\n".join(state.delivered_texts)
