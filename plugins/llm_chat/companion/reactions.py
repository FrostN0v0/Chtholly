"""Reaction feedback for real companion inputs applied to a model request."""

from __future__ import annotations

import asyncio
from collections.abc import Sequence

from arclet.entari import Session

from ..reaction_feedback import (
    WarningSink,
    ReactionStage,
    ReactionTarget,
    TerminalReactionStage,
    MessageReactionFeedback,
    _tool_stage,
    reaction_target,
)


class AppliedInputReactionFeedback:
    """Remember stages without acknowledging observed, queued or deferred input.

    Only ``apply_inputs`` may attach protocol targets. Admission and input
    normalization must not call it: the native model request boundary does.
    """

    def __init__(self, warn: WarningSink, *, timeout_seconds: float = 2.0) -> None:
        self._warn = warn
        self._timeout_seconds = timeout_seconds
        self._targets: dict[ReactionTarget, MessageReactionFeedback] = {}
        self._stage: ReactionStage = "processing"
        self._terminal = False
        self._closed = False
        self._lock = asyncio.Lock()

    @property
    def terminal(self) -> bool:
        return self._terminal

    async def apply_inputs(self, sessions: Sequence[Session]) -> None:
        """Attach only the exact native sources included in the imminent request."""
        async with self._lock:
            if self._terminal or self._closed:
                return
            added: list[MessageReactionFeedback] = []
            for session in sessions:
                target = reaction_target(session)
                if target is None or target in self._targets:
                    continue
                feedback = MessageReactionFeedback(session, self._warn, timeout_seconds=self._timeout_seconds)
                self._targets[target] = feedback
                added.append(feedback)
            stage = self._stage
        # Per-message workers do protocol IO; this only starts/coalesces them.
        # In particular a slow first message cannot delay another user's reply.
        await asyncio.gather(*(feedback.set_stage("processing") for feedback in added))
        if stage != "processing":
            await asyncio.gather(*(feedback.set_stage(stage) for feedback in added))

    async def set_stage(self, stage: ReactionStage) -> None:
        async with self._lock:
            if self._terminal or self._closed:
                return
            self._stage = stage
            targets = tuple(self._targets.values())
        await asyncio.gather(*(feedback.set_stage(stage) for feedback in targets))

    async def tool_started(self, tool_name: str) -> None:
        # Keep tool mapping in the native feedback implementation, not a second
        # collection of copied emoji/tool constants.
        await self.set_stage(_tool_stage(tool_name))

    async def tool_failed(self) -> None:
        await self.set_stage("recoverable_error")

    async def finish(self, stage: TerminalReactionStage) -> None:
        async with self._lock:
            if self._terminal:
                return
            self._terminal = True
            targets = tuple(self._targets.values())
        await asyncio.gather(*(feedback.finish(stage) for feedback in targets))

    async def finish_silent(self) -> None:
        """Keep native silent semantics: clear transient feedback, no read state."""
        async with self._lock:
            if self._terminal:
                return
            self._terminal = True
            targets = tuple(self._targets.values())
        await asyncio.gather(*(feedback.finish_silent() for feedback in targets))

    async def clear_transient(self) -> None:
        async with self._lock:
            self._closed = True
            targets = tuple(self._targets.values())
        await asyncio.gather(*(feedback.clear_transient() for feedback in targets))

    async def aclose(self) -> None:
        await self.clear_transient()
