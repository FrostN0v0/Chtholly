"""Passive continuation decisions and ambient input batching."""
from __future__ import annotations
from typing import Literal
from datetime import datetime, timedelta
from dataclasses import dataclass

DialogueAction = Literal["listen", "end"]
AMBIENT_QUIET_SECONDS = 2
AMBIENT_CAP_SECONDS = 5


@dataclass(frozen=True, slots=True)
class DialogueDecision:
    action: DialogueAction = "listen"

    def __post_init__(self):
        if self.action not in {"listen", "end"}:
            raise ValueError("Continuation must be listen or end")


def ambient_deadline(first: datetime, latest: datetime) -> datetime:
    """Batch only actual pending ambient input, never wake an idle listener."""
    return min(first + timedelta(seconds=AMBIENT_CAP_SECONDS), latest + timedelta(seconds=AMBIENT_QUIET_SECONDS))
