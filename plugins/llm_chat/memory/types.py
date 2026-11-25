"""Immutable fact-memory claim snapshots."""

from dataclasses import dataclass
from datetime import datetime

from ..core.types import JSONType


class MemoryClaimDeferred(RuntimeError):
    """Unconsumed evidence exists, but the owner is already claimed or changed."""


class MemoryConflict(RuntimeError):
    """A memory claim or its canonical owner was superseded."""


@dataclass(frozen=True, slots=True)
class MemoryBatch:
    extraction_ref: str
    user_id: str
    channel_id: str
    persona_prompt: str
    turn_ids: tuple[int, ...]
    evidence_keys: tuple[tuple[int, str], ...]
    event_ids: tuple[int, ...]
    episodes: tuple[dict[str, JSONType], ...]
    revision: int
    queued_at: datetime
    started_at: datetime
    model: str
