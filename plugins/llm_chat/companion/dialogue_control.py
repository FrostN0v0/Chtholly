"""Generation-local continuation committed atomically with finish_turn."""
from __future__ import annotations
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from utils.companion_core.dialogue import DialogueDecision


@dataclass(slots=True)
class DialogueControl:
    _decision: DialogueDecision = field(default_factory=DialogueDecision, init=False)
    _engaged_speakers: tuple[str, ...] = field(default=(), init=False)
    _live: bool = field(default=True, init=False)

    @property
    def decision(self):
        return self._decision

    @property
    def engaged_speakers(self):
        return self._engaged_speakers

    @property
    def live(self):
        return self._live

    def validate(self, continuation, engaged_speakers):
        if not self._live or _ACTIVE.get() is not self:
            raise ValueError("Dialogue control is no longer live")
        decision = DialogueDecision(continuation or "listen")
        speakers = tuple(engaged_speakers or ())
        if engaged_speakers is not None:
            from .participants import current_companion_participants
            registry = current_companion_participants()
            if registry is None:
                if speakers:
                    raise ValueError("Engagement requires actual ambient participants")
            else:
                registry.validate_engagement(speakers)
        return decision, speakers

    def commit(self, decision, speakers):
        # Validation precedes this no-await mutation and resolution commit.
        from .participants import current_companion_participants
        registry = current_companion_participants()
        if registry is not None:
            registry.engage(list(speakers))
        self._decision, self._engaged_speakers = decision, speakers

    def close(self):
        self._live = False


_ACTIVE: ContextVar[DialogueControl | None] = ContextVar("llm_chat_dialogue_control", default=None)


@contextmanager
def dialogue_control_scope():
    control = DialogueControl()
    token = _ACTIVE.set(control)
    try:
        yield control
    finally:
        control.close()
        _ACTIVE.reset(token)


def current_dialogue_control():
    control = _ACTIVE.get()
    return control if control is not None and control.live else None
