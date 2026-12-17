"""Wait for a finite guardrail transition even when its owner is cancelled."""

from __future__ import annotations

import asyncio
from typing import TypeVar
from collections.abc import Awaitable

_T = TypeVar("_T")


async def settle(operation: Awaitable[_T]) -> _T:
    task = asyncio.ensure_future(operation)
    cancelled = False
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            cancelled = True
    result = task.result()
    if cancelled:
        raise asyncio.CancelledError
    return result
