"""Ready-only group delivery and immutable native reply attribution."""

from __future__ import annotations

import time
import asyncio
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import field, dataclass
from collections.abc import Callable, Iterator, Sequence, Awaitable

from satori import ChannelType
from arclet.entari import Session, MessageChain, MessageCreatedEvent
from arclet.letoderea import Scope
from arclet.entari.event.api import SendResponse

from utils.group_delivery_core import DeliveryQueue

from .guardrails import guardrail_turn, review_group_delivery
from .core.delivery import (
    DEFAULT_DELIVERY_LIMITS,
    DeliveryState,
    normalize_delivery_delay,
    delivery_interval_seconds,
)
from .reply_record import group_reply_is_shared
from .reply_payload import quote_request, supports_reply
from .transport import send_prepared_transport

_ChannelKey = tuple[str, str, str]
_IDLE_CHANNEL_SECONDS = 8.0


@dataclass
class _Channel:
    queue: DeliveryQueue
    references: int = 0
    sends: set[asyncio.Task[object]] = field(default_factory=set)
    expiry: asyncio.TimerHandle | None = None


@dataclass
class _Runtime:
    clock: Callable[[], float]
    sleep: Callable[[float], Awaitable[None]]
    transport_timeout: float
    channels: dict[_ChannelKey, _Channel] = field(default_factory=dict)
    closed: bool = False

    def release(self, key: _ChannelKey, channel: _Channel) -> None:
        if self.closed or channel.references or channel.sends or channel.expiry is not None:
            return

        def expire() -> None:
            channel.expiry = None
            if not channel.references and not channel.sends and self.channels.get(key) is channel:
                channel.queue.close()
                del self.channels[key]

        channel.expiry = asyncio.get_running_loop().call_later(_IDLE_CHANNEL_SECONDS, expire)


@dataclass
class _Turn:
    runtime: _Runtime
    key: _ChannelKey
    channel: _Channel
    source: object
    message_id: str
    scheduled_reminder: bool = False
    token: object = field(default_factory=object)
    closed: bool = False
    pending_attribution: bool = False
    last_send: float | None = None
    sends: set[asyncio.Task[object]] = field(default_factory=set)


_CURRENT: ContextVar[_Turn | None] = ContextVar("llm_chat_group_delivery", default=None)
_SENDING: ContextVar[_Turn | None] = ContextVar("llm_chat_group_transport", default=None)
_RUNTIME: _Runtime | None = None


def _key(session: Session) -> _ChannelKey:
    return session.account.platform, session.account.self_id, session.channel.id


@contextmanager
def group_delivery_scope(
    session: Session, *, scheduled_reminder: bool = False
) -> Iterator[None]:
    """Bind the full claimed turn, without reserving any channel sending time."""
    runtime = _RUNTIME
    source = session.event
    if (
        runtime is None
        or runtime.closed
        or (not scheduled_reminder and not isinstance(source, MessageCreatedEvent))
        or source.channel is None
        or source.channel.type == ChannelType.DIRECT
        or (not scheduled_reminder and (source.message is None or not source.message.id))
    ):
        yield
        return
    key = _key(session)
    channel = runtime.channels.get(key)
    if channel is None:
        channel = _Channel(DeliveryQueue(clock=runtime.clock, sleep=runtime.sleep))
        runtime.channels[key] = channel
    if channel.expiry is not None:
        channel.expiry.cancel()
        channel.expiry = None
    channel.references += 1
    turn = _Turn(
        runtime,
        key,
        channel,
        source,
        "" if scheduled_reminder or source.message is None else str(source.message.id),
        scheduled_reminder,
    )
    token = _CURRENT.set(turn)
    try:
        yield
    finally:
        turn.closed = True
        channel.queue.cancel_turn(turn.token)
        for task in tuple(turn.sends):
            if task is not asyncio.current_task():
                task.cancel()
        channel.references -= 1
        runtime.release(key, channel)
        _CURRENT.reset(token)


def _turn_for(session: Session) -> _Turn | None:
    turn = _CURRENT.get()
    if turn is None or session.event is not turn.source or _key(session) != turn.key:
        return None
    if turn.closed or turn.runtime.closed:
        raise asyncio.CancelledError
    return turn


async def send_group_delivery(
    session: Session,
    payload: str | MessageChain,
    state: DeliveryState | None,
    *,
    delay_seconds: float | None = None,
    texts: Sequence[str] = (),
    media: bool | int = False,
    text_message: bool | None = None,
    before_start: Callable[[], Awaitable[None] | None] | None = None,
    reply_to_id: str | None = None,
) -> bool:
    """Schedule prepared content only; preserve the caller's audit and authorization context."""
    turn = _turn_for(session)
    if turn is None:
        return False
    limits = state.limits if state is not None else DEFAULT_DELIVERY_LIMITS
    interval = delivery_interval_seconds(limits, normalize_delivery_delay(delay_seconds))
    now = turn.runtime.clock()
    not_before = now if turn.last_send is None else max(now, turn.last_send + interval)
    if state is not None and state.last_delivery_at is not None:
        remaining = interval - max(0.0, state.clock() - state.last_delivery_at)
        not_before = max(not_before, now + remaining)
    task = asyncio.current_task()
    if task is None:
        raise RuntimeError("Group delivery requires an active task")
    turn.sends.add(task)
    turn.channel.sends.add(task)
    try:
        async with (
            review_group_delivery(session, payload, texts, state, text_message=text_message) as review,
            turn.channel.queue.slot(turn.token, not_before=not_before, interval=interval) as permit,
        ):
            if turn.closed or turn.runtime.closed:
                raise asyncio.CancelledError
            content = review.content if review is not None else MessageChain(payload) if isinstance(payload, str) else payload
            quotable = supports_reply(content, session.account)
            automatic = not turn.scheduled_reminder and not group_reply_is_shared(session)
            if reply_to_id is None and automatic and quotable and (permit.reply or turn.pending_attribution):
                reply_to_id = turn.message_id
            outgoing = quote_request(content, reply_to_id) if reply_to_id else content
            token = _SENDING.set(turn)
            try:
                await send_prepared_transport(
                    session, outgoing, state, texts=texts, media=media, text_message=text_message,
                    before_start=before_start, timeout=turn.runtime.transport_timeout, review=review,
                )
            finally:
                _SENDING.reset(token)
            turn.last_send = turn.runtime.clock()
            if reply_to_id:
                turn.pending_attribution = False
            elif automatic and not quotable and permit.reply:
                turn.pending_attribution = True
            return True
    finally:
        turn.sends.discard(task)
        turn.channel.sends.discard(task)
        turn.runtime.release(turn.key, turn.channel)


async def send_guarded_group_output(
    session: Session, payload: str | MessageChain, *,
    before_start: Callable[[], Awaitable[None]] | None = None,
) -> bool:
    """Send an authorized background message in its real group without quoting an inbound trigger."""
    channel = session.event.channel
    if channel is None or channel.type == ChannelType.DIRECT:
        return False
    async with guardrail_turn(session) as admitted:
        if not admitted:
            return False
        with group_delivery_scope(session, scheduled_reminder=True):
            from .tools._delivery import send_with_delivery

            await send_with_delivery(session, payload, None, before_start=before_start)
        return True


def install_group_delivery(
    *,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    transport_timeout: float = 30.0,
) -> Callable[[], Awaitable[None]]:
    """Own interruption observers, scopes and cancellable transports for one plugin load."""
    global _RUNTIME
    previous = _RUNTIME
    runtime = _Runtime(clock, sleep, transport_timeout)
    _RUNTIME = runtime
    scope = Scope.of()

    async def incoming(event: MessageCreatedEvent) -> None:
        if runtime.closed or event.channel is None or event.user is None:
            return
        if event.user.id == event.account.self_id:
            return
        key = event.account.platform, event.account.self_id, event.channel.id
        channel = runtime.channels.get(key)
        if channel is not None:
            channel.queue.interrupt()

    async def outgoing(event: SendResponse) -> None:
        if runtime.closed or not event.result:
            return
        key = event.account.platform, event.account.self_id, event.channel
        sender = _SENDING.get()
        if sender is not None and sender.key == key and event.session is not None:
            if sender.source is event.session.event:
                return
        channel = runtime.channels.get(key)
        if channel is not None:
            channel.queue.interrupt()

    scope.register(incoming, event=MessageCreatedEvent, priority=-1000)
    scope.register(outgoing, event=SendResponse, priority=-1000)

    async def dispose() -> None:
        global _RUNTIME
        if runtime.closed:
            return
        runtime.closed = True
        if _RUNTIME is runtime:
            _RUNTIME = previous if previous is not None and not previous.closed else None
        tasks = set()
        for channel in runtime.channels.values():
            if channel.expiry is not None:
                channel.expiry.cancel()
            channel.queue.close()
            tasks.update(task for task in channel.sends if task is not asyncio.current_task())
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        await asyncio.gather(*(channel.queue.wait_closed() for channel in runtime.channels.values()))
        runtime.channels.clear()
        disposals = scope.dispose()
        if disposals:
            await asyncio.gather(*disposals, return_exceptions=True)

    return dispose
