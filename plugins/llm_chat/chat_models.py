"""Product-owned chat choices. Native model entries supply connections, never session state."""

from __future__ import annotations

from dataclasses import dataclass

from entari_plugin_llm.config import _conf
from entari_plugin_llm.exception import ModelNotFoundError

from utils.llm_model_core.provider import requests_fast_tier

from .config import LLMChatConfig
from .operations import CURRENT_MODEL
from .operations.routing import chat_compatible


@dataclass(frozen=True, slots=True)
class ChatModel:
    name: str
    alias: str

    @property
    def label(self) -> str:
        name = f"{self.alias} · {self.name}" if self.alias and self.alias != self.name else self.name
        return name + (" · Fast" if requests_fast_tier(self.name) else "")


class ChatModels:
    """Expose only public identifiers, in registration order, one choice per endpoint name."""

    def __init__(self, config: LLMChatConfig) -> None:
        self.options: dict[str, ChatModel] = {}
        self._keys: dict[str, ChatModel] = {}
        image_model = config.media.images.generation.model
        for entry in _conf.models:
            if image_model and image_model in (entry.name, entry.alias):
                continue
            if not chat_compatible(entry.name):
                continue
            model = self.options.setdefault(entry.name, ChatModel(entry.name, entry.alias or ""))
            self._keys.setdefault(entry.name, model)
            if entry.alias:
                self._keys.setdefault(entry.alias, model)
        preferred = self._keys.get(config.chat.model) if config.chat.model else next(iter(self.options.values()), None)
        route = config.operations.routes.get("chat")
        if not route:
            self.default = preferred
        else:
            self.default = None
            for key in route:
                self.default = preferred if key == CURRENT_MODEL else self._keys.get(key)
                if self.default is not None:
                    break

    def lookup(self, value: str) -> ChatModel | None:
        if value in self._keys:
            return self._keys[value]
        for number, model in enumerate(self.options.values(), 1):
            if value == str(number):
                return model
        return None

    def effective(self, selection: str) -> ChatModel | None:
        # A removed identifier must not be silently rebound to somebody else's alias.
        return self.options.get(selection) or self.default

    def name(self, selection: str) -> str:
        model = self.effective(selection)
        if model is None:
            raise ModelNotFoundError("没有可用的聊天模型")
        return model.name


def chat_turn_config(config: LLMChatConfig, selection: str) -> LLMChatConfig:
    """Freeze this turn's main choice without editing global routes or auxiliary tasks."""
    models = ChatModels(config)
    name = models.name(selection)
    if not selection and config.chat.model == name:
        return config
    chat = config.chat.model_copy(update={"model": name})
    ops = config.operations
    if selection in models.options:
        routes = {**ops.routes, "chat": [name], "vision_chat": [name]}
        ops = ops.model_copy(update={"routes": routes})
    return config.model_copy(update={"chat": chat, "operations": ops})
