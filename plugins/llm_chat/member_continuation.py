"""Turn-local control over whether to accept the directed member's later input."""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from collections.abc import Iterator
from typing import Literal

_Continuation = Literal["listen", "end"]


@dataclass(slots=True)
class DialogueControl:
    _continuation: _Continuation = field(default="listen", init=False)
    _live: bool = field(default=True, init=False)

    @property
    def continuation(self) -> _Continuation:
        return self._continuation

    def validate(self, continuation: _Continuation | None) -> _Continuation:
        if current_dialogue_control() is not self:
            raise ValueError("Dialogue control is no longer live")
        if continuation is None or continuation == "listen":
            return "listen"
        if continuation == "end":
            return "end"
        raise ValueError("continuation must be listen or end")

    def commit(self, continuation: _Continuation) -> None:
        self._continuation = self.validate(continuation)


_ACTIVE: ContextVar[DialogueControl | None] = ContextVar("llm_chat_dialogue_control", default=None)


@contextmanager
def dialogue_control_scope() -> Iterator[DialogueControl]:
    control = DialogueControl()
    token = _ACTIVE.set(control)
    try:
        yield control
    finally:
        control._live = False
        _ACTIVE.reset(token)


def current_dialogue_control() -> DialogueControl | None:
    control = _ACTIVE.get()
    return control if control is not None and control._live else None
