"""Import-safe implementations and helpers for llm_chat LLM tools."""

from .support import audio_mime_type, truncate_for_tts

__all__ = ["audio_mime_type", "truncate_for_tts"]
