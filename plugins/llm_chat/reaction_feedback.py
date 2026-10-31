"""Best-effort message reaction feedback for one llm_chat turn."""

from __future__ import annotations

from typing import Literal, Protocol
import asyncio
from weakref import WeakValueDictionary
from contextlib import suppress, contextmanager
from contextvars import ContextVar
from dataclasses import field, dataclass
from collections.abc import Mapping, Callable, Iterator, Awaitable

from arclet.entari import Session

ReactionStage = Literal[
    "processing",
    "thinking",
    "researching",
    "creating_media",
    "recoverable_error",
    "success",
    "partial",
    "failed",
    "declined",
]
TerminalReactionStage = Literal["success", "partial", "failed", "declined"]
WarningSink = Callable[[str], object]


class ReactionFeedback(Protocol):
    """Native turn feedback, including an applied-input fan-out."""

    @property
    def terminal(self) -> bool: ...

    async def set_stage(self, stage: ReactionStage) -> None: ...

    async def tool_started(self, tool_name: str) -> None: ...

    async def tool_failed(self) -> None: ...

    async def finish(self, stage: TerminalReactionStage) -> None: ...

    async def finish_silent(self) -> None: ...

    async def clear_transient(self) -> None: ...

    async def aclose(self) -> None: ...


_REACTION_TIMEOUT_SECONDS = 2.0
_REACTION_EMOJIS: dict[ReactionStage, str] = {
    "processing": "125",
    "thinking": "314",
    "researching": "269",
    "creating_media": "294",
    "recoverable_error": "174",
    "success": "124",
    "partial": "27",
    "failed": "123",
    "declined": "284",
}
_RESEARCH_TOOLS = frozenset(
    {
        "capture_web_reference",
        "inspect_image",
        "get_channel_avatar",
        "find_channel_participants",
        "list_sessions",
        "list_tool_executions",
        "list_web_artifacts",
        "list_workshop_plugins",
        "read_workshop_plugin",
        "read_agent_event",
        "read_channel_messages",
        "read_session_handoff",
        "read_tool_execution",
        "read_web_page",
        "read_web_artifact",
        "screenshot_web_page",
        "web_search",
    }
)
_MEDIA_TOOLS = frozenset(
    {
        "edit_image",
        "generate_image",
        "html2pic",
        "jinja2pic",
        "list_image_resources",
        "list_tts_voices",
        "markdown2pic",
        "publish_web_preview",
        "prepare_artifact",
        "prepare_audio",
        "prepare_image_ref",
        "prepare_external_media",
        "prepare_image",
        "synthesize_speech",
        "tag_image",
    }
)
_LLONEBOT_REACTION_BACKENDS: dict[tuple[str, str], bool] = {}


ReactionTarget = tuple[str, str, str, str]


def reaction_target(session: Session) -> ReactionTarget | None:
    """Return the real protocol message target, never a user/channel surrogate."""
    message = getattr(getattr(session, "event", None), "message", None)
    message_id = getattr(message, "id", None)
    if message_id is None or not str(message_id):
        return None
    return (
        str(session.account.platform),
        str(session.account.self_id),
        str(session.channel.id),
        str(message_id),
    )


@dataclass(slots=True, weakref_slot=True)
class _ReactionOwnership:
    owner: object
    emoji: str | None = None
    api_lock: asyncio.Lock = field(default_factory=asyncio.Lock)


# Weak slots avoid retaining completed turns or framework Sessions. Overlapping
# owners share the protocol lock and the actual last applied emoji, so an old
# in-flight create can settle before its replacement updates that same message.
_REACTION_OWNERS: WeakValueDictionary[ReactionTarget, _ReactionOwnership] = WeakValueDictionary()


def _tool_stage(tool_name: str) -> ReactionStage:
    if tool_name in _RESEARCH_TOOLS:
        return "researching"
    if tool_name in _MEDIA_TOOLS:
        return "creating_media"
    return "thinking"


@dataclass(slots=True)
class MessageReactionFeedback:
    """Coalesce transient reactions and apply terminal state synchronously."""

    session: Session
    warn: WarningSink
    timeout_seconds: float = _REACTION_TIMEOUT_SECONDS
    _owner: object = field(default_factory=object, init=False)
    _ownership: _ReactionOwnership | None = field(default=None, init=False)
    _disabled: bool = field(default=False, init=False)
    _terminal: bool = field(default=False, init=False)
    _terminal_applied: bool = field(default=False, init=False)
    _closed: bool = field(default=False, init=False)
    _pending_stage: ReactionStage | None = field(default=None, init=False)
    _worker: asyncio.Task[None] | None = field(default=None, init=False)
    _lock: asyncio.Lock = field(default_factory=asyncio.Lock, init=False)

    async def set_stage(self, stage: ReactionStage) -> None:
        async with self._lock:
            if self._terminal or self._closed or self._disabled:
                return
            self._claim_target_locked()
            if not self._owns_target():
                return
            self._pending_stage = stage
            self._ensure_worker_locked()
        # Let the worker start, but never wait for its network/protocol call.
        await asyncio.sleep(0)

    @property
    def terminal(self) -> bool:
        return self._terminal

    def _claim_target_locked(self) -> None:
        if self._ownership is not None:
            return
        target = reaction_target(self.session)
        ownership = _REACTION_OWNERS.get(target) if target is not None else None
        if ownership is None:
            ownership = _ReactionOwnership(self._owner)
            if target is not None:
                _REACTION_OWNERS[target] = ownership
        else:
            ownership.owner = self._owner
        self._ownership = ownership

    def _owns_target(self) -> bool:
        return self._ownership is not None and self._ownership.owner is self._owner

    async def tool_started(self, tool_name: str) -> None:
        await self.set_stage(_tool_stage(tool_name))

    async def tool_failed(self) -> None:
        await self.set_stage("recoverable_error")

    async def finish(self, stage: TerminalReactionStage) -> None:
        async with self._lock:
            if self._terminal or self._closed:
                return
            self._claim_target_locked()
            self._terminal = True
            self._pending_stage = None
            worker = self._worker
        await self._wait_for_worker(worker)
        await self._apply_stage(stage, terminal=True)
        self._terminal_applied = True

    async def finish_silent(self) -> None:
        """End successfully without replacing transient feedback with another reaction."""
        async with self._lock:
            if self._terminal or self._closed:
                return
            self._terminal = True
            self._pending_stage = None
            worker = self._worker
        await self._wait_for_worker(worker)
        await self._clear_current(stage="silent")
        self._terminal_applied = True

    async def clear_transient(self) -> None:
        async with self._lock:
            if self._terminal_applied:
                return
            self._closed = True
            self._pending_stage = None
            worker = self._worker
        await self._cancel_worker(worker)
        await self._clear_current(stage="cancelled")

    async def aclose(self) -> None:
        """Cancel the feedback worker and clear an unfinished transient reaction."""
        await self.clear_transient()

    def _ensure_worker_locked(self) -> None:
        if self._worker is None:
            self._worker = asyncio.create_task(self._run_worker())

    async def _run_worker(self) -> None:
        current = asyncio.current_task()
        try:
            while True:
                async with self._lock:
                    if self._terminal or self._closed or self._pending_stage is None:
                        return
                    stage = self._pending_stage
                    self._pending_stage = None
                await self._apply_stage(stage, terminal=False)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            async with self._lock:
                self._disabled = True
                self._pending_stage = None
            self.warn(f"message reaction worker failed: {type(exc).__name__}")
        finally:
            async with self._lock:
                if self._worker is current:
                    self._worker = None
                    if (
                        not self._terminal
                        and not self._closed
                        and not self._disabled
                        and self._pending_stage is not None
                    ):
                        self._ensure_worker_locked()

    async def _wait_for_worker(self, worker: asyncio.Task[None] | None) -> None:
        if worker is None or worker is asyncio.current_task():
            return
        timeout = max(0.1, float(self.timeout_seconds))
        try:
            await asyncio.wait_for(asyncio.shield(worker), timeout=timeout)
        except TimeoutError:
            worker.cancel()
            await asyncio.gather(worker, return_exceptions=True)
        except asyncio.CancelledError:
            worker.cancel()
            await asyncio.gather(worker, return_exceptions=True)
            raise

    async def _cancel_worker(self, worker: asyncio.Task[None] | None) -> None:
        if worker is None or worker is asyncio.current_task():
            return
        if not worker.done():
            worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)

    async def _apply_stage(self, stage: ReactionStage, *, terminal: bool) -> None:
        ownership = self._ownership
        if ownership is None:
            return
        emoji_id = _REACTION_EMOJIS[stage]
        async with ownership.api_lock:
            async with self._lock:
                if not self._owns_target() or self._disabled or self._closed or (not terminal and self._terminal):
                    return
                current_emoji = ownership.emoji
                if current_emoji == emoji_id:
                    return

            if current_emoji is not None:
                if not await self._call(
                    self._delete_reaction(current_emoji),
                    action="delete",
                    stage=stage,
                ):
                    return
                async with self._lock:
                    ownership.emoji = None
                    if not self._owns_target() or self._disabled or self._closed or (not terminal and self._terminal):
                        return
                    if not terminal and self._pending_stage is not None:
                        stage = self._pending_stage
                        self._pending_stage = None
                        emoji_id = _REACTION_EMOJIS[stage]

            if not await self._call(
                self._create_reaction(emoji_id),
                action="create",
                stage=stage,
            ):
                return
            # Even if replaced during IO, record the true protocol state before
            # the replacement obtains this slot's shared API lock.
            ownership.emoji = emoji_id

    async def _clear_current(self, *, stage: str) -> None:
        ownership = self._ownership
        if ownership is None:
            return
        async with ownership.api_lock:
            async with self._lock:
                if not self._owns_target() or self._disabled or ownership.emoji is None:
                    return
                current_emoji = ownership.emoji
            if await self._call(
                self._delete_reaction(current_emoji),
                action="delete",
                stage=stage,
            ):
                ownership.emoji = None

    async def _create_reaction(self, emoji_id: str) -> None:
        if await self._uses_llonebot_reactions():
            await self.session.internal(
                "set_msg_emoji_like",
                message_id=self._event_message_id(),
                emoji_id=int(emoji_id),
                set=True,
            )
            return
        await self.session.reaction_create(emoji_id)

    async def _delete_reaction(self, emoji_id: str) -> None:
        if await self._uses_llonebot_reactions():
            await self.session.internal(
                "set_msg_emoji_like",
                message_id=self._event_message_id(),
                emoji_id=int(emoji_id),
                set=False,
            )
            return
        await self.session.reaction_delete(emoji_id)

    async def _uses_llonebot_reactions(self) -> bool:
        platform = str(self.session.account.platform)
        if platform.casefold() not in {"onebot", "onebot11"}:
            return False
        key = (platform, str(self.session.account.self_id))
        cached = _LLONEBOT_REACTION_BACKENDS.get(key)
        if cached is not None:
            return cached
        try:
            info = await self.session.internal("get_version_info")
        except asyncio.CancelledError:
            raise
        except Exception:
            return False
        direct = isinstance(info, Mapping) and info.get("app_name") == "LLOneBot"
        _LLONEBOT_REACTION_BACKENDS[key] = direct
        return direct

    def _event_message_id(self) -> int:
        event = getattr(self.session, "event", None)
        message = getattr(event, "message", None)
        message_id = getattr(message, "id", None)
        if isinstance(message_id, bool) or not isinstance(message_id, (str, int)):
            raise RuntimeError("message reaction requires a numeric message ID")
        try:
            return int(message_id)
        except ValueError:
            raise RuntimeError("message reaction requires a numeric message ID") from None

    async def _call(
        self,
        operation: Awaitable[None],
        *,
        action: str,
        stage: str,
    ) -> bool:
        try:
            await asyncio.wait_for(operation, timeout=max(0.1, float(self.timeout_seconds)))
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            async with self._lock:
                self._disabled = True
            self.warn(f"message reaction {action} failed at {stage}: {type(exc).__name__}")
            return False
        return True


_ACTIVE_REACTION_FEEDBACK: ContextVar[ReactionFeedback | None] = ContextVar(
    "llm_chat_reaction_feedback",
    default=None,
)


@contextmanager
def llm_chat_reaction_scope(feedback: ReactionFeedback) -> Iterator[None]:
    token = _ACTIVE_REACTION_FEEDBACK.set(feedback)
    try:
        yield
    finally:
        _ACTIVE_REACTION_FEEDBACK.reset(token)


def current_reaction_feedback() -> ReactionFeedback | None:
    return _ACTIVE_REACTION_FEEDBACK.get()


async def settle_reaction_update(operation: Awaitable[None]) -> None:
    """Finish one bounded reaction update despite caller cancellation."""

    task = asyncio.ensure_future(operation)
    try:
        await asyncio.shield(task)
    except asyncio.CancelledError:
        with suppress(asyncio.CancelledError):
            await task
