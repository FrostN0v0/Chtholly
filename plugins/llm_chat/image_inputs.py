"""Bounded, generation-local authoritative image acquisition and authorization."""

from __future__ import annotations

from types import MappingProxyType
from typing import TYPE_CHECKING, Literal
import re
import asyncio
from hashlib import sha256
from pathlib import Path
from secrets import token_hex
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import replace, dataclass
from collections.abc import Mapping, Callable, Hashable, Iterator, Sequence, Awaitable

from arclet.entari import Session
from utils.request_text import request_clauses

from .agent_attachments import (
    MAX_INPUT_ATTACHMENTS,
    store_agent_attachment,
    remove_agent_attachments,
)
from .core.image_source import IMAGE_FETCH_MAX_BYTES, raw_to_image_data_url
from .core.self_reference import load_self_reference_image
from .core.media_delivery import build_media_intent, current_media_requirements

if TYPE_CHECKING:
    from .steering import SteeringState

ImageSource = Literal["direct", "quoted", "forward", "channel", "avatar", "web", "web_page", "persona", "generated"]
ImagePurpose = Literal["inspect", "send", "edit", "reference", "collect"]
ImageSpeakerRole = Literal["current_user", "assistant", "participant", "unknown"]
ImageMessageContext = Literal["current_input", "reply_to", "forward", "channel", "reference"]
MAX_IMAGE_INPUT_BYTES = 60 * 1024 * 1024
_ALLOWED_MIMES = frozenset({"image/png", "image/jpeg", "image/webp", "image/gif"})
_PERMISSIONS: dict[str, frozenset[str]] = {
    "direct": frozenset({"inspect", "send", "edit", "reference", "collect"}),
    "quoted": frozenset({"inspect", "send", "edit", "reference", "collect"}),
    "forward": frozenset({"inspect", "send", "edit", "reference"}),
    "channel": frozenset({"inspect", "send", "edit", "reference", "collect"}),
    "avatar": frozenset({"inspect", "send", "edit", "reference"}),
    "web": frozenset({"inspect", "send", "edit", "reference"}),
    "web_page": frozenset({"inspect", "send", "edit", "reference"}),
    "persona": frozenset({"reference"}),
    "generated": frozenset({"inspect", "send", "edit", "reference", "collect"}),
}


class ImageInputError(RuntimeError):
    """An image reference is unauthorized, unavailable, or exceeds its bound."""


@dataclass(frozen=True, slots=True)
class ImageSnapshot:
    data: bytes
    mime: str
    source: str
    image_ref: str
    digest: str
    attachment: Mapping[str, object] | None = None
    audit_status: str = "unrecorded"
    speaker_role: ImageSpeakerRole = "unknown"
    message_context: ImageMessageContext = "reference"
    resource_ref: str = ""
    no_save: bool = False
    collection_allowed: bool = False
    produced: bool = False
    source_site: str = ""


@dataclass(frozen=True, slots=True)
class ImageInspection:
    image_ref: str
    data: bytes
    mime: str


@dataclass(frozen=True, slots=True)
class _Pixels:
    data: bytes
    mime: str
    digest: str


@dataclass(slots=True)
class _Acquisition:
    load: Callable[[], Awaitable[bytes]] | None
    task: asyncio.Task[_Pixels] | None = None
    pixels: _Pixels | None = None
    error: str = ""


@dataclass(slots=True)
class _Input:
    source: ImageSource
    index: int
    acquisition: _Acquisition
    snapshot: ImageSnapshot | None = None
    owner: tuple[str, ...] = ()
    original_index: int = 0
    steer_sequence: int = 1
    speaker_role: ImageSpeakerRole = "unknown"
    message_context: ImageMessageContext = "reference"
    observation: Literal["unobserved", "pixels", "description"] = "unobserved"
    description: str = ""
    resource_ref: str = ""
    no_save: bool = False
    collection_allowed: bool = False
    source_message_id: str = ""
    source_index: int = 0
    source_cursor: str = ""
    produced: bool = False
    source_site: str = ""


def _session_owner(session: Session) -> tuple[str, ...]:
    account = session.account
    event = getattr(session, "event", None)
    message = getattr(event, "message", None)
    user = getattr(session, "user", None)
    return (
        str(getattr(account, "platform", "")),
        str(account.self_id),
        str(session.channel.id),
        str(getattr(user, "id", "")),
        str(getattr(message, "id", "") or id(session)),
    )


class ImageInputs:
    """Keep original positions, independent permissions, and shared immutable pixels."""

    def __init__(
        self,
        *,
        attachment_root: Path | None = None,
        warn: Callable[[str], object] | None = None,
        max_bytes: int = MAX_IMAGE_INPUT_BYTES,
    ) -> None:
        self.attachment_root = attachment_root
        self.warn = warn
        self.max_bytes = min(MAX_IMAGE_INPUT_BYTES, max(0, max_bytes))
        self.persona_reference_path: str | None = None
        self.supports_image_input = False
        self._owner: tuple[str, ...] | None = None
        self._native_session: Session | None = None
        self._closed = False
        self._entries: dict[str, _Input] = {}
        self._positions: dict[int, str] = {}
        self._references: dict[tuple[tuple[str, ...], str, Hashable, int], str] = {}
        self._acquisitions: dict[Hashable, _Acquisition] = {}
        self._pixels: dict[str, _Pixels] = {}
        self._committed_input_owners: set[tuple[str, ...]] = set()
        self._admitted: dict[tuple[str, ...], tuple[object, int]] = {}
        self._steering: SteeringState | None = None
        self._input_offsets: dict[tuple[str, ...], int] = {}
        self._byte_count = 0
        self._inspections: dict[str, ImageInspection] = {}
        self._bound_source_owner: tuple[str, ...] | None = None
        self._task_image_candidates: frozenset[str] | None = None

    def _check(self, session: Session) -> tuple[str, ...]:
        if self._closed or (self._steering is not None and self._steering.closed):
            raise ImageInputError("Image inputs are no longer available for this turn")
        owner = _session_owner(session)
        if self._owner is None:
            self._owner = owner
            self._native_session = session
        if self._steering is not None:
            admitted = self._admitted.get(owner)
            if admitted is None or admitted[0] is not getattr(session, "event", None):
                raise ImageInputError("Image input was not admitted to this task")
        elif owner != self._owner:
            raise ImageInputError("Image reference belongs to another account, channel, or turn")
        return owner

    def bind_session(self, session: Session) -> None:
        self._check(session)

    @property
    def native_session(self) -> Session | None:
        return None if self._closed else self._native_session

    def admit_input(self, session: Session, *, state: SteeringState) -> None:
        """Admit only an exact real event already owned by the host's logical task."""
        if self._closed or state.closed or not state.owns(session):
            raise ImageInputError("Image input was not admitted to this task")
        root = state.inputs[0].session
        root_owner = _session_owner(root)
        owner = _session_owner(session)
        if owner[:3] != root_owner[:3] or (self._owner is not None and self._owner != root_owner):
            raise ImageInputError("Image reference belongs to another account, channel, or turn")
        if self._steering is not None and self._steering is not state:
            raise ImageInputError("Image registry belongs to another task")
        entry = next(
            (item for item in state.inputs if getattr(item.session, "event", None) is getattr(session, "event", None)),
            None,
        )
        if entry is None:
            raise ImageInputError("Image input was not admitted to this task")
        self._steering = state
        self._owner = root_owner
        self._native_session = root
        self._admitted[root_owner] = (getattr(root, "event", None), 1)
        self._admitted[owner] = (getattr(session, "event", None), entry.sequence)

    def register(
        self,
        session: Session,
        *,
        source: ImageSource,
        key: Hashable,
        load: Callable[[], Awaitable[bytes]],
        index: int = 0,
        speaker_role: ImageSpeakerRole | None = None,
        message_context: ImageMessageContext | None = None,
        resource_ref: str = "",
        no_save: bool = False,
        collection_allowed: bool | None = None,
        source_message_id: str = "",
        source_index: int = 0,
        source_cursor: str = "",
        produced: bool = False,
        source_site: str = "",
    ) -> str:
        owner = self._check(session)
        if source not in _PERMISSIONS:
            raise ImageInputError("Unsupported image source")
        identity = (owner, source, key, index)
        existing = self._references.get(identity)
        if existing is not None:
            return existing
        original_index = index
        if source in {"direct", "quoted"}:
            from .image_resources.restrictions import forbids_saving

            native = getattr(session, "quote", None) if source == "quoted" else getattr(session, "elements", "")
            no_save = no_save or forbids_saving(str(getattr(native, "message", native) or ""))
        if not source_message_id:
            if source == "direct":
                source_message_id = owner[4]
            elif source == "quoted":
                source_message_id = self._quote_id(session)
        if source_index <= 0 and source in {"direct", "quoted"}:
            source_index = sum(entry.source == source and entry.owner == owner for entry in self._entries.values()) + 1
        if source in {"direct", "quoted"} and index > 0:
            if owner != self._owner:
                offset = self._input_offsets.setdefault(owner, max(self._positions, default=0))
                index += offset
            if index in self._positions:
                raise ImageInputError("The original image position is already registered")
        acquisition = self._acquisitions.setdefault(key, _Acquisition(load))
        ref = f"image_{token_hex(16)}"
        sequence = self._admitted.get(owner, (None, 1))[1]
        self._entries[ref] = _Input(
            source,
            index,
            acquisition,
            owner=owner,
            original_index=original_index,
            steer_sequence=sequence,
            resource_ref=resource_ref,
            no_save=no_save,
            collection_allowed=(source in {"direct", "quoted", "generated"})
            if collection_allowed is None
            else collection_allowed,
            source_message_id=source_message_id,
            source_index=source_index,
            source_cursor=source_cursor,
            produced=produced or source == "generated",
            source_site=source_site,
            speaker_role=speaker_role or ("current_user" if source == "direct" else "unknown"),
            message_context=message_context
            or (
                "current_input"
                if source == "direct"
                else "reply_to"
                if source == "quoted"
                else "forward"
                if source == "forward"
                else "channel"
                if source == "channel"
                else "reference"
            ),
        )
        self._references[identity] = ref
        if source in {"direct", "quoted"} and index > 0:
            self._positions[index] = ref
        return ref

    def _retain(self, data: bytes) -> _Pixels:
        if not isinstance(data, bytes) or not data or len(data) > IMAGE_FETCH_MAX_BYTES:
            raise ImageInputError("Image bytes are unavailable or exceed the single-image limit")
        data_url = raw_to_image_data_url(data[:256])
        mime = data_url[5:].partition(";")[0].casefold() if data_url else ""
        if mime not in _ALLOWED_MIMES:
            raise ImageInputError("Image format must be PNG, JPEG, WebP, or GIF")
        digest = sha256(data).hexdigest()
        existing = self._pixels.get(digest)
        if existing is not None:
            return existing
        if self._byte_count + len(data) > self.max_bytes:
            raise ImageInputError("The original-image byte capacity for this turn is exhausted")
        pixels = _Pixels(data, mime, digest)
        self._pixels[digest] = pixels
        self._byte_count += len(data)
        return pixels

    def register_bytes(
        self,
        session: Session,
        *,
        source: ImageSource,
        key: Hashable,
        data: bytes,
        index: int = 0,
        speaker_role: ImageSpeakerRole | None = None,
        message_context: ImageMessageContext | None = None,
        resource_ref: str = "",
        no_save: bool = False,
        collection_allowed: bool | None = None,
        source_message_id: str = "",
        source_index: int = 0,
        source_cursor: str = "",
        produced: bool = False,
        source_site: str = "",
    ) -> str:
        self._check(session)

        async def supplied() -> bytes:
            return data

        ref = self.register(
            session,
            source=source,
            key=key,
            load=supplied,
            index=index,
            speaker_role=speaker_role,
            message_context=message_context,
            resource_ref=resource_ref,
            no_save=no_save,
            collection_allowed=collection_allowed,
            source_message_id=source_message_id,
            source_index=source_index,
            source_cursor=source_cursor,
            produced=produced,
            source_site=source_site,
        )
        acquisition = self._entries[ref].acquisition
        if acquisition.task is None and acquisition.pixels is None and not acquisition.error:
            try:
                acquisition.pixels = self._retain(data)
            except ImageInputError as exc:
                acquisition.error = str(exc)
                raise
            finally:
                acquisition.load = None
        return ref

    async def _acquire(self, acquisition: _Acquisition) -> _Pixels:
        try:
            if acquisition.load is None:
                raise ImageInputError("Image source is unavailable")
            data = await acquisition.load()
            if self._closed:
                raise ImageInputError("Image inputs were closed during acquisition")
            acquisition.pixels = self._retain(data)
            return acquisition.pixels
        except asyncio.CancelledError:
            acquisition.error = "Image acquisition was cancelled"
            raise
        except Exception as exc:
            acquisition.error = str(exc) if isinstance(exc, ImageInputError) else "Image acquisition failed"
            raise ImageInputError(acquisition.error) from exc
        finally:
            acquisition.load = None

    async def resolve(self, session: Session, image_ref: str, *, purpose: ImagePurpose) -> ImageSnapshot:
        owner = self._check(session)
        entry = self._entries.get(image_ref)
        if entry is None:
            raise ImageInputError("Unknown image reference for this turn")
        if owner != self._owner and entry.owner != owner:
            raise ImageInputError("Image reference belongs to another admitted input")
        if purpose not in _PERMISSIONS[entry.source]:
            raise ImageInputError("This image source is not authorized for the requested use")
        if purpose == "collect" and (entry.no_save or not entry.collection_allowed):
            raise ImageInputError("This image is restricted from meme collection")
        if purpose == "collect" and self._owner is not None and entry.owner[:4] != self._owner[:4]:
            raise ImageInputError("Another participant's image cannot enter the current user's collection")
        if entry.snapshot is not None:
            return entry.snapshot
        acquisition = entry.acquisition
        if acquisition.error:
            raise ImageInputError(acquisition.error)
        await self._validate_snapshot_source(session, entry)
        self._check(session)
        pixels = acquisition.pixels
        if pixels is None:
            if acquisition.task is None:
                acquisition.task = asyncio.create_task(self._acquire(acquisition), name="llm-chat-image-input")
                acquisition.task.add_done_callback(lambda task: _finish_acquisition(acquisition, task))
            pixels = await asyncio.shield(acquisition.task)
        self._check(session)
        if entry.snapshot is None:
            attachment = None
            try:
                if not entry.no_save and (
                    entry.source not in {"direct", "quoted"} or entry.original_index <= MAX_INPUT_ATTACHMENTS
                ):
                    attachment = MappingProxyType(
                        store_agent_attachment(
                            pixels.data,
                            kind="input" if entry.source in {"direct", "quoted", "forward"} else "reference",
                            source=entry.source,
                            index=entry.index,
                            root=self.attachment_root,
                        )
                    )
            except Exception as exc:
                if self.warn is not None:
                    self.warn(f"image snapshot audit unrecorded: {type(exc).__name__}")
            entry.snapshot = ImageSnapshot(
                pixels.data,
                pixels.mime,
                entry.source,
                image_ref,
                pixels.digest,
                attachment,
                "recorded" if attachment is not None else "unrecorded",
                entry.speaker_role,
                entry.message_context,
                entry.resource_ref,
                entry.no_save,
                entry.collection_allowed and not entry.no_save,
                entry.produced,
                entry.source_site,
            )
            await self._persist_snapshot(session, entry)
        if purpose == "collect" and (entry.snapshot.no_save or not entry.snapshot.collection_allowed):
            raise ImageInputError("This image is restricted from meme collection")
        return entry.snapshot

    async def _validate_snapshot_source(self, session: Session, entry: _Input) -> None:
        from .agent_context import current_agent_access, current_agent_access_is_live

        access = current_agent_access()
        if access is None or not current_agent_access_is_live():
            return
        from .image_resources.restrictions import forbids_saving

        entry.no_save = entry.no_save or forbids_saving(access.raw_user_text)
        if not (entry.source_message_id or entry.source_cursor):
            return

        from .image_resources.store import source_state

        state = await source_state(access.scope_id, entry.source_message_id, entry.source_cursor)
        if entry.source == "channel" and entry.source_cursor:
            if (
                state is None
                or state["deleted"]
                or not 0 < entry.source_index <= state["image_count"]
                or (state["platform"], state["account_id"], state["channel_id"]) != _session_owner(session)[:3]
            ):
                raise ImageInputError("The historical image source is no longer visible")
            entry.source_message_id = state["native_message_id"]
        if state is not None and (state["deleted"] or state["no_save"]):
            entry.no_save = True

    async def _persist_snapshot(self, session: Session, entry: _Input) -> None:
        from .image_resources.store import save_snapshot

        snapshot = entry.snapshot
        if snapshot is None:
            return
        try:
            resource_ref = await save_snapshot(
                session,
                snapshot,
                source_message_id=entry.source_message_id,
                source_index=entry.source_index,
                source_cursor=entry.source_cursor,
                no_save=entry.no_save,
            )
        except (OSError, ValueError) as exc:
            if self.warn is not None:
                self.warn(f"image work cache unavailable: {type(exc).__name__}")
            return
        if resource_ref:
            entry.resource_ref = resource_ref
            entry.snapshot = replace(snapshot, resource_ref=resource_ref)

    async def resolve_persona(self, session: Session) -> ImageSnapshot:
        self._check(session)
        path = self.persona_reference_path

        async def load() -> bytes:
            result = load_self_reference_image(path)
            if result is None:
                raise ImageInputError("The configured persona reference is unavailable")
            return result[0]

        ref = self.register(session, source="persona", key=("persona", path), load=load)
        return await self.resolve(session, ref, purpose="reference")

    def edit_request_session(self, session: Session) -> Session:
        """Locate the real admitted input whose edit still names the source."""
        steering = self._steering
        if steering is None:
            return session
        for item in reversed(steering.inputs):
            if item.collaborator or not steering.input_applied(item):
                continue
            native = item.session
            owner = self._check(native)
            has_images = self._quote_id(native) or any(
                entry.owner == owner and entry.source in {"direct", "quoted", "forward"}
                for entry in self._entries.values()
            )
            if not has_images:
                continue
            text = native.elements.extract_plain_text()
            if build_media_intent(text, has_image_inputs=True).requires_source_edit or re.fullmatch(
                r"(?:请|就)?(?:用|改用|换成)这(?:一)?张(?:图)?[吧。！!]?|这(?:一)?张(?:图)?才是", text.strip()
            ):
                return native
        return session

    @staticmethod
    def _quote_id(session: Session) -> str:
        quote = getattr(session, "quote", None)
        if quote is None:
            quote = getattr(getattr(session, "reply", None), "quote", None)
        return str(getattr(quote, "id", "") or "")

    def mark_exact_quote(self, session: Session, image_ref: str) -> None:
        """Record native identity after an authorized exact-quote history read."""
        owner = self._check(session)
        entry = self._entries[image_ref]
        if entry.owner == owner and entry.source == "channel":
            entry.source_message_id = self._quote_id(session)

    def bind_task_image_candidates(self, refs: Sequence[str]) -> None:
        """Restrict unresolved source selection to the exact restored task inputs."""
        self._task_image_candidates = frozenset(refs)

    def refresh_edit_target(self, session: Session) -> Session:
        target_session = self.edit_request_session(session)
        requirements = current_media_requirements()
        if (
            requirements is not None and self._bound_source_owner is not None
            and self._bound_source_owner != _session_owner(target_session)
        ):
            requirements.required_source = None
            requirements.receipts[:] = [receipt for receipt in requirements.receipts if receipt[0] != "image"]
            self._bound_source_owner = None
        return target_session

    async def bind_media_requirements(self, session: Session, *, edit_ref: str | None = None) -> None:
        """Resolve the actual input, never infer a replacement from a selected tool reference."""
        from .agent_context import current_agent_access
        from .image_resources.store import mark_required_resource

        requirements = current_media_requirements()
        if requirements is None:
            return
        access = current_agent_access()
        raw = " ".join(request_clauses(access.raw_user_text)) if access is not None else ""
        editing = requirements.intent.requires_source_edit
        reference_requested = (
            requirements.intent.media_requested
            and not requirements.intent.requires_web_reference
            and bool(re.search(r"参考|参照|仿照|照着|根据.{0,12}(?:图|照片)|based on|reference", raw, re.IGNORECASE))
        )
        if not editing and not reference_requested:
            return
        target_session = self.refresh_edit_target(session) if editing else session
        owner = self._check(target_session)
        if (editing and requirements.required_source is not None) or (not editing and requirements.required_references):
            exact_source = requirements.required_source
            if edit_ref is not None and exact_source is not None and edit_ref != exact_source[0]:
                raise ImageInputError("This edit must use the previously selected exact source image")
            return

        task_candidates = self._task_image_candidates if editing else None
        quote_id = self._quote_id(target_session) if editing and task_candidates is None else ""
        if task_candidates is not None:
            originals = {ref: self._entries[ref] for ref in task_candidates if ref in self._entries}
            if edit_ref is not None and edit_ref not in originals:
                raise ImageInputError("The edit requires one of the exact original task images; do not substitute a new image")
        elif quote_id:
            originals = {
                ref: entry for ref, entry in self._entries.items()
                if entry.owner == owner and entry.source in {"quoted", "channel"}
                and entry.source_message_id == quote_id
            }
        else:
            originals = {
                ref: entry for ref, entry in self._entries.items()
                if entry.owner == owner and entry.source in {"direct", "quoted"}
                and (entry.index > 0 or not entry.resource_ref)
            }
        ordinal = re.search(r"第\s*([1-9][0-9]?|[一二三四五六七八九十])\s*(?:张|幅|个)?\s*(?:图|照片)", raw)
        if ordinal and (originals or quote_id) and task_candidates is None:
            value = ordinal.group(1)
            position = int(value) if value.isdigit() else "一二三四五六七八九十".index(value) + 1
            originals = {
                ref: entry for ref, entry in originals.items()
                if (entry.source_index if quote_id else entry.original_index) == position
            }
            if not originals and edit_ref is not None:
                raise ImageInputError("The requested original image position is unavailable")
        if edit_ref is not None and (originals or quote_id) and edit_ref not in originals:
            if quote_id and not originals:
                raise ImageInputError("Read the exact quoted message with read_channel_messages(quoted=true) for its original image")
            raise ImageInputError("The selected image is not the original requested for this edit")

        selected = edit_ref if edit_ref in originals else next(iter(originals), None) if len(originals) == 1 else None
        if selected is None and edit_ref is not None:
            candidate = self._entries.get(edit_ref)
            if candidate is not None and (
                candidate.source == "channel" or not raw
                or candidate.source == "avatar" and re.search(r"头像|\bavatar\b", raw, re.IGNORECASE)
                or candidate.source in {"web", "web_page"}
                and (re.search(r"网上|网页|\b(?:web|online)\b", raw, re.IGNORECASE)
                     or access is not None and re.search(r"https?://", access.raw_user_text, re.IGNORECASE))
                or candidate.source == "forward" and re.search(r"转发|\bforward(?:ed)?\b", raw, re.IGNORECASE)
                or candidate.source == "generated" and candidate.produced
                and re.search(r"(?:刚才|刚|生成的|画的).{0,12}(?:图|照片)|\b(?:generated|created) (?:image|picture)\b", raw, re.IGNORECASE)
            ):
                selected = edit_ref
            elif candidate is not None:
                raise ImageInputError("Find the intended original through channel history before editing; never use a substitute")
        if selected is None:
            return
        role = "source" if editing else "reference"
        try:
            snapshot = await self.resolve(session, selected, purpose="edit" if editing else "reference")
        except ImageInputError as exc:
            if quote_id and self._entries[selected].source != "channel":
                raise ImageInputError("Read the exact quoted message with read_channel_messages(quoted=true) for its original image") from exc
            raise
        if editing:
            requirements.bind_source(snapshot.image_ref, snapshot.digest)
            self._bound_source_owner = owner
        else:
            requirements.bind_references(((snapshot.image_ref, snapshot.digest),))
        if snapshot.resource_ref:
            await mark_required_resource(snapshot.resource_ref, role)

    def native_image_location(self, image_ref: str) -> tuple[str, int, str, bool] | None:
        """Expose the native image position internally, never as a model capability."""
        self.view(image_ref)
        entry = self._entries[image_ref]
        if not entry.source_index or not (entry.source_message_id or entry.source_cursor):
            return None
        return entry.source_message_id, entry.source_index, entry.source_cursor, entry.no_save

    def input_ref(self, index: int) -> str:
        if self._closed or type(index) is not int or index not in self._positions:
            raise ImageInputError("Image index does not identify an original input in this turn")
        return self._positions[index]

    def input_views(self, *, session: Session | None = None) -> list[dict[str, object]]:
        owner = self._check(session) if session is not None else None
        return (
            [
                self.view(ref)
                for _, ref in sorted(self._positions.items())
                if owner is None or self._entries[ref].owner == owner
            ]
            if not self._closed
            else []
        )

    def mark_observed(self, image_ref: str, *, pixels: bool = False, description: str = "") -> None:
        """Record actual model input separately from successful byte acquisition."""
        self.view(image_ref)
        entry = self._entries[image_ref]
        if entry.snapshot is None or "inspect" not in _PERMISSIONS[entry.source]:
            raise ImageInputError("Only an inspected original snapshot can be observed")
        entry.observation = "pixels" if pixels else "description" if description else "unobserved"
        entry.description = description

    def source_count(self, source: ImageSource) -> int:
        return sum(entry.source == source for entry in self._entries.values())

    def commit_input_audit(self, *, session: Session | None = None) -> None:
        """Transfer only attachments represented by an applied user-input event."""
        if session is not None:
            self._committed_input_owners.add(self._check(session))
        else:
            self._committed_input_owners.update(entry.owner for entry in self._entries.values())
            if self._owner is not None:
                self._committed_input_owners.add(self._owner)

    def audit_view(self, image_ref: str) -> dict[str, object]:
        view = self.view(image_ref)
        view.pop("image_ref", None)
        snapshot = self._entries[image_ref].snapshot
        if snapshot is not None and snapshot.attachment is not None:
            view.update(snapshot.attachment)
            view["audit_status"] = "recorded"
        else:
            view["audit_status"] = "unrecorded"
        return view

    def input_audit_views(self, *, session: Session | None = None) -> list[dict[str, object]]:
        owner = self._check(session) if session is not None else None
        return [
            self.audit_view(ref)
            for ref, entry in self._entries.items()
            if (owner is None or entry.owner == owner)
            and (
                entry.source == "forward"
                or (entry.source in {"direct", "quoted"} and entry.original_index <= MAX_INPUT_ATTACHMENTS)
            )
        ]

    def view(self, image_ref: str) -> dict[str, object]:
        if self._closed or image_ref not in self._entries:
            raise ImageInputError("Unknown image reference for this turn")
        entry = self._entries[image_ref]
        acquisition = entry.acquisition
        status = (
            "unavailable"
            if acquisition.error
            else ("ready" if acquisition.pixels is not None else "loading" if acquisition.task else "unloaded")
        )
        view: dict[str, object] = {
            "index": entry.index,
            "image_ref": image_ref,
            "source": entry.source,
            "status": status,
            "speaker_role": entry.speaker_role,
            "message_context": entry.message_context,
            "observation": entry.observation,
        }
        if entry.resource_ref:
            view["resource_ref"] = entry.resource_ref
        if entry.source in {"channel", "generated"} or entry.no_save:
            view["collection_allowed"] = entry.collection_allowed and not entry.no_save
        if entry.description:
            view["description"] = entry.description
        if entry.steer_sequence > 1:
            view.update(steer_sequence=entry.steer_sequence, original_index=entry.original_index)
        return view

    def queue_inspection(self, snapshot: ImageSnapshot, *, projected: bytes | None = None) -> None:
        entry = self._entries.get(snapshot.image_ref)
        if self._closed or entry is None or entry.snapshot is not snapshot:
            raise ImageInputError("Inspection image does not belong to this turn")
        if "inspect" not in _PERMISSIONS[entry.source]:
            raise ImageInputError("This image is not authorized for inspection")
        self._inspections[snapshot.image_ref] = ImageInspection(
            snapshot.image_ref,
            snapshot.data if projected is None else projected,
            snapshot.mime if projected is None or projected is snapshot.data else "image/png",
        )

    def drain_inspections(self) -> tuple[ImageInspection, ...]:
        snapshots = tuple(self._inspections.values())
        self._inspections.clear()
        return snapshots

    async def aclose(self) -> None:
        self._closed = True
        tasks = [item.task for item in self._acquisitions.values() if item.task is not None]
        for task in tasks:
            if not task.done():
                task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        remove_agent_attachments(
            [
                dict(entry.snapshot.attachment)
                for entry in self._entries.values()
                if entry.snapshot is not None
                and entry.snapshot.attachment is not None
                and entry.owner not in self._committed_input_owners
            ],
            root=self.attachment_root,
        )
        self._entries.clear()
        self._positions.clear()
        self._references.clear()
        self._acquisitions.clear()
        self._pixels.clear()
        self._inspections.clear()
        self._admitted.clear()
        self._committed_input_owners.clear()
        self._input_offsets.clear()
        self._steering = None
        self._native_session = None
        self._byte_count = 0


def _finish_acquisition(acquisition: _Acquisition, task: asyncio.Task[_Pixels]) -> None:
    if not task.cancelled():
        task.exception()
    acquisition.task = None


_ACTIVE_IMAGE_INPUTS: ContextVar[ImageInputs | None] = ContextVar("llm_chat_image_inputs", default=None)


@contextmanager
def image_inputs_scope(inputs: ImageInputs) -> Iterator[None]:
    token = _ACTIVE_IMAGE_INPUTS.set(inputs)
    try:
        yield
    finally:
        _ACTIVE_IMAGE_INPUTS.reset(token)


def current_image_inputs() -> ImageInputs | None:
    return _ACTIVE_IMAGE_INPUTS.get()


async def image_reference_identity(session: Session, image_ref: str, *, purpose: ImagePurpose = "reference") -> str:
    """Hash actual authorized pixels for effect deduplication, never as an access grant."""
    inputs = current_image_inputs()
    if inputs is None:
        raise ImageInputError("Image replay identity requires the current generation")
    snapshot = await inputs.resolve(session, image_ref, purpose=purpose)
    return "sha256:" + snapshot.digest
