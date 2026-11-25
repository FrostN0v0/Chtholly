"""Bounded, committed activity invalidations; HTTP remains the replay authority."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from collections.abc import Callable
from contextlib import suppress
from urllib.parse import urlsplit

from fastapi import APIRouter, WebSocket, WebSocketDisconnect
from sqlalchemy import event, func, select, true
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session
from entari_plugin_database import get_session

from .models import ChatScope
from .activity_changes import ActivityChange, ActivityChangeState

UPDATES_PATH = "/api/llm-chat/sessions/updates"
_LOGGER = logging.getLogger(__name__)


def _same_origin(socket: WebSocket) -> bool:
    try:
        origins = socket.headers.getlist("origin")
        if len(origins) != 1:
            return False
        origin = urlsplit(origins[0])
        scheme = {"ws": "http", "wss": "https"}.get(socket.url.scheme)
        if (origin.scheme not in {"http", "https"} or not origin.hostname or origin.username
                or origin.password or origin.path not in {"", "/"} or origin.query or origin.fragment):
            return False
        expected_port = socket.url.port or (443 if scheme == "https" else 80)
        actual_port = origin.port or (443 if origin.scheme == "https" else 80)
        return (
            (origin.scheme, origin.hostname.lower(), actual_port)
            == (scheme, socket.url.hostname, expected_port)
            and socket.headers.get("sec-fetch-site", "same-origin") in {"same-origin", "none"}
        )
    except ValueError:
        return False


@dataclass(eq=False, slots=True)
class _Subscription:
    scope_id: int
    scope_ref: str
    epoch: str
    revision: int
    queue: asyncio.Queue[dict[str, object] | int] = field(default_factory=lambda: asyncio.Queue(maxsize=1))

    def offer(self, notice: dict[str, object] | int) -> None:
        if self.queue.full():
            self.queue.get_nowait()
        self.queue.put_nowait(notice)

    def notice(self, kind: str) -> dict[str, object]:
        return {"type": kind, "scope_ref": self.scope_ref, "epoch": self.epoch, "revision": self.revision}


class ActivityStream:
    """One commit listener and one indexed refresh worker shared by all sockets."""

    def __init__(
        self, authenticate: Callable[[WebSocket], bool], *, session_factory=get_session,
        max_connections: int = 128, max_scopes: int = 64, debounce_seconds: float = 0.1,
        refresh_seconds: float = 30.0, auth_seconds: float = 30.0, io_seconds: float = 5.0,
    ) -> None:
        self._authenticate = authenticate
        self._session_factory = session_factory
        self._max_connections, self._max_scopes = max_connections, max_scopes
        self._debounce, self._refresh_seconds = debounce_seconds, refresh_seconds
        self._auth_seconds, self._io_seconds = auth_seconds, io_seconds
        self._clients: set[_Subscription] = set()
        self._connections: set[asyncio.Task] = set()
        self._lock = asyncio.Lock()
        self._wake = asyncio.Event()
        self._worker: asyncio.Task | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._closed = False
        self._listener = self._committed
        event.listen(Session, "after_commit", self._listener)

    def _committed(self, _session: Session) -> None:
        # A SAVEPOINT can also fire this signal. Never publish its session state:
        # the worker reads a separate committed snapshot after coalescing signals.
        if not self._closed and self._loop is not None and not self._loop.is_closed():
            self._loop.call_soon_threadsafe(self._wake.set)

    async def _attach(self, scope_ref: str) -> _Subscription | int:
        async with self._lock:
            if self._closed:
                return 1001
            if len(self._clients) >= self._max_connections:
                return 1013
            async with self._session_factory() as db:
                row = (await db.execute(
                    select(ChatScope.id, ChatScope.scope_ref, ActivityChangeState.epoch, ActivityChangeState.last_id)
                    .select_from(ChatScope).join(ActivityChangeState, true())
                    .where(ChatScope.scope_ref == scope_ref, ActivityChangeState.id == 1)
                )).one_or_none()
            if row is None:
                return 1008
            scope_id, canonical_ref, epoch, revision = row
            if scope_id not in {client.scope_id for client in self._clients}:
                if len({client.scope_id for client in self._clients}) >= self._max_scopes:
                    return 1013
            client = _Subscription(scope_id, canonical_ref, epoch, revision)
            self._clients.add(client)
            # Covers commits between the initial snapshot and registration, even
            # if a signal ran before the first client/worker existed.
            self._wake.set()
            if self._worker is None or self._worker.done():
                self._worker = asyncio.create_task(self._run(), name="llm-chat-activity-stream")
            return client

    async def _refresh(self) -> None:
        async with self._lock:
            if not self._clients or self._closed:
                return
            scope_ids = {client.scope_id for client in self._clients}
            minimum = min(client.revision for client in self._clients)
            async with self._session_factory() as db:
                state = await db.get(ActivityChangeState, 1)
                if state is None:
                    for client in self._clients:
                        client.offer(1013)
                    return
                revision = (
                    select(func.max(ActivityChange.id))
                    .where(ActivityChange.scope_id == ChatScope.id, ActivityChange.id > minimum,
                           ActivityChange.id <= state.last_id)
                    .correlate(ChatScope).scalar_subquery()
                )
                rows = (await db.execute(
                    select(ChatScope.id, ChatScope.scope_ref, revision).where(ChatScope.id.in_(scope_ids))
                )).all()
                epoch, current = state.epoch, state.last_id
            scopes = {scope_id: (ref, changed) for scope_id, ref, changed in rows}
            for client in self._clients:
                scope = scopes.get(client.scope_id)
                if scope is None or scope[0] != client.scope_ref:
                    client.offer(1008)
                elif client.epoch != epoch or client.revision > current:
                    client.epoch, client.revision = epoch, current
                    client.offer(client.notice("changed"))
                elif scope[1] is not None and scope[1] > client.revision:
                    client.revision = scope[1]
                    client.offer(client.notice("changed"))

    async def _run(self) -> None:
        try:
            while self._clients and not self._closed:
                try:
                    await asyncio.wait_for(self._wake.wait(), self._refresh_seconds)
                except TimeoutError:
                    pass
                self._wake.clear()
                await asyncio.sleep(self._debounce)
                await asyncio.wait_for(self._refresh(), self._io_seconds)
        except (SQLAlchemyError, TimeoutError) as exc:
            _LOGGER.warning("Activity subscription refresh failed (%s)", type(exc).__name__)
            for client in self._clients:
                client.offer(1013)
        finally:
            self._worker = None

    async def _send(self, socket: WebSocket, client: _Subscription) -> None:
        while True:
            notice = await client.queue.get()
            if isinstance(notice, int):
                await asyncio.wait_for(socket.close(code=notice), self._io_seconds)
                return
            await asyncio.wait_for(socket.send_json(notice), self._io_seconds)

    async def _receive(self, socket: WebSocket) -> None:
        while True:
            try:
                message = await asyncio.wait_for(socket.receive(), self._auth_seconds)
            except TimeoutError:
                if self._authenticate(socket):
                    continue
                await asyncio.wait_for(socket.close(code=1008), self._io_seconds)
                return
            if message["type"] != "websocket.disconnect":
                await asyncio.wait_for(socket.close(code=1008), self._io_seconds)
            return

    async def handle(self, socket: WebSocket) -> None:
        values = socket.query_params.getlist("scope_ref")
        if (not _same_origin(socket) or set(socket.query_params) != {"scope_ref"} or len(values) != 1
                or not values[0] or len(values[0]) > 200 or values[0] != values[0].strip()
                or any(ord(character) < 32 for character in values[0]) or not self._authenticate(socket)):
            await socket.close(code=1008)
            return
        task = asyncio.current_task()
        assert task is not None
        if self._closed or len(self._connections) >= self._max_connections:
            await socket.close(code=1001 if self._closed else 1013)
            return
        self._connections.add(task)
        self._loop = asyncio.get_running_loop()
        client: _Subscription | None = None
        children: list[asyncio.Task] = []
        try:
            attached = await asyncio.wait_for(self._attach(values[0]), self._io_seconds)
            if isinstance(attached, int):
                await socket.close(code=attached)
                return
            client = attached
            await asyncio.wait_for(socket.accept(), self._io_seconds)
            await asyncio.wait_for(socket.send_json(client.notice("ready")), self._io_seconds)
            children = [asyncio.create_task(self._send(socket, client)), asyncio.create_task(self._receive(socket))]
            done, _ = await asyncio.wait(children, return_when=asyncio.FIRST_COMPLETED)
            for child in done:
                child.result()
        except (WebSocketDisconnect, OSError):
            pass
        except (RuntimeError, SQLAlchemyError, TimeoutError) as exc:
            _LOGGER.warning("Activity subscription closed unexpectedly (%s)", type(exc).__name__)
        finally:
            for child in children:
                child.cancel()
            if children:
                await asyncio.gather(*children, return_exceptions=True)
            if client is not None:
                self._clients.discard(client)
                self._wake.set()
            self._connections.discard(task)
            with suppress(WebSocketDisconnect, OSError, RuntimeError, TimeoutError):
                await asyncio.wait_for(socket.close(code=1001 if self._closed else 1011), self._io_seconds)

    async def aclose(self) -> None:
        if self._closed:
            return
        self._closed = True
        event.remove(Session, "after_commit", self._listener)
        if self._worker is not None:
            self._worker.cancel()
            await asyncio.gather(self._worker, return_exceptions=True)
        for client in self._clients:
            client.offer(1001)
        connections = set(self._connections)
        if connections:
            _, pending = await asyncio.wait(connections, timeout=self._io_seconds)
            for connection in pending:
                connection.cancel()
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)


def create_activity_updates_router(stream: ActivityStream) -> APIRouter:
    router = APIRouter()
    router.add_api_websocket_route(UPDATES_PATH, stream.handle)
    return router
