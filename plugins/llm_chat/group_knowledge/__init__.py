"""Opt-in llm_chat group knowledge."""

from .settings import GroupKnowledgeSettings

__all__ = ["GroupKnowledgeSettings", "register_group_knowledge_tools", "sticker_retention_allowed"]


def __getattr__(name: str):
    if name in {"register_group_knowledge_tools", "sticker_retention_allowed"}:
        from . import runtime

        return getattr(runtime, name)
    raise AttributeError(name)
