"""Group admission, provider usage and outbound guardrails for llm_chat."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, TypeVar
from contextlib import asynccontextmanager
from contextvars import ContextVar
from datetime import UTC, date, datetime
from secrets import token_hex
from dataclasses import dataclass
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence

from satori import ChannelType
from arclet.entari import Session, MessageChain
from arclet.entari.plugin.model import Plugin

from ._settle import settle
from .admission import TurnQueue
from .review import ReviewedMessage, Reviews
from .settings import GroupGuardrailSettings, GuardrailSettings
from .store import GroupKey, GuardrailStore, SessionFactory
from ..core.delivery import DeliveryState
from ..core.model_audit import normalize_usage

if TYPE_CHECKING:
    from ..config import LLMChatConfig

__all__ = [
    "GroupBudgetExceeded", "GuardrailSettings", "daily_group_usage", "guarded_model_call",
    "guardrail_turn", "install_guardrails", "review_group_delivery",
]

_T = TypeVar("_T")


class GroupBudgetExceeded(RuntimeError):
    """This group has reached its configured UTC-day token budget."""


class _Runtime:
    def __init__(
        self, settings: GuardrailSettings, session_factory: SessionFactory | None, clock: Callable[[], datetime],
    ) -> None:
        self.settings = settings
        self.clock = clock
        self.groups: dict[GroupKey, TurnQueue] = {}
        self.store = GuardrailStore(token_hex(16), session_factory)
        self.reviews = Reviews(self.store, self.now)
        self.closed = False

    def now(self) -> datetime:
        return self.clock().astimezone(UTC).replace(tzinfo=None)

    def policy(self, key: GroupKey) -> GroupGuardrailSettings | None:
        return self.settings.groups.get(key[2])

    async def request_day(self, key: GroupKey, limit: int) -> date:
        day = self.now().date()
        if not limit:
            return day
        while True:
            used = await self.store.tokens(key, day)
            current_day = self.now().date()
            if current_day == day:
                if used >= limit:
                    raise GroupBudgetExceeded("Group daily token budget reached")
                return day
            day = current_day


@dataclass(slots=True)
class _Turn:
    runtime: _Runtime
    key: GroupKey
    group: TurnQueue
    source: object
    closed: bool = False

    def check_open(self) -> None:
        if self.closed or self.runtime.closed:
            raise asyncio.CancelledError("Group turn has closed")


_RUNTIME: _Runtime | None = None
_ACTIVE: ContextVar[_Turn | None] = ContextVar("llm_chat_guardrail_turn", default=None)


def _group_key(session: Session) -> GroupKey | None:
    channel = session.event.channel
    if channel is None or channel.type == ChannelType.DIRECT:
        return None
    return str(session.account.platform), str(session.account.self_id), str(channel.id)


@asynccontextmanager
async def guardrail_turn(session: Session) -> AsyncIterator[bool]:
    """Admit one eligible group turn and bind all its actual provider requests."""
    current = _ACTIVE.get()
    if current is not None and current.source is session.event:
        current.check_open()
        yield True
        return
    runtime = _RUNTIME
    if runtime is None:
        yield True
        return
    key = _group_key(session)
    policy = runtime.policy(key) if key is not None else None
    if key is None or policy is None:
        yield True
        return
    if runtime.closed:
        yield False
        return
    group = runtime.groups.get(key)
    if group is None:
        group = TurnQueue(policy)
        runtime.groups[key] = group
    user = session.event.user
    try:
        async with group.slot(str(user.id) if user is not None else "") as admitted:
            if not admitted or runtime.closed:
                yield False
                return
            if policy.daily_token_limit:
                await runtime.store.open(runtime.now())
                try:
                    await runtime.request_day(key, policy.daily_token_limit)
                except GroupBudgetExceeded:
                    yield False
                    return
            turn = _Turn(runtime, key, group, session.event)
            token = _ACTIVE.set(turn)
            try:
                yield True
            finally:
                turn.closed = True
                _ACTIVE.reset(token)
    finally:
        if group.idle and runtime.groups.get(key) is group:
            del runtime.groups[key]


async def guarded_model_call(call: Callable[[], Awaitable[_T]], *, usage: Callable[[_T], object]) -> _T:
    """Meter one physical provider request, assigning actual usage to its UTC start day."""
    turn = _ACTIVE.get()
    if turn is None:
        return await call()
    runtime = turn.runtime
    limit = turn.group.policy.daily_token_limit

    async def measured() -> _T:
        turn.check_open()
        await runtime.store.open(runtime.now())
        day = await runtime.request_day(turn.key, limit)
        turn.check_open()
        response = await call()
        actual = normalize_usage(usage(response))["total_tokens"]
        if actual:
            await settle(runtime.store.add_tokens(turn.key, day, actual))
        return response

    if limit:
        # A group with a daily cap cannot start multiple model requests against
        # the same stale balance. A provider reports actual tokens only afterward.
        async with turn.group.model_lock:
            return await measured()
    return await measured()


async def daily_group_usage(platform: str, self_id: str, channel_id: str, *, day: date | None = None) -> int:
    """Return the persisted total for a group and UTC date, defaulting to today."""
    runtime = _RUNTIME
    if runtime is None:
        return 0
    now = runtime.now()
    await runtime.store.open(now)
    return await runtime.store.tokens((platform, self_id, channel_id), day or now.date())


@asynccontextmanager
async def review_group_delivery(
    session: Session, payload: str | MessageChain, texts: Sequence[str], state: DeliveryState | None, *,
    text_message: bool | None = None,
) -> AsyncIterator[ReviewedMessage | None]:
    current = _ACTIVE.get()
    runtime = _RUNTIME
    if current is None and runtime is None:
        yield None
        return
    key = _group_key(session)
    if current is not None and current.key == key:
        current.check_open()
        runtime = current.runtime
    policy = runtime.policy(key) if runtime is not None and key is not None else None
    if runtime is None or key is None or policy is None or policy.review == "off":
        yield None
        return
    from ..questions.delivery import question_is_sending

    source = session.event.message
    source_id = str(source.id) if source is not None else ""
    content = MessageChain(payload) if isinstance(payload, str) else payload
    async with runtime.reviews.gate(
        key, source_id, content, texts, state, policy=policy.review, timeout=policy.review_timeout_seconds,
        editable=(text_message if text_message is not None else bool(texts)) and not question_is_sending(),
    ) as result:
        yield result


def install_guardrails(
    config: LLMChatConfig, *, session_factory: SessionFactory | None = None,
    clock: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> Callable[[], Awaitable[None]]:
    """Install group controls and keep past reviews accessible when review is off."""
    global _RUNTIME
    settings = config.guardrails
    previous = _RUNTIME
    runtime = _Runtime(settings, session_factory, clock) if settings.enabled and settings.groups else None
    remove_webui = None
    if runtime is not None and Plugin.current() is not None:
        from .webui import install_review_webui

        remove_webui = install_review_webui(runtime.reviews)
    _RUNTIME = runtime

    async def dispose() -> None:
        global _RUNTIME
        if runtime is not None:
            runtime.closed = True
            for group in runtime.groups.values():
                group.cancel_waiters()
            runtime.reviews.close()
        if _RUNTIME is runtime:
            _RUNTIME = previous if previous is not None and not previous.closed else None
        if remove_webui is not None:
            remove_webui()

    return dispose
