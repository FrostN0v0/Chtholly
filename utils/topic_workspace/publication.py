"""Host-only publication gateway to one approved loopback port per live job."""

from __future__ import annotations

import asyncio
import re
from dataclasses import dataclass
from secrets import token_hex
from time import monotonic
from collections.abc import Awaitable, Callable
from typing import Any

from aiohttp import web

from .protocol import MAX_HTTP_BYTES, TOKEN, WorkspaceError, decode, encode

_TYPE = re.compile(r"[\w+.-]+/[\w+.-]+(?:;[ -~]{0,160})?\Z", re.ASCII)
_HEADERS = {
    "Cache-Control": "private, no-store", "Referrer-Policy": "no-referrer", "X-Content-Type-Options": "nosniff",
    "Permissions-Policy": "camera=(), microphone=(), geolocation=()",
    "Content-Security-Policy": "default-src 'self' data: blob:; script-src 'self' 'unsafe-inline'; "
                               "style-src 'self' 'unsafe-inline'; object-src 'none'; base-uri 'none'; "
                               "frame-ancestors 'none'; form-action 'self'",
}


@dataclass(frozen=True, slots=True)
class Publication:
    token: str
    job_ref: str
    port: int
    deadline: float


class PublicationGateway:
    def __init__(self, domain: str, ports: list[int]) -> None:
        self.domain = domain
        self.ports = frozenset(ports)
        self.grants: dict[str, Publication] = {}
        self.by_job: dict[str, Publication] = {}
        self.runner: web.AppRunner | None = None
        self.in_flight = 0

    def publish(self, job_ref: str, port: int, ttl: float) -> str:
        if not self.domain or self.runner is None:
            raise WorkspaceError("The separate workspace publication gateway is not configured")
        if port not in self.ports:
            raise WorkspaceError("That TCP port is not authorized for workspace publication")
        if ttl <= 0 or job_ref in self.by_job:
            raise WorkspaceError("This running job already had a publication or is expiring")
        grant = Publication(token_hex(24), job_ref, port, monotonic() + ttl)
        self.by_job[job_ref] = grant
        self.grants[grant.token] = grant
        return f"https://{grant.token}.{self.domain}/"

    def revoke(self, job_ref: str, *, finished: bool = False) -> bool:
        grant = self.by_job.pop(job_ref, None) if finished else self.by_job.get(job_ref)
        return bool(grant is not None and self.grants.pop(grant.token, None) is not None)

    def _live(self, grant: Publication) -> bool:
        return self.grants.get(grant.token) is grant and grant.deadline > monotonic()

    async def dispatch(
        self, request: web.Request,
        send: Callable[[str, dict[str, Any], float], Awaitable[dict[str, Any]]],
    ) -> web.Response:
        token, _, domain = request.host.lower().partition(".")
        if domain != self.domain or not TOKEN.fullmatch(token):
            raise web.HTTPNotFound(headers=_HEADERS)
        grant = self.grants.get(token)
        if grant is None or not self._live(grant):
            raise web.HTTPNotFound(headers=_HEADERS)
        path = request.raw_path
        if (
            request.method not in {"GET", "HEAD", "POST"} or not path.startswith("/") or path.startswith("//")
            or len(path) > 4096 or any(ord(char) < 32 or char == "\\" for char in path)
        ):
            raise web.HTTPBadRequest(headers=_HEADERS)
        if self.in_flight >= 8:
            raise web.HTTPServiceUnavailable(headers=_HEADERS)
        self.in_flight += 1
        try:
            try:
                async with asyncio.timeout(4):
                    body = await request.read() if request.method == "POST" else b""
            except TimeoutError:
                raise web.HTTPRequestTimeout(headers=_HEADERS) from None
            if len(body) > MAX_HTTP_BYTES:
                raise web.HTTPRequestEntityTooLarge(max_size=MAX_HTTP_BYTES, actual_size=len(body), headers=_HEADERS)
            if not self._live(grant):
                raise web.HTTPNotFound(headers=_HEADERS)
            content_type = request.headers.get("Content-Type", "")
            try:
                result = await send(grant.job_ref, {
                    "method": request.method, "port": grant.port, "path": path, "body": encode(body),
                    "content_type": content_type if _TYPE.fullmatch(content_type) else "",
                }, grant.deadline)
                status = result["status"]
                if type(status) is not int or not 200 <= status <= 599:
                    raise ValueError("invalid workspace HTTP status")
                response_body = decode(result["body"], MAX_HTTP_BYTES)
                response_type = result.get("content_type", "")
                headers = dict(_HEADERS)
                if isinstance(response_type, str) and _TYPE.fullmatch(response_type):
                    headers["Content-Type"] = response_type
            except (WorkspaceError, ValueError, KeyError):
                raise web.HTTPBadGateway(headers=_HEADERS) from None
            if not self._live(grant):
                raise web.HTTPNotFound(headers=_HEADERS)
            # Do not relay redirects, cookies, authentication, or application-selected policy headers.
            return web.Response(status=status, body=response_body, headers=headers)
        finally:
            self.in_flight -= 1

    async def open(self, host: str, port: int,
                   send: Callable[[str, dict[str, Any], float], Awaitable[dict[str, Any]]]) -> None:
        app = web.Application(client_max_size=MAX_HTTP_BYTES + 1)

        async def route(request: web.Request) -> web.Response:
            return await self.dispatch(request, send)

        app.router.add_route("*", "/{tail:.*}", route)
        runner = web.AppRunner(app, access_log=None, shutdown_timeout=4)
        await runner.setup()
        try:
            await web.TCPSite(runner, host, port).start()
        except (OSError, RuntimeError):
            await runner.cleanup()
            raise WorkspaceError("The isolated workspace publication listener could not bind") from None
        self.runner = runner

    async def close(self) -> None:
        self.grants.clear()
        self.by_job.clear()
        if self.runner is not None:
            await self.runner.cleanup()
            self.runner = None
