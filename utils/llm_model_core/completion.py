"""Bounded, stateless auxiliary calls through the native LLM service.

Strictness is enforced by RunOptions after provider parameters are merged, not
by assuming that use_tools=False also disables Skills or provider tools.
"""

from __future__ import annotations

import asyncio
from copy import deepcopy
from collections.abc import Callable, Mapping, Sequence
from typing import Any

from agno.models.base import Model
from entari_plugin_llm import llm
from entari_plugin_llm.config import ScopedModel
from entari_plugin_llm.runtime import RunOptions
from entari_plugin_llm.response import GenericResponse

from .provider import configure_provider_http, provider_clients_scope
from .messages import normalize_model_messages


async def strict_generate(
    model: ScopedModel,
    *,
    system: str | None = None,
    messages: Sequence[Mapping[str, Any]],
    timeout: float,
    max_tokens: int | None = None,
    parameters: Mapping[str, Any] | None = None,
    configure_model: Callable[[Model], Model] | None = None,
) -> GenericResponse[None]:
    """Return a native response under a total deadline and strict tool isolation."""
    snapshot = deepcopy(model)
    # Output schemas belong to the caller. Inherited chat schemas must not turn
    # a classifier, handoff or vision description into a different output type.
    excluded = {"response_format", "stream", "messages", "n"}
    if max_tokens is not None:
        excluded.update({"max_tokens", "max_completion_tokens"})
    snapshot.extra = {key: value for key, value in snapshot.extra.items() if key not in excluded}
    nested = snapshot.extra.get("request_params")
    if isinstance(nested, dict):
        snapshot.extra["request_params"] = {key: value for key, value in nested.items() if key not in excluded}
    request = dict(parameters or {})
    request.update(timeout=timeout, max_retries=0)
    if max_tokens is not None:
        request["max_tokens"] = max_tokens

    def configure(native: Model) -> Model:
        if configure_model is not None:
            return configure_model(native)
        configure_provider_http(native)
        return native

    runtime = RunOptions(
        model_config=snapshot,
        strict_no_tools=True,
        tools=[],
        executors={},
        skills=[],
        configure_model=configure,
    )
    async with provider_clients_scope():
        async with asyncio.timeout(timeout):
            return await llm.generate(
                normalize_model_messages(messages),
                system=system,
                runtime=runtime,
                use_tools=False,
                ignore_user_prompt=True,
                **request,
            )


async def strict_completion(
    model: ScopedModel,
    *,
    messages: Sequence[Mapping[str, Any]],
    timeout: float,
    max_tokens: int | None = None,
    parameters: Mapping[str, Any] | None = None,
    configure_model: Callable[[Model], Model] | None = None,
) -> str:
    """Extract text without changing the native response's execution contract."""
    response = await strict_generate(
        model,
        messages=messages,
        timeout=timeout,
        max_tokens=max_tokens,
        parameters=parameters,
        configure_model=configure_model,
    )
    return response.content.strip() if isinstance(response.content, str) else ""
