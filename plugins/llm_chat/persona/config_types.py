"""Small protocols shared by persona runtime modules."""

from __future__ import annotations

from typing import Protocol

from ..config import MemorySettings


class LLMChatConfigLike(Protocol):
    @property
    def memory(self) -> MemorySettings: ...
