"""Assemble product policy on public Agno invocation and SDK client seams."""

from __future__ import annotations

import asyncio
from typing import Any
from collections.abc import Mapping

from agno.media import Image
from agno.models.base import Model
from agno.models.message import Message
from agno.models.openai.chat import OpenAIChat

from utils.llm_model_core.provider import (
    configure_completion_client,
    configure_provider_http,
    is_moderation_empty_choices_response,
)

from .model_audit_runtime import audit_http_request, audit_sdk_request, capture_model_call, current_model_audit


class ModerationEmptyChoicesError(RuntimeError):
    """An observed moderation envelope, not an SDK/transport retry condition."""

    def __init__(self) -> None:
        super().__init__("Provider returned a response with no 'choices'; moderation response")


def _google_http_options(options: Any, controls: Mapping[str, Any]) -> Any:
    from google.genai.types import HttpOptions, HttpRetryOptions

    if isinstance(options, dict):
        options = HttpOptions(**options)
    elif options is None:
        options = HttpOptions()
    updates = {}
    if "timeout" in controls:
        updates["timeout"] = int(controls["timeout"] * 1000)
    if "max_retries" in controls:
        retry = options.retry_options or HttpRetryOptions()
        updates["retry_options"] = retry.model_copy(update={"attempts": controls["max_retries"] + 1})
    return options.model_copy(update=updates)


def _configure_model(model: Model, *, product: bool, http_client: Any) -> Model:
    raw_images: tuple[Image, ...] = ()
    moderation_empty = False
    google = any(base.__module__.startswith("agno.models.google.") for base in type(model).__mro__)
    google_controls: dict[str, Any] = {}

    def observe_response(response: object) -> None:
        nonlocal raw_images, moderation_empty
        moderation_empty = is_moderation_empty_choices_response(response)
        if not product:
            return
        from .core.native_images import extract_native_images
        from .core.tool_trace import current_tool_trace

        if current_tool_trace() is None:
            return
        # Observe bytes here, but apply delivery policy after the SDK returns.
        # A media budget refusal must not look like a retryable HTTP failure.
        raw_images = extract_native_images(response)

    boundary = configure_provider_http(
        model, observer=audit_http_request, on_response=observe_response, http_client=http_client
    )
    if boundary is None and http_client is not None:
        raise TypeError("This provider requires injection through its public completion client, not http_client")
    completion_client = boundary is None and configure_completion_client(
        model, observer=audit_sdk_request, on_response=observe_response
    )
    if google:
        get_request_params = getattr(model, "get_request_params")

        def google_request_params(*args: Any, **kwargs: Any) -> dict[str, Any]:
            parameters = get_request_params(*args, **kwargs)
            if not google_controls:
                return parameters
            from google.genai.types import GenerateContentConfig

            config = parameters.get("config")
            if isinstance(config, dict):
                config = GenerateContentConfig(**config)
            elif config is None:
                config = GenerateContentConfig()
            config = config.model_copy(update={"http_options": _google_http_options(config.http_options, google_controls)})
            return {**parameters, "config": config}

        setattr(model, "get_request_params", google_request_params)
    invoke = model.ainvoke

    async def invoke_once(messages: list[Message], *args: Any, **kwargs: Any) -> Any:
        nonlocal raw_images, moderation_empty
        raw_images = ()
        moderation_empty = False
        if product:
            from .steer_model import steer_request_parameters

            parameters = steer_request_parameters({})
            client_options = {key: parameters[key] for key in ("timeout", "max_retries") if key in parameters}
            if client_options:
                # Timeouts/retries are SDK controls, never provider JSON fields.
                if "timeout" in client_options and hasattr(model, "timeout"):
                    setattr(model, "timeout", client_options["timeout"])
                if hasattr(model, "max_retries") and "max_retries" in client_options:
                    setattr(model, "max_retries", client_options["max_retries"])
                if client_options.get("max_retries") == 0:
                    model.retries = 0
                    model.retry_with_guidance = False
                if google:
                    google_controls.update(client_options)
                    client_params = dict(getattr(model, "client_params", None) or {})
                    client_params["http_options"] = _google_http_options(client_params.get("http_options"), client_options)
                    setattr(model, "client_params", client_params)
                elif completion_client:
                    setattr(model, "request_params", {**(getattr(model, "request_params", None) or {}), **client_options})
                if hasattr(model, "client_params") and hasattr(model, "get_async_client"):
                    setattr(model, "client_params", {**(getattr(model, "client_params", None) or {}), **client_options})
                cached = getattr(model, "async_client", None)
                if cached is not None and hasattr(cached, "with_options"):
                    setattr(model, "async_client", cached.with_options(**client_options))
            if (isinstance(model, OpenAIChat) or completion_client) and "parallel_tool_calls" in parameters:
                setattr(model, "request_params", {
                    **(getattr(model, "request_params", None) or {}),
                    "parallel_tool_calls": parameters["parallel_tool_calls"],
                })

        async def call() -> Any:
            try:
                response = await invoke(messages, *args, **kwargs)
            except Exception as exc:
                if moderation_empty:
                    raise ModerationEmptyChoicesError() from exc
                raise
            if moderation_empty:
                raise ModerationEmptyChoicesError()
            return response

        audit_parameters: dict[str, Any] = {"model": model.id}
        if current_model_audit() is not None:
            audit_parameters["messages"] = [message.model_dump(exclude_none=True) for message in messages]
        response = await capture_model_call(
            call,
            audit_parameters,
            observed_transport=boundary is not None or completion_client,
        )
        if product:
            from .core.native_images import extract_native_images
            from .core.tool_trace import current_tool_trace
            from .native_image_delivery import capture_native_images

            if current_tool_trace() is not None:
                images = raw_images or extract_native_images(response)
                captured = bool(images and capture_native_images(model, images))
                if captured and hasattr(response, "images"):
                    # The preparation buffer owns these bytes. Native model
                    # output never becomes an implicit delivery/replay path.
                    response.images = None
        return response

    async def ainvoke(messages: list[Message], *args: Any, **kwargs: Any) -> Any:
        try:
            if not product:
                return await invoke_once(messages, *args, **kwargs)
            from .inspection_delivery import append_inspected_images
            from .steer_model import invoke_with_steering

            append_inspected_images(messages)
            return await invoke_with_steering(invoke_once, messages, *args, **kwargs)
        except asyncio.CancelledError as cancelled:
            # Only clients created for this model are closed. An injected
            # transport remains its owner's resource, never a global client.
            cached = getattr(model, "async_client", None)
            try:
                try:
                    if cached is not None and hasattr(cached, "close"):
                        await cached.close()
                finally:
                    if boundary is not None:
                        await boundary.aclose()
            finally:
                raise cancelled

    setattr(model, "ainvoke", ainvoke)
    return model


def configure_product_model(model: Model, *, http_client: Any = None) -> Model:
    """Inspect pixels, steering, preparation-only images and request-level audit."""
    return _configure_model(model, product=True, http_client=http_client)


def configure_audited_model(model: Model, *, http_client: Any = None) -> Model:
    """Audit auxiliary calls without acquiring chat steering or media authority."""
    return _configure_model(model, product=False, http_client=http_client)
