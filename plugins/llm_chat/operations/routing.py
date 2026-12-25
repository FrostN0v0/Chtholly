"""Select ordered model snapshots from Entari's existing registry."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping, Sequence
from typing import TYPE_CHECKING, Any, TypeVar

import httpx
from litellm import model_cost
from openai import APIError
from agno.exceptions import ModelProviderError

from . import CURRENT_MODEL, ModelTask, OperationSettings
from .telemetry import current_invocation, installed_settings, invocation_scope, operation_span
from ..steering import SteerPending
from ..core.errors import is_moderation_empty_choices_error

if TYPE_CHECKING:
    from entari_plugin_llm.config import ScopedModel

_Response = TypeVar("_Response")


class ModelRoute:
    def __init__(self, models: tuple[ScopedModel, ...], *, configured: bool = True) -> None:
        self.models = models
        self.index = 0
        self.configured = configured

    @property
    def model(self) -> ScopedModel:
        return self.models[self.index]

    async def run(
        self,
        call: Callable[[ScopedModel], Awaitable[_Response]],
        *,
        replay_safe: Callable[[], bool] | None = None,
    ) -> _Response:
        while True:
            try:
                return await call(self.model)
            except (RuntimeError, ValueError, OSError, httpx.HTTPError, APIError, ModelProviderError) as exc:
                invocation = current_invocation()
                if (
                    self.index + 1 == len(self.models)
                    or isinstance(exc, SteerPending)
                    or is_moderation_empty_choices_error(exc)
                    or invocation is not None and (invocation.effects_started or invocation.route_refused)
                    or replay_safe is not None and not replay_safe()
                ):
                    raise
                self.index += 1


def chat_compatible(name: str) -> bool:
    catalog = model_cost.get(name, {})
    mode = catalog.get("mode")
    return (
        (not mode or mode in {"chat", "responses"})
        and catalog.get("supports_function_calling") is not False
        and not name.rsplit("/", 1)[-1].lower().startswith(("gpt-image-", "text-embedding-", "dall-e-"))
    )


def model_route(
    task: ModelTask,
    preferred: str | None,
    channel_id: str = "$default",
    *,
    settings: OperationSettings | None = None,
    image_input: bool = False,
    fallback: ScopedModel | None = None,
) -> ModelRoute:
    from entari_plugin_llm.capabilities import supports_vision
    from entari_plugin_llm.config import get_model_list
    from entari_plugin_llm.exception import ModelNotFoundError
    from utils.llm_model_core.snapshot import resolve_model_snapshot

    settings = settings if settings is not None else installed_settings()
    names = settings.routes.get(task) if settings is not None else None
    if not names and task == "vision_chat" and settings is not None:
        names = settings.routes.get("chat")
    if not names:
        model = fallback if fallback is not None else resolve_model_snapshot(preferred, channel_id)
        return ModelRoute((model,), configured=False)
    registered = get_model_list()
    matched: dict[str, ScopedModel] = {}
    tool_task = task in {"chat", "vision_chat"}
    for name in names:
        if name == CURRENT_MODEL:
            try:
                model = fallback if fallback is not None else resolve_model_snapshot(preferred, channel_id)
            except ModelNotFoundError:
                continue
        elif name in registered:
            model = resolve_model_snapshot(name, channel_id)
        else:
            raise ModelNotFoundError(f"llm_chat operations.routes.{task} refers to an unregistered model")
        if tool_task:
            if not chat_compatible(model.name):
                continue
        elif (mode := model_cost.get(model.name, {}).get("mode")) and mode not in {"chat", "responses"}:
            continue
        if not image_input or supports_vision(model):
            matched.setdefault(model.name, model)
    if not matched:
        raise ModelNotFoundError(f"llm_chat operations.routes.{task} has no compatible model")
    return ModelRoute(tuple(matched.values()))


def chat_accepts_image(
    settings: OperationSettings,
    model_name: str | None,
    channel_id: str,
    *,
    has_image_inputs: bool,
    legacy_supports_images: bool,
) -> bool:
    """Decide whether to load pixels before the turn's message is assembled."""
    if not has_image_inputs or not (settings.routes.get("vision_chat") or settings.routes.get("chat")):
        return legacy_supports_images
    from entari_plugin_llm.exception import ModelNotFoundError

    try:
        model_route("vision_chat", model_name, channel_id, settings=settings, image_input=True)
        return True
    except ModelNotFoundError:
        return False  # The existing description path can still supply text context.


def messages_include_images(messages: Sequence[Mapping[str, Any]]) -> bool:
    return any(
        isinstance(content := message.get("content"), list)
        and any(isinstance(part, Mapping) and part.get("type") in {"image", "image_url"} for part in content)
        or bool(message.get("images"))
        for message in messages
    )


async def routed_completion(
    task: ModelTask,
    preferred: str | None,
    *,
    messages: Sequence[Mapping[str, Any]],
    timeout: float,
    max_tokens: int | None = None,
    channel_id: str = "$default",
    settings: OperationSettings | None = None,
    parameters: Mapping[str, Any] | None = None,
    legacy_channel_default: bool = False,
) -> str:
    from entari_plugin_llm.exception import ModelNotFoundError
    from utils.llm_model_core.completion import strict_completion

    from ..provider_boundary import configure_audited_model

    try:
        route = model_route(task, preferred, channel_id, settings=settings, image_input=task == "vision")
    except ModelNotFoundError:
        if not legacy_channel_default:
            raise
        route = model_route(task, preferred, settings=settings, image_input=task == "vision")

    with invocation_scope(task) as invocation:
        async def run(model: ScopedModel) -> str:
            invocation.attempt += 1
            with operation_span("model.attempt", dimension=model.name):
                return await strict_completion(
                    model, messages=messages, timeout=timeout, max_tokens=max_tokens, parameters=parameters,
                    configure_model=configure_audited_model,
                )

        return await route.run(run)
