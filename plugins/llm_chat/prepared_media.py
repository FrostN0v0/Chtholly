"""Generation-local, single-use media prepared for model-controlled message delivery."""

from __future__ import annotations

import base64
import asyncio
from hashlib import sha256
import logging
from secrets import token_hex
import binascii
from contextlib import contextmanager, asynccontextmanager
from contextvars import ContextVar
from dataclasses import field, dataclass
from collections.abc import Mapping, Callable, Iterator, Sequence, Awaitable, AsyncIterator

from satori import Image, Element
from arclet.entari import Session

from .core.image_origin import ImageOrigin
from .core.types import JSONType
from .core.delivery import DeliveryRejected, require_llm_chat_delivery
from .image_inputs import ImageInputError, current_image_inputs
from .core.tool_trace import record_tool_evidence, current_tool_execution_ref
from .core.media_delivery import MediaKind, ImageProvenance, MediaDeliveryRequirements, current_media_requirements

_Callback = Callable[[], Awaitable[None]]
_MAX_ITEM_BYTES = 10 * 1024 * 1024
_MAX_PREPARED_BYTES = 60 * 1024 * 1024
_KINDS: dict[str, MediaKind] = {
    "img": "image", "image": "image", "audio": "audio", "video": "video", "file": "file", "message": "message",
}
_LOGGER = logging.getLogger(__name__)


@dataclass(slots=True)
class PreparedMedia:
    ref: str
    element: Element
    byte_count: int
    tool_name: str
    history_marker: str
    provenance: ImageProvenance | None
    execution_ref: str
    metadata: dict[str, object]
    on_confirm: _Callback | None = None
    consumed: bool = False
    confirmed: bool = False
    receipt_recorded: bool = False
    image_ref: str = ""
    resource_ref: str = ""
    content_digest: str = ""
    origin: ImageOrigin | None = None
    no_save: bool = False
    image_source: str = ""

    @property
    def kind(self) -> MediaKind:
        return _KINDS[self.element.tag]

    def describe(self) -> dict[str, JSONType]:
        result: dict[str, JSONType] = {
            "status": "prepared",
            "media_ref": self.ref,
            "kind": self.kind,
            "bytes": self.byte_count,
            "source_tool": self.tool_name,
            "guidance": "Not sent. Place this media_ref in a send_msg media segment to deliver it once this turn.",
        }
        if self.image_ref:
            result["image_ref"] = self.image_ref
        if self.resource_ref:
            result["resource_ref"] = self.resource_ref
        return result


@dataclass(slots=True)
class _PreparedMediaState:
    owner: tuple[str, str, str, str] | None = None
    entries: dict[str, PreparedMedia] = field(default_factory=dict)
    byte_count: int = 0
    closed: bool = False


_ACTIVE: ContextVar[_PreparedMediaState | None] = ContextVar("llm_chat_prepared_media", default=None)
_DELIVERY_IMAGES: ContextVar[tuple[Session, list[PreparedMedia]] | None] = ContextVar(
    "llm_chat_prepared_delivery_images", default=None,
)


@contextmanager
def prepared_image_delivery_scope(session: Session, media: Sequence[PreparedMedia]) -> Iterator[None]:
    images = [item for item in media if isinstance(item.element, Image)]
    token = _DELIVERY_IMAGES.set((session, images))
    try:
        yield
    finally:
        images.clear()  # also invalidate context inherited by detached tasks
        _DELIVERY_IMAGES.reset(token)


def confirmed_prepared_images(session: Session) -> dict[int, tuple[ImageOrigin | None, bool, str]]:
    """Use live element identity, not equal pixels or the surrounding tool call."""
    current = _DELIVERY_IMAGES.get()
    if current is None:
        return {}
    sender, items = current
    if (
        sender.event is not session.event or sender.account.platform != session.account.platform
        or sender.account.self_id != session.account.self_id or sender.channel.id != session.channel.id
    ):
        return {}
    result: dict[int, tuple[ImageOrigin | None, bool, str]] = {}
    for item in items:
        if not item.consumed:
            continue
        key = id(item.element)
        if key in result:
            result[key] = (None, item.no_save or result[key][1], "")
        else:
            result[key] = (item.origin, item.no_save, item.image_source)
    return result


def _state(session: Session | None = None) -> _PreparedMediaState:
    require_llm_chat_delivery()
    state = _ACTIVE.get()
    if state is None or state.closed:
        raise DeliveryRejected("Prepared media is unavailable outside the active generation")
    if session is not None:
        owner = (session.account.platform, session.account.self_id, session.channel.id, session.user.id)
        if state.owner is None:
            state.owner = owner
        elif state.owner != owner:
            raise DeliveryRejected("Prepared media belongs to another conversation")
    return state


@asynccontextmanager
async def prepared_media_scope() -> AsyncIterator[None]:
    state = _PreparedMediaState()
    token = _ACTIVE.set(state)
    try:
        yield
    finally:
        state.closed = True
        _ACTIVE.reset(token)
        state.entries.clear()
        state.byte_count = 0


def prepare_media(
    session: Session,
    element: Element,
    *,
    byte_count: int,
    tool_name: str,
    history_marker: str = "",
    on_confirm: _Callback | None = None,
    provenance: ImageProvenance | None = None,
    metadata: Mapping[str, object] | None = None,
    image_ref: str = "",
    resource_ref: str = "",
    origin: ImageOrigin | None = None,
    no_save: bool = False,
) -> dict[str, JSONType]:
    """Store validated bytes without sending, reserving delivery, or publishing history."""
    state = _state(session)
    if element.tag not in _KINDS:
        raise DeliveryRejected("Unsupported prepared media element")
    if type(byte_count) is not int or byte_count < 0 or byte_count > _MAX_ITEM_BYTES:
        raise DeliveryRejected("Prepared media exceeds the size limit")
    if element.tag != "message" and byte_count == 0:
        raise DeliveryRejected("Prepared media is empty")
    ensure_media_capacity(byte_count)
    ref = f"media_{token_hex(16)}"
    if isinstance(element, Image):
        from .agent_context import current_agent_access, current_agent_access_is_live
        from .image_resources.restrictions import forbids_saving

        access = current_agent_access()
        no_save = no_save or bool(
            access is not None and current_agent_access_is_live() and forbids_saving(access.raw_user_text)
        )
    item = PreparedMedia(
        ref,
        element,
        byte_count,
        tool_name,
        history_marker,
        provenance,
        current_tool_execution_ref(),
        dict(metadata or {}),
        on_confirm,
        image_ref=image_ref,
        resource_ref=resource_ref,
        content_digest=_content_identity(element, byte_count),
        origin=origin if isinstance(element, Image) and not no_save else None,
        no_save=no_save,
        image_source=element.src if isinstance(element, Image) else "",
    )
    state.entries[ref] = item
    state.byte_count += byte_count
    return item.describe()


def ensure_media_capacity(byte_count: int) -> None:
    state = _state()
    if state.byte_count + byte_count > _MAX_PREPARED_BYTES:
        raise DeliveryRejected("Prepared media exceeds the generation memory limit")


def prepared_media_metadata() -> tuple[Mapping[str, object], ...]:
    return tuple(item.metadata for item in _state().entries.values())


def resolve_media(session: Session, refs: Sequence[str]) -> tuple[PreparedMedia, ...]:
    state = _state(session)
    resolved = []
    for ref in refs:
        item = state.entries.get(ref) if isinstance(ref, str) else None
        if item is None or item.consumed:
            raise DeliveryRejected("Media reference is unavailable, expired, or already used")
        resolved.append(item)
    return tuple(resolved)


async def validate_media_delivery(session: Session, items: Sequence[PreparedMedia]) -> None:
    requirements = current_media_requirements()
    if requirements is None or not any(item.kind == "image" for item in items):
        return
    inputs = current_image_inputs()
    if inputs is not None:
        try:
            if requirements.intent.requires_source_edit:
                inputs.refresh_edit_target(session)
            for item in items:
                proof = item.provenance
                if item.kind == "image" and proof is not None and proof.source_image_ref:
                    source = await inputs.resolve(session, proof.source_image_ref, purpose="edit")
                    if source.digest != proof.source_digest:
                        raise DeliveryRejected("The prepared edit does not match its original pixels")
        except ImageInputError as exc:
            raise DeliveryRejected(str(exc)) from None
    if "image" in requirements.missing_kinds and any(
        item.kind == "image" and not requirements.accepts(item.provenance) for item in items
    ):
        raise DeliveryRejected("The requested image must use the actual source and visual references; do not send a substitute")


def consume_media(items: Sequence[PreparedMedia]) -> None:
    state = _state()
    unique = {item.ref: item for item in items}
    if any(item.consumed or state.entries.get(ref) is not item for ref, item in unique.items()):
        raise DeliveryRejected("Media reference is unavailable, expired, or already used")
    for ref, item in unique.items():
        item.consumed = True
        del state.entries[ref]
        state.byte_count -= item.byte_count


def record_media_receipt(items: Sequence[PreparedMedia]) -> None:
    """Retain confirmation before any post-send bookkeeping can raise."""
    requirements = current_media_requirements()
    if requirements is None:
        return
    for item in items:
        if not item.receipt_recorded:
            item.receipt_recorded = True
            requirements.receipts.append((item.kind, item.provenance))


async def confirm_media(items: Sequence[PreparedMedia]) -> None:
    for item in {item.ref: item for item in items}.values():
        if item.confirmed:
            continue
        if not item.consumed:
            raise DeliveryRejected("Cannot confirm media before its send attempt")
        item.confirmed = True
        record_tool_evidence(
            {
                "prepared_media": [
                    {
                        "source_tool": item.tool_name,
                        "source_execution_ref": item.execution_ref,
                        "kind": item.kind,
                        "bytes": item.byte_count,
                        "confirmed": True,
                        **item.metadata,
                    }
                ]
            }
        )
        if item.on_confirm is not None:
            try:
                await item.on_confirm()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                _LOGGER.warning("Confirmed media bookkeeping failed (%s)", type(exc).__name__)


def list_prepared_media() -> list[dict[str, JSONType]]:
    return [item.describe() for item in _state().entries.values()]


def pending_requested_media(requirements: MediaDeliveryRequirements) -> list[dict[str, JSONType]]:
    missing = requirements.missing_kinds
    edits = requirements.missing_edit_sources
    return [
        item.describe() for item in _state().entries.values()
        if item.kind in missing and (item.kind != "image" or requirements.accepts(item.provenance))
        and (item.kind != "image" or not edits or requirements.edit_sources.get(item.image_ref) in edits)
    ]


def _content_identity(element: Element, byte_count: int) -> str:
    source = getattr(element, "src", "")
    if isinstance(source, str) and source.startswith("data:"):
        header, separator, encoded = source.partition(",")
        if separator and header.casefold().endswith(";base64") and len(encoded) <= ((_MAX_ITEM_BYTES + 2) // 3) * 4:
            try:
                data = base64.b64decode(encoded, validate=True)
            except (ValueError, binascii.Error):
                raise DeliveryRejected("Prepared media has invalid inline bytes") from None
            if len(data) != byte_count:
                raise DeliveryRejected("Prepared media byte count does not match its retained bytes")
            return "sha256:" + sha256(data).hexdigest()
    # Merged native messages have immutable structured content rather than one
    # byte blob. This is an identity of that content, never authorization by URL.
    return "element-sha256:" + sha256(str(element).encode("utf-8")).hexdigest()


def media_reference_identity(session: Session, media_ref: str) -> str:
    """Identify live prepared content without consuming, reserving, or delivering it."""
    return resolve_media(session, [media_ref])[0].content_digest
