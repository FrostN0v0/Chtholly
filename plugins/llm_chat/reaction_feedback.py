"""Best-effort message reaction feedback for one llm_chat turn."""

from __future__ import annotations

from typing import Literal, Protocol
import asyncio
from weakref import WeakValueDictionary
from contextlib import suppress
from dataclasses import field, dataclass
from collections.abc import Mapping, Callable, Awaitable

from arclet.entari import Session

from utils.satori_accounts import is_onebot

TerminalReactionStage = Literal["success", "partial", "failed", "declined"]
_ReactionStage = Literal["processing"] | TerminalReactionStage
WarningSink = Callable[[str], object]


class ReactionFeedback(Protocol):
    """Native feedback for the member's current message."""

    @property
    def terminal(self) -> bool: ...

    async def start(self) -> None: ...

    async def finish(self, stage: TerminalReactionStage) -> None: ...

    async def finish_silent(self) -> None: ...

    async def clear_transient(self) -> None: ...

    async def aclose(self) -> None: ...


_REACTION_TIMEOUT_SECONDS = 2.0
_REACTION_EMOJIS: dict[_ReactionStage, str] = {
    "processing": "125",
    "success": "124",
    "partial": "27",
    "failed": "123",
    "declined": "284",
}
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


@dataclass(slots=True)
class MessageReactionFeedback:
    """Keep one processing reaction until the turn reaches its outcome."""

    session: Session
    warn: WarningSink
    timeout_seconds: float = _REACTION_TIMEOUT_SECONDS
    _owner: object = field(default_factory=object, init=False)
    _ownership: _ReactionOwnership | None = field(default=None, init=False)
    _disabled: bool = field(default=False, init=False)
    _terminal: bool = field(default=False, init=False)
    _terminal_applied: bool = field(default=False, init=False)
    _closed: bool = field(default=False, init=False)
    _processing_task: asyncio.Task[None] | None = field(default=None, init=False)
    _lock: asyncio.Lock = field(default_factory=asyncio.Lock, init=False)

    async def start(self) -> None:
        async with self._lock:
            if self._processing_task is not None or self._terminal or self._closed:
                return
            self._claim_target_locked()
            self._processing_task = asyncio.create_task(self._apply_stage("processing", terminal=False))
        # Start the reaction without waiting for the platform.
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

    async def finish(self, stage: TerminalReactionStage) -> None:
        async with self._lock:
            if self._terminal or self._closed:
                return
            self._claim_target_locked()
            self._terminal = True
            task = self._processing_task
        await self._wait_for_worker(task)
        await self._apply_stage(stage, terminal=True)
        self._terminal_applied = True

    async def finish_silent(self) -> None:
        """End successfully without replacing transient feedback with another reaction."""
        async with self._lock:
            if self._terminal or self._closed:
                return
            self._terminal = True
            task = self._processing_task
        await self._wait_for_worker(task)
        await self._clear_current(stage="silent")
        self._terminal_applied = True

    async def clear_transient(self) -> None:
        async with self._lock:
            if self._terminal_applied:
                return
            self._closed = True
            task = self._processing_task
        await self._cancel_worker(task)
        await self._clear_current(stage="cancelled")

    async def aclose(self) -> None:
        """Cancel in-flight processing feedback and clear an unfinished reaction."""
        await self.clear_transient()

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

    async def _apply_stage(self, stage: _ReactionStage, *, terminal: bool) -> None:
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
        if not is_onebot(self.session.account):
            return False
        key = (self.session.account.platform, str(self.session.account.self_id))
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


async def settle_reaction_update(operation: Awaitable[None]) -> None:
    """Finish one bounded reaction update despite caller cancellation."""

    task = asyncio.ensure_future(operation)
    try:
        await asyncio.shield(task)
    except asyncio.CancelledError:
        with suppress(asyncio.CancelledError):
            await task
