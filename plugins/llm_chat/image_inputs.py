"""Bounded, generation-local authoritative image acquisition and authorization."""

from __future__ import annotations

from types import MappingProxyType
from typing import TYPE_CHECKING, Literal
import asyncio
from hashlib import sha256
from pathlib import Path
from secrets import token_hex
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import replace, dataclass
from collections.abc import Mapping, Callable, Hashable, Iterator, Awaitable

from arclet.entari import Session

from .agent_attachments import (
    MAX_INPUT_ATTACHMENTS,
    store_agent_attachment,
    remove_agent_attachments,
)
from .core.image_source import IMAGE_FETCH_MAX_BYTES, raw_to_image_data_url
from .core.self_reference import load_self_reference_image

if TYPE_CHECKING:
    from .steering import SteeringState

ImageSource = Literal["direct", "quoted", "forward", "channel", "avatar", "web", "persona", "generated"]
ImagePurpose = Literal["inspect", "send", "edit", "reference", "collect"]
ImageSpeakerRole = Literal["current_user", "assistant", "participant", "unknown"]
ImageMessageContext = Literal["current_input", "reply_to", "forward", "channel", "reference"]
MAX_IMAGE_INPUT_BYTES = 60 * 1024 * 1024
MAX_IMAGE_INPUT_REFERENCES = 256
_ALLOWED_MIMES = frozenset({"image/png", "image/jpeg", "image/webp", "image/gif"})
_PERMISSIONS: dict[str, frozenset[str]] = {
    "direct": frozenset({"inspect", "send", "edit", "reference", "collect"}),
    "quoted": frozenset({"inspect", "send", "edit", "reference", "collect"}),
    "forward": frozenset({"inspect", "send", "edit", "reference"}),
    "channel": frozenset({"inspect", "send", "edit", "reference", "collect"}),
    "avatar": frozenset({"inspect", "send", "edit", "reference"}),
    "web": frozenset({"inspect", "reference"}),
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
        self._inspections: dict[str, ImageSnapshot] = {}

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

    def discard_unapplied_input(self, session: Session) -> None:
        """Revoke normalized images when their real input returns to a later owner."""
        owner = _session_owner(session)
        admitted = self._admitted.get(owner)
        if admitted is None:
            return
        if (
            admitted[0] is not getattr(session, "event", None)
            or owner == self._owner
            or owner in self._committed_input_owners
        ):
            raise ImageInputError("Only an unapplied supplement can lose its image capability")
        discarded = {ref for ref, entry in self._entries.items() if entry.owner == owner}
        remove_agent_attachments(
            [
                dict(self._entries[ref].snapshot.attachment)
                for ref in discarded
                if self._entries[ref].snapshot is not None and self._entries[ref].snapshot.attachment is not None
            ],
            root=self.attachment_root,
        )
        for ref in discarded:
            self._entries.pop(ref)
            self._inspections.pop(ref, None)
        self._positions = {index: ref for index, ref in self._positions.items() if ref not in discarded}
        self._references = {key: ref for key, ref in self._references.items() if ref not in discarded}
        self._admitted.pop(owner)
        self._input_offsets.pop(owner, None)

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
    ) -> str:
        owner = self._check(session)
        if source not in _PERMISSIONS:
            raise ImageInputError("Unsupported image source")
        identity = (owner, source, key, index)
        existing = self._references.get(identity)
        if existing is not None:
            return existing
        if source in {"channel", "avatar"} and self.source_count("channel") + self.source_count("avatar") >= 32:
            raise ImageInputError("The channel image reference capacity for this turn is exhausted")
        if len(self._entries) >= MAX_IMAGE_INPUT_REFERENCES:
            raise ImageInputError("The image reference capacity for this turn is exhausted")
        original_index = index
        if source in {"direct", "quoted"}:
            from .image_resources.restrictions import forbids_saving

            native = getattr(session, "quote", None) if source == "quoted" else getattr(session, "elements", "")
            no_save = no_save or forbids_saving(str(getattr(native, "message", native) or ""))
        if not source_message_id:
            if source == "direct":
                source_message_id = owner[4]
            elif source == "quoted":
                source_message_id = str(getattr(getattr(session, "quote", None), "id", "") or "")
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
        if purpose not in _PERMISSIONS[entry.source] and not (
            purpose == "send" and entry.source == "web" and entry.produced
        ):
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
                if entry.source not in {"direct", "quoted"} or entry.original_index <= MAX_INPUT_ATTACHMENTS:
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
                entry.collection_allowed,
                entry.produced,
            )
            await self._persist_snapshot(session, entry)
        if purpose == "collect" and (entry.snapshot.no_save or not entry.snapshot.collection_allowed):
            raise ImageInputError("This image is restricted from meme collection")
        return entry.snapshot

    async def _persist_snapshot(self, session: Session, entry: _Input) -> None:
        from .agent_context import current_agent_access, current_agent_access_is_live
        from .image_resources.store import save_snapshot

        access = current_agent_access()
        if access is None or not current_agent_access_is_live() or entry.snapshot is None:
            return
        from .image_resources.restrictions import forbids_saving

        if forbids_saving(access.raw_user_text):
            entry.no_save = True
        if entry.source == "channel" and entry.source_cursor and not entry.source_message_id:
            from plugins.channel_perception.queries import get_message_image_target
            from plugins.channel_perception.schemas import PerceptionScope

            from .image_resources.store import history_visibility_config

            config = history_visibility_config()
            if config is None:
                raise ImageInputError("Historical image source visibility cannot be revalidated")
            scope = PerceptionScope(
                str(session.account.platform), str(session.account.self_id), "", str(session.channel.id)
            )
            target = await get_message_image_target(scope, entry.source_cursor, config=config)
            if target is None or entry.source_index > target[1]:
                raise ImageInputError("The historical image source is no longer visible")
            entry.source_message_id = target[0]
        if entry.source_message_id:
            from .image_resources.store import source_state

            state = await source_state(access.scope_id, entry.source_message_id, entry.source_cursor)
            if state is not None and (state.get("deleted") or state.get("no_save")):
                entry.no_save = True
        entry.snapshot = replace(
            entry.snapshot, no_save=entry.no_save, collection_allowed=entry.collection_allowed and not entry.no_save
        )
        try:
            resource_ref = await save_snapshot(
                session,
                entry.snapshot,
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
            entry.snapshot = replace(entry.snapshot, resource_ref=resource_ref)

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

    async def bind_media_requirements(self, session: Session) -> None:
        """Bind unambiguous ORIGINAL inputs before inspecting any tool-selected ref."""
        import re

        from .agent_context import current_agent_access
        from .core.media_delivery import current_media_requirements
        from .image_resources.store import mark_required_resource

        requirements = current_media_requirements()
        if requirements is None:
            return
        access = current_agent_access()
        raw = access.raw_user_text if access is not None else ""
        reference_requested = (
            requirements.intent.media_requested
            and not requirements.intent.requires_web_reference
            and bool(re.search(r"参考|参照|仿照|照着|根据.{0,12}(?:图|照片)|based on|reference", raw, re.IGNORECASE))
        )
        if not requirements.intent.requires_source_edit and not reference_requested:
            return
        owner = self._check(session)
        # Cached current inputs still carry resource_ref; only distinguish native input
        # positions from acquired cross-turn snapshots, never choose an arbitrary tool ref.
        originals = [
            (ref, entry)
            for ref, entry in self._entries.items()
            if entry.owner == owner
            and entry.source in {"direct", "quoted"}
            and (entry.index > 0 or not entry.resource_ref)
        ]
        selected = originals[0][0] if len(originals) == 1 else ""
        ordinal = re.search(r"第\s*([1-9][0-9]?|[一二三四五六七八九十])\s*(?:张|幅|个)?\s*(?:图|照片)", raw)
        if ordinal:
            value = ordinal.group(1)
            position = int(value) if value.isdigit() else "一二三四五六七八九十".index(value) + 1
            selected = next((ref for ref, entry in originals if entry.index == position), "")
            if not selected:
                raise ImageInputError("The requested original image position is unavailable")
        if not selected:
            return
        purpose = "edit" if requirements.intent.requires_source_edit else "reference"
        snapshot = await self.resolve(session, selected, purpose=purpose)
        role = "source" if requirements.intent.requires_source_edit else "reference"
        if role == "source":
            requirements.bind_source(snapshot.image_ref, snapshot.digest)
        else:
            requirements.bind_references(((snapshot.image_ref, snapshot.digest),))
        if snapshot.resource_ref:
            await mark_required_resource(snapshot.resource_ref, role)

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

    def queue_inspection(self, snapshot: ImageSnapshot) -> None:
        entry = self._entries.get(snapshot.image_ref)
        if self._closed or entry is None or entry.snapshot is not snapshot:
            raise ImageInputError("Inspection image does not belong to this turn")
        if "inspect" not in _PERMISSIONS[entry.source]:
            raise ImageInputError("This image is not authorized for inspection")
        if len(self._inspections) >= 6 and snapshot.image_ref not in self._inspections:
            raise ImageInputError("The pending inspection image limit is exhausted")
        self._inspections[snapshot.image_ref] = snapshot

    def drain_inspections(self) -> tuple[ImageSnapshot, ...]:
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
