"""FIFO group admission with per-member reservations and cancellable waiters."""

from __future__ import annotations

import asyncio
from collections import Counter, deque
from contextlib import asynccontextmanager
from collections.abc import AsyncIterator
from dataclasses import dataclass

from .settings import GroupGuardrailSettings


@dataclass(slots=True)
class _Waiter:
    member: str
    ready: asyncio.Future[None]
    acquired: bool = False


class TurnQueue:
    def __init__(self, policy: GroupGuardrailSettings) -> None:
        self.policy = policy
        self._active = 0
        self._members: Counter[str] = Counter()
        self._waiters: deque[_Waiter] = deque()
        self.model_lock = asyncio.Lock()

    @property
    def idle(self) -> bool:
        return not self._active and not self._waiters

    def cancel_waiters(self) -> None:
        while self._waiters:
            self._waiters.popleft().ready.cancel()

    def _available(self, member: str) -> bool:
        return self._active < self.policy.group_concurrency and self._members[member] < self.policy.member_concurrency

    def _acquire(self, member: str) -> None:
        self._active += 1
        self._members[member] += 1

    def _release(self, member: str) -> None:
        self._active -= 1
        self._members[member] -= 1
        if self._members[member] == 0:
            del self._members[member]

    def _advance(self) -> None:
        while self._waiters:
            candidate = self._waiters[0]
            if candidate.ready.done():
                self._waiters.popleft()
                continue
            if not self._available(candidate.member):
                break
            self._waiters.popleft()
            self._acquire(candidate.member)
            candidate.acquired = True
            candidate.ready.set_result(None)

    @asynccontextmanager
    async def slot(self, member: str) -> AsyncIterator[bool]:
        self._advance()
        if not self._waiters and self._available(member):
            self._acquire(member)
            try:
                yield True
            finally:
                self._release(member)
                self._advance()
            return
        # A cancelled waiter may not yet have resumed to remove itself.
        if len(self._waiters) >= self.policy.queue_capacity:
            if any(item.ready.cancelled() for item in self._waiters):
                self._waiters = deque(item for item in self._waiters if not item.ready.cancelled())
            if len(self._waiters) >= self.policy.queue_capacity:
                yield False
                return
        waiter = _Waiter(member, asyncio.get_running_loop().create_future())
        self._waiters.append(waiter)
        try:
            await waiter.ready
            yield True
        finally:
            if waiter.acquired:
                self._release(member)
            elif waiter in self._waiters:
                self._waiters.remove(waiter)
            self._advance()
