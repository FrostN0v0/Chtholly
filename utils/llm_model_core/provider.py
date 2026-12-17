"""Public, per-model SDK HTTP boundary; never patches a process-wide client."""

from __future__ import annotations

import json
import asyncio
from contextlib import asynccontextmanager
from contextvars import ContextVar
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from typing import Any, Protocol, cast

import httpx
from agno.models.base import Model

RequestObserver = Callable[[dict[str, Any], Callable[[], Awaitable[Any]]], Awaitable[Any]]
ResponseObserver = Callable[[object], None]
_FUNCTION_FIELDS = frozenset({"name", "description", "parameters", "strict"})
_ASTRA = frozenset({"gpt-6.3-astra", "openai/gpt-6.3-astra", "openai:gpt-6.3-astra"})


def requests_fast_tier(name: str | None) -> bool:
    return name in _ASTRA


def _completion_parameters(parameters: dict[str, Any]) -> dict[str, Any]:
    """Set Fast on the resolved model, not the route (which may fall back)."""
    cleaned = sanitize_wire_tools(parameters)
    if not requests_fast_tier(cleaned.get("model")) or cleaned.get("service_tier") == "priority":
        return cleaned
    return {**cleaned, "service_tier": "priority"}


def sanitize_wire_tools(parameters: dict[str, Any]) -> dict[str, Any]:
    """Keep local Function execution/HITL metadata off OpenAI function schemas.

    Other provider declarations and native built-in tools retain their own
    schemas. This is not a generic allow-list for all provider parameters.
    """
    tools = parameters.get("tools")
    if not isinstance(tools, list):
        return parameters
    cleaned = []
    changed = False
    for tool in tools:
        if isinstance(tool, dict) and tool.get("type") == "function" and isinstance(tool.get("function"), dict):
            function = tool["function"]
            if any(key not in _FUNCTION_FIELDS for key in function):
                tool = {**tool, "function": {key: value for key, value in function.items() if key in _FUNCTION_FIELDS}}
                changed = True
        cleaned.append(tool)
    return {**parameters, "tools": cleaned} if changed else parameters


def is_moderation_empty_choices_response(response: object) -> bool:
    """Recognize only an explicit empty-choices moderation envelope."""
    if isinstance(response, Mapping):
        return "moderation" in response and isinstance(response.get("choices"), (list, tuple)) and not response["choices"]
    choices = getattr(response, "choices", None)
    fields_set = getattr(response, "model_fields_set", None)
    present = "moderation" in fields_set if fields_set is not None else hasattr(response, "moderation")
    return present and isinstance(choices, (list, tuple)) and not choices


class ProviderClient(Protocol):
    delegate: Any

    @property
    def is_closed(self) -> bool: ...

    async def aclose(self) -> None: ...

    async def send(self, request: Any, **kwargs: Any) -> Any: ...


async def _send_provider_request(
    request: Any,
    send: Callable[..., Awaitable[Any]],
    observer: RequestObserver | None,
    on_response: ResponseObserver | None,
    **kwargs: Any,
) -> Any:
    try:
        parameters = json.loads(await request.aread())
    except (ValueError, TypeError):
        parameters = None
    if request.method != "POST" or not isinstance(parameters, dict) or not any(
        key in parameters for key in ("messages", "input", "contents")
    ):
        return await send(request, **kwargs)
    cleaned = _completion_parameters(parameters)
    if cleaned is not parameters:
        headers = request.headers.copy()
        headers.pop("content-length", None)
        # Keep the actual SDK's HTTP fork: httpx and httpx2 Request objects
        # are not interchangeable even though their public APIs match.
        request = type(request)(
            request.method, request.url, headers=headers, json=cleaned, extensions=request.extensions
        )

    async def invoke() -> Any:
        response = await send(request, **kwargs)
        if not parameters.get("stream"):
            await response.aread()
            if on_response is not None and response.is_success:
                try:
                    body = response.json()
                except ValueError:
                    body = None
                on_response(body)
        return response

    return await observer(cleaned, invoke) if observer is not None else await invoke()


class ProviderHTTPClient(httpx.AsyncClient):
    """Per-model public send boundary; injected delegates remain caller-owned."""

    def __init__(
        self,
        *,
        delegate: httpx.AsyncClient | None = None,
        observer: RequestObserver | None = None,
        on_response: ResponseObserver | None = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(**kwargs)
        self.delegate = delegate
        self.observer = observer
        self.on_response = on_response

    async def send(self, request: httpx.Request, **kwargs: Any) -> httpx.Response:
        send = self.delegate.send if self.delegate is not None else super().send
        return await _send_provider_request(request, send, self.observer, self.on_response, **kwargs)


def _provider_client(
    expected: type,
    existing: Any,
    observer: RequestObserver | None,
    on_response: ResponseObserver | None,
) -> ProviderClient:
    if existing is not None and not isinstance(existing, expected):
        raise TypeError(
            f"This SDK requires {expected.__module__}.{expected.__qualname__}; "
            "the configured HTTP client cannot be silently replaced"
        )
    if issubclass(expected, httpx.AsyncClient):
        return ProviderHTTPClient(delegate=existing, observer=observer, on_response=on_response)
    # Anthropic 2.6 uses httpx2 and rejects httpx objects. Decorate only this
    # SDK-accepted instance's public method, preserving its request classes.
    client = expected()
    client.delegate = existing
    send = client.send

    async def observed_send(request: Any, **kwargs: Any) -> Any:
        delegate_send = client.delegate.send if client.delegate is not None else send
        return await _send_provider_request(request, delegate_send, observer, on_response, **kwargs)

    client.send = observed_send
    return cast(ProviderClient, client)


class CompletionClientBoundary:
    """Observe an upstream fallback's public raw completion, without replacing it."""

    def __init__(self, client: Any, observer: RequestObserver | None, on_response: ResponseObserver | None):
        self.client = client
        self.observer = observer
        self.on_response = on_response

    def __getattr__(self, name: str) -> Any:
        return getattr(self.client, name)

    async def acompletion(self, **kwargs: Any) -> Any:
        parameters = _completion_parameters(kwargs)

        async def invoke() -> Any:
            response = await self.client.acompletion(**parameters)
            if self.on_response is not None:
                self.on_response(response)
            return response

        return await self.observer(parameters, invoke) if self.observer is not None else await invoke()


def configure_completion_client(
    model: Model, *, observer: RequestObserver | None = None, on_response: ResponseObserver | None = None
) -> bool:
    """Attach to Agno LiteLLM's public client seam, including SDK-missing fallback."""
    if not any(base.__module__.startswith("agno.models.litellm.") for base in type(model).__mro__):
        return False
    client = getattr(model, "get_client")()
    setattr(model, "client", CompletionClientBoundary(client, observer, on_response))
    return True


_OWNED_CLIENTS: ContextVar[list[ProviderClient] | None] = ContextVar("llm_owned_provider_clients", default=None)


@asynccontextmanager
async def provider_clients_scope() -> AsyncIterator[None]:
    """Close this generation's wrappers, never injected/shared delegates."""
    clients: list[ProviderClient] = []
    token = _OWNED_CLIENTS.set(clients)
    failure: BaseException | None = None
    try:
        yield
    except BaseException as exc:
        failure = exc
        raise
    finally:
        _OWNED_CLIENTS.reset(token)
        if clients:
            async def close_all():
                return await asyncio.gather(*(client.aclose() for client in clients), return_exceptions=True)

            closing = asyncio.create_task(close_all())
            try:
                results = await asyncio.shield(closing)
            except asyncio.CancelledError:
                await closing
                raise
            if failure is None:
                for result in results:
                    if isinstance(result, BaseException):
                        raise result


def configure_provider_http(
    model: Model,
    *,
    observer: RequestObserver | None = None,
    on_response: ResponseObserver | None = None,
    http_client: Any = None,
) -> ProviderClient | None:
    """Use the native SDK's public injection fields and accepted HTTP class."""
    if hasattr(model, "http_client"):
        expected: type = httpx.AsyncClient
        if any(base.__module__.startswith("agno.models.anthropic.") for base in type(model).__mro__):
            from agno.utils.models.claude import sdk_http_client_type

            expected = sdk_http_client_type(is_async=True)
        client_params = getattr(model, "client_params", None) or {}
        existing = http_client if http_client is not None else getattr(model, "http_client", None)
        if existing is None:
            existing = client_params.get("http_client")
        boundary = _provider_client(expected, existing, observer, on_response)
        owners = _OWNED_CLIENTS.get()
        if owners is not None:
            owners.append(boundary)
        setattr(model, "http_client", boundary)
        cached = getattr(model, "async_client", None)
        if cached is not None:
            clone = getattr(cached, "with_options", None)
            if clone is None:
                raise TypeError("The configured provider client lacks public with_options(http_client=...)")
            setattr(model, "async_client", clone(http_client=boundary))
        return boundary
    if any(base.__module__.startswith("agno.models.google.") for base in type(model).__mro__):
        if getattr(model, "client", None) is not None:
            raise ValueError("Configure the Gemini HTTP boundary before constructing its SDK client")
        client_params = dict(getattr(model, "client_params", None) or {})
        options = client_params.get("http_options") or {}
        if not isinstance(options, dict):
            options = options.model_dump(exclude_none=True)
        options = dict(options)
        existing = http_client if http_client is not None else options.get("httpx_async_client")
        expected = httpx.AsyncClient
        if existing is not None and not isinstance(existing, httpx.AsyncClient):
            import httpx2

            expected = httpx2.AsyncClient
        boundary = _provider_client(expected, existing, observer, on_response)
        owners = _OWNED_CLIENTS.get()
        if owners is not None:
            owners.append(boundary)
        options["httpx_async_client"] = boundary
        client_params["http_options"] = options
        setattr(model, "client_params", client_params)
        return boundary
    return None
