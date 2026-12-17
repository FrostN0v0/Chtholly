"""In-process, one-job model relay grants; no reusable model credentials."""

from __future__ import annotations

import asyncio
from hmac import compare_digest
from secrets import token_hex
from time import monotonic
from collections.abc import Awaitable, Callable

from .protocol import MAX_PROMPT_BYTES, MAX_RELAY_BYTES, TOKEN
from .store import WorkspaceKey


class RelayGrant:
    def __init__(self, job_ref: str, owner: WorkspaceKey, seconds: float, quota: int) -> None:
        self.job_ref = job_ref
        self.owner = owner
        self.token = token_hex(24)
        self.expires = monotonic() + seconds
        self.remaining = quota
        self.closed = False

    async def request(
        self, job_ref: str, owner: WorkspaceKey, token: object, prompt: object,
        complete: Callable[[str], Awaitable[str]], used: Callable[[], Awaitable[None]],
    ) -> dict[str, str]:
        remaining_time = self.expires - monotonic()
        if (
            self.closed or remaining_time <= 0 or self.remaining <= 0 or job_ref != self.job_ref
            or owner != self.owner or not isinstance(token, str) or not TOKEN.fullmatch(token)
            or not compare_digest(token, self.token)
        ):
            return {"error": "Workspace relay authorization expired or exhausted"}
        if not isinstance(prompt, str) or not 0 < len(prompt.encode("utf-8", "replace")) <= MAX_PROMPT_BYTES:
            return {"error": "Workspace relay prompt exceeds its limit"}
        self.remaining -= 1
        await used()
        try:
            async with asyncio.timeout(min(20.0, max(0, self.expires - monotonic()))):
                text = await complete(prompt)
        except Exception:
            return {"error": "The authorized workspace model request failed"}
        if self.closed or self.expires <= monotonic():
            return {"error": "Workspace relay authorization expired"}
        return {"text": text.encode("utf-8", "replace")[:MAX_RELAY_BYTES].decode("utf-8", "ignore")}
