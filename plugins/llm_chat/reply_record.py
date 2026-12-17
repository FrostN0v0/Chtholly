"""Readable quote context and turn-local outbound reply targets."""

from __future__ import annotations

import asyncio
from secrets import token_hex
from contextlib import ExitStack, contextmanager
from contextvars import ContextVar
from dataclasses import field, dataclass
from collections.abc import Callable, Iterator, Sequence

from arclet.entari import Session, ChannelType, MessageChain, MessageCreatedEvent
from satori.element import Element

from utils.message_images import message_image_source

from .db import session as database_session
from .core.delivery import DeliveryRejected
from .channel_turns import watch_source_message
from .perception import PerceptionProvider, get_channel_perception
from .reply_context import ReplyContext
from .content.native import live_message
from .session_manager import native_input_current, readable_quoted_version
from .conversation_journal.store import journal_ready
from .conversation_journal.projection import safe_text
from .image_resources.restrictions import forbids_saving


async def bind_reply_record(
    session: Session,
    reply: ReplyContext | None,
    *,
    warn: Callable[[str], None],
    get_perception: PerceptionProvider = get_channel_perception,
) -> ReplyContext | None:
    """Preserve native content; recover missing text only from the exact readable record."""
    if reply is None:
        return None
    bound = reply.copy()
    bound["record_status"] = "unavailable"
    if session.channel.type == ChannelType.DIRECT:
        return bound
    try:
        record = await get_perception().replied_message(session)
    except Exception as exc:
        warn(f"reply record unavailable: {type(exc).__name__}")
        return bound
    if record is None or not isinstance(record.get("is_bot"), bool):
        return bound
    bound["record_status"] = "matched"
    bound["speaker_role"] = "assistant" if record["is_bot"] else "participant"
    speaker = record.get("display_name")
    bound["speaker"] = (
        "bot" if record["is_bot"] else speaker if isinstance(speaker, str) and speaker else "Unknown sender"
    )
    content = record.get("content")
    if bound["content_status"] == "unavailable" and isinstance(content, str) and content.strip():
        bound["content"] = content
        bound["content_status"] = "recorded"
    return bound


async def bind_bot_reply(
    session: Session, scope_id: int, native_id: str, *, persona_hash: str, warn: Callable[[str], None],
) -> tuple[ReplyContext, Sequence[Element]]:
    """Resolve the readable receipt's live message without accepting embedded quote content."""
    reply: ReplyContext = {"speaker": "bot", "speaker_role": "assistant", "content": "", "content_status": "unavailable"}
    version = await readable_quoted_version(session, scope_id, native_id, persona_hash=persona_hash)
    if version is None:
        return reply, ()
    try:
        # OneBot can confirm delivery with a message ID alone.
        async with asyncio.timeout(4.0):
            native = await live_message(session, native_id)
        elements = MessageChain(native.message)
    except Exception as exc:
        warn(f"quoted bot reply unavailable: {type(exc).__name__}")
        return reply, ()
    senders = (native.user, native.member.user if native.member is not None else None)
    if any(sender is not None and sender.id != session.account.self_id for sender in senders):
        return reply, ()
    text = elements.extract_plain_text().strip()
    if forbids_saving(text) or await readable_quoted_version(
        session, scope_id, native_id, persona_hash=persona_hash,
    ) != version:
        return reply, ()
    if text or any(message_image_source(element) is not None for element in elements):
        reply.update(content=safe_text(text), content_status="available", record_status="matched")
    return reply, elements


_ChannelKey = tuple[str, str, str]


def _group_key(session: Session) -> _ChannelKey | None:
    channel = getattr(session.event, "channel", None)
    if channel is None or channel.type != ChannelType.TEXT:
        return None
    return str(session.account.platform), str(session.account.self_id), str(channel.id)


@dataclass(frozen=True, slots=True)
class GroupReplyTarget:
    native_id: str
    scope_id: int
    _available: Callable[[], bool]

    def check_live(self) -> None:
        if not self._available():
            raise DeliveryRejected("Reply target is no longer available")

    async def verify_current(self) -> None:
        self.check_live()
        if journal_ready():
            async with database_session() as db:
                current = await native_input_current(db, self.scope_id, self.native_id)
            if not current:
                raise DeliveryRejected("Reply target is no longer available")
            self.check_live()  # A native recall can arrive while the journal read is in flight.


@dataclass(slots=True)
class _GroupReplyTargets:
    root: object
    key: _ChannelKey
    scope_id: int
    watches: ExitStack
    by_ref: dict[str, GroupReplyTarget] = field(default_factory=dict)
    by_id: dict[str, tuple[MessageCreatedEvent, str]] = field(default_factory=dict)
    speakers: set[str] = field(default_factory=set)
    closed: bool = False


_GROUP_REPLY_TARGETS: ContextVar[_GroupReplyTargets | None] = ContextVar("llm_chat_group_reply_targets", default=None)


@contextmanager
def group_reply_targets_scope(root_session: Session, scope_id: int) -> Iterator[None]:
    """Open a private registry for one owned group turn, shared by its tool tasks."""
    key = _group_key(root_session)
    with ExitStack() as watches:
        registry = (
            _GroupReplyTargets(root_session.event, key, scope_id, watches)
            if key is not None and isinstance(root_session.event, MessageCreatedEvent)
            else None
        )
        token = _GROUP_REPLY_TARGETS.set(registry)
        try:
            yield
        finally:
            if registry is not None:
                registry.closed = True
            _GROUP_REPLY_TARGETS.reset(token)


def register_reply_input(session: Session) -> str | None:
    """Bind an admitted model-visible input, never its embedded quote or a history row."""
    registry = _GROUP_REPLY_TARGETS.get()
    event = session.event
    if registry is None or registry.closed or not isinstance(event, MessageCreatedEvent):
        return None
    if _group_key(session) != registry.key or event.message is None or event.user is None:
        return None
    native_id, speaker = str(event.message.id or ""), str(event.user.id or "")
    if not speaker or speaker == registry.key[1]:
        return None
    registry.speakers.add(speaker)
    if not native_id:
        return None
    existing = registry.by_id.get(native_id)
    if existing is not None:
        source, reference = existing
        return reference if source is event and registry.by_ref[reference]._available() else None

    watch = registry.watches.enter_context(watch_source_message(session))
    if watch.revoked:
        return None
    reference = f"reply_{token_hex(16)}"
    registry.by_ref[reference] = GroupReplyTarget(
        native_id, registry.scope_id, lambda: not registry.closed and not watch.revoked,
    )
    registry.by_id[native_id] = (event, reference)
    return reference


def _owned_group_targets(session: Session) -> _GroupReplyTargets | None:
    registry = _GROUP_REPLY_TARGETS.get()
    if registry is None or registry.closed or registry.root is not session.event or _group_key(session) != registry.key:
        return None
    return registry


def group_reply_is_shared(session: Session) -> bool:
    registry = _owned_group_targets(session)
    return registry is not None and len(registry.speakers) > 1


def resolve_group_reply(session: Session, reference: str) -> GroupReplyTarget:
    """Accept only opaque references issued to inputs of this exact live turn."""
    registry = _owned_group_targets(session)
    target = registry.by_ref.get(reference) if registry is not None and isinstance(reference, str) else None
    if target is None:
        raise DeliveryRejected("Choose a reply_to_ref from the current group inputs")
    target.check_live()
    return target
