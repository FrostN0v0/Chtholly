"""Owned score requests for ambient inputs, independent of a running generation."""

from __future__ import annotations

from typing import TYPE_CHECKING
import asyncio
from datetime import datetime
from collections import deque
from dataclasses import field, replace, dataclass
from collections.abc import Callable, Awaitable

from satori import ChannelType
from arclet.entari.logger import log

from utils.companion_core.speech import SpeechGateResult
from utils.companion_core.dialogue import ambient_deadline

from . import dialogue_store
from .types import ModeSnapshot
from ..models import ChatScope
from ..conversation_journal.store import record_admission
from ..conversation_journal.runtime import admission_sources

if TYPE_CHECKING:
    from .dialogue_manager import DialogueInput, _Owner

SpeechGate = Callable[[ChatScope, ModeSnapshot, tuple["DialogueInput", ...]], Awaitable[SpeechGateResult]]
_LOGGER = log.wrapper("[llm_chat.companion.speech]")


@dataclass(slots=True)
class AdmissionState:
    revision: int = 0
    task: asyncio.Task[None] | None = None
    approved: dict[int, SpeechGateResult] = field(default_factory=dict)


def direct_input(item: DialogueInput) -> bool:
    return item.directed or item.session.channel.type == ChannelType.DIRECT


def eligible(owner: _Owner, item: DialogueInput) -> bool:
    return direct_input(item) or item.sequence in owner.admission.approved


def changed(owner: _Owner, *, invalidate: bool = False) -> None:
    owner.admission.revision += 1
    if invalidate:
        owner.admission.approved.clear()


def cancel(owner: _Owner) -> None:
    changed(owner, invalidate=True)
    task = owner.admission.task
    if task is not None:
        task.cancel()


def consume(owner: _Owner, item: DialogueInput) -> DialogueInput:
    owner.admission.approved.pop(item.sequence, None)
    return item


class DialogueAdmission:
    def __init__(
        self,
        gate: SpeechGate,
        *,
        threshold: float,
        current: Callable[[_Owner], bool],
        wake: Callable[[], None],
        push: Callable[[_Owner], None],
        tasks: set[asyncio.Task[None]],
        session_factory,
        max_inputs: int,
        max_chars: int,
    ) -> None:
        self._gate = gate
        self._threshold = threshold
        self._current = current
        self._wake = wake
        self._push = push
        self._tasks = tasks
        self._factory = session_factory
        self._max_inputs = max_inputs
        self._max_chars = max_chars

    def due(self, owner: _Owner) -> datetime | None:
        if not self._current(owner) or owner.faulted or owner.admission.task is not None:
            return None
        if owner.predecessor is not None and not owner.predecessor.done():
            return None
        pending = [item for item in owner.pending if not eligible(owner, item)]
        if not pending:
            return None
        due = ambient_deadline(pending[0].received_at, pending[-1].received_at)
        if owner.task is None and owner.schedule is not None and owner.schedule.not_before is not None:
            due = max(due, owner.schedule.not_before)
        return due

    def start(self, owner: _Owner) -> None:
        if owner.admission.task is not None or not self._current(owner):
            return
        inputs: list[DialogueInput] = []
        characters = 0
        for item in owner.pending:
            if eligible(owner, item):
                continue
            if inputs and characters + item.characters > self._max_chars:
                break
            inputs.append(item)
            characters += item.characters
            if len(inputs) >= self._max_inputs or characters >= self._max_chars:
                break
        if not inputs:
            return
        task = asyncio.create_task(
            self._evaluate(owner, tuple(inputs), owner.admission.revision),
            name=f"companion-speech-{owner.scope.id}",
        )
        owner.admission.task = task
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _evaluate(self, owner: _Owner, inputs: tuple[DialogueInput, ...], revision: int) -> None:
        task = asyncio.current_task()
        try:
            if not await dialogue_store.valid(owner.mode, session_factory=self._factory):
                owner.stopped = True
                return
            if not self._current(owner) or owner.admission.revision != revision:
                return
            started_at = datetime.utcnow()
            source_versions = await admission_sources(
                owner.scope, inputs, **({"session_factory": self._factory} if self._factory is not None else {})
            )
            if not self._current(owner) or owner.admission.revision != revision:
                return
            try:
                result = await self._gate(owner.scope, owner.mode, inputs)
                if not isinstance(result, SpeechGateResult):
                    raise TypeError("Speech gate did not return an admission result")
            except Exception:
                result = SpeechGateResult("unavailable", None, self._threshold)
            if not self._current(owner) or owner.admission.revision != revision:
                return
            valid = await dialogue_store.valid(owner.mode, session_factory=self._factory)
            if not valid:
                owner.stopped = True
                return
            if not self._current(owner) or owner.admission.revision != revision:
                return
            pending = {item.sequence: item for item in owner.pending}
            if any(pending.get(item.sequence) is not item for item in inputs):
                return
            await record_admission(
                owner.scope,
                owner.mode,
                inputs,
                result,
                started_at=started_at,
                finished_at=datetime.utcnow(),
                source_versions=source_versions,
                **({"session_factory": self._factory} if self._factory is not None else {}),
            )
            if not await dialogue_store.valid(owner.mode, session_factory=self._factory):
                owner.stopped = True
                return
            if not self._current(owner) or owner.admission.revision != revision:
                return
            pending = {item.sequence: item for item in owner.pending}
            if any(pending.get(item.sequence) is not item for item in inputs):
                return
            fallback = result.status in {"unavailable", "refused"}
            admitted = result.allowed or fallback
            if admitted:
                for index, item in enumerate(inputs):
                    owner.admission.approved[item.sequence] = result if index == 0 else replace(result, context="")
                owner.pending = deque(
                    replace(item, speech=owner.admission.approved[item.sequence])
                    if item.sequence in owner.admission.approved
                    else item
                    for item in owner.pending
                )
            else:
                rejected = {item.sequence for item in inputs}
                owner.pending = deque(item for item in owner.pending if item.sequence not in rejected)
                owner.space.set()
            score = f"{result.score.score:.2f}" if result.score is not None else "unknown"
            _LOGGER.info(
                f"scope={owner.scope.scope_ref} decision={result.status} score={score} "
                f"threshold={result.threshold:g} admitted={admitted} fallback_to_main={fallback} inputs={len(inputs)}"
            )
            self._push(owner)
        except Exception:
            owner.faulted = True
            _LOGGER.warning("Companion speech admission failed; this owner will not replay work")
        finally:
            if owner.admission.task is task:
                owner.admission.task = None
            self._wake()
