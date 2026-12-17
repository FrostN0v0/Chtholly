"""Offline HTTP seam for probes using the real Agno and OpenAI SDK stack.

Only the SDK client's public http_client is injected. Requests are decoded after
SDK serialization; no Agent, model response parser or tool runner is replaced.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path
import inspect
import json
from contextlib import asynccontextmanager
from typing import Any, Callable
from unittest.mock import patch

import httpx
from openai import AsyncOpenAI


def probe_environment(root: Path, directory: Path) -> dict[str, str]:
    """Whitelist OS essentials and isolate native LocalData from the real account."""
    if any((directory / name).exists() for name in (".env", ".env.local")):
        raise ValueError("Probe directory must not contain environment credential files")
    environment = {
        key: value for key, value in os.environ.items()
        if key.upper() in {"SYSTEMROOT", "WINDIR", "PATH", "PATHEXT", "COMSPEC", "TEMP", "TMP"}
    }
    # Probes use an empty home. Keep the preinstalled browser binaries separate
    # from the disposable browser profile rather than downloading them again.
    browser_cache = os.environ.get("PLAYWRIGHT_BROWSERS_PATH")
    if browser_cache:
        environment["PLAYWRIGHT_BROWSERS_PATH"] = browser_cache
    elif sys.platform == "win32" and os.environ.get("LOCALAPPDATA"):
        installed = Path(os.environ["LOCALAPPDATA"]) / "ms-playwright"
        if installed.is_dir():
            environment["PLAYWRIGHT_BROWSERS_PATH"] = str(installed)
    environment.update(
        PYTHONPATH=str(root), PYTHONDONTWRITEBYTECODE="1", PYTHONUTF8="1",
        LITELLM_LOCAL_MODEL_COST_MAP="True",
        AGNO_TELEMETRY="false",
        HOME=str(directory), USERPROFILE=str(directory),
        APPDATA=str(directory / "roaming"), LOCALAPPDATA=str(directory / "local"),
        XDG_DATA_HOME=str(directory / "data"), XDG_CACHE_HOME=str(directory / "cache"),
    )
    return environment


class WireRequests(list[dict[str, Any]]):
    """Serialized bodies plus separately observed SDK constructor controls."""

    def __init__(self):
        super().__init__()
        self.client_options: list[dict[str, Any]] = []


class OpenAIWireTransport:
    def __init__(self, respond: Callable[..., Any]):
        self.respond = respond
        self.requests = WireRequests()
        self.client_options = self.requests.client_options
        self.clients: list[AsyncOpenAI] = []
        self.transports: list[httpx.AsyncClient] = []

    async def handle(self, request: httpx.Request) -> httpx.Response:
        assert request.method == "POST", request.method
        assert request.url.path.endswith("/chat/completions"), request.url
        payload = json.loads(await request.aread())
        self.requests.append(payload)
        result = self.respond(**payload)
        if inspect.isawaitable(result):
            result = await result
        if isinstance(result, httpx.Response):
            return result
        if hasattr(result, "model_dump"):
            result = result.model_dump(mode="json", exclude_none=True)
        assert isinstance(result, dict), type(result)
        result.setdefault("id", f"chatcmpl-native-probe-{len(self.requests)}")
        result.setdefault("object", "chat.completion")
        result.setdefault("created", 0)
        return httpx.Response(200, json=result)

    def client(self, **options: Any) -> AsyncOpenAI:
        self.client_options.append(dict(options))
        transport = httpx.AsyncClient(transport=httpx.MockTransport(self.handle), trust_env=False)
        self.transports.append(transport)
        observer = options.get("http_client")
        if observer is not None:
            assert hasattr(observer, "delegate"), "Preserve the instance-bound provider observer"
            observer.delegate = transport
        else:
            options["http_client"] = transport
        client = AsyncOpenAI(**options)
        self.clients.append(client)
        return client

    async def close(self) -> None:
        for client in self.clients:
            await client.close()
        for transport in self.transports:
            await transport.aclose()


@asynccontextmanager
async def openai_wire_transport(respond: Callable[..., Any]):
    wire = OpenAIWireTransport(respond)
    # Agno exposes this SDK constructor and its public http_client argument.
    # Keep the SDK and its request/response validation fully active.
    with patch("agno.models.openai.chat.AsyncOpenAIClient", wire.client):
        try:
            yield wire
        finally:
            await wire.close()


def registered_tool(name: str):
    """Resolve a tool by its declared name without assuming registry key shape."""
    from entari_plugin_llm.tools import available_functions

    matches = [entry for entry in available_functions.values() if entry.function.name == name]
    assert len(matches) == 1, (name, len(matches))
    return matches[0]
