"""Consumer-observable WebSocket authorization, isolation, and committed invalidations."""

from __future__ import annotations

import json
import asyncio
from pathlib import Path
from contextlib import asynccontextmanager
from urllib.parse import urlencode

import pytest
import pytest_asyncio
from arclet.entari.config import EntariConfig

if not hasattr(EntariConfig, "instance"):
    EntariConfig.instance = EntariConfig.load(Path(__file__).resolve().parents[1] / "entari.full.example.yml")

from fastapi import FastAPI
from sqlalchemy import insert, update
from entari_plugin_database import Base
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from plugins.llm_chat.models import ChatScope
from plugins.llm_chat.activity_stream import UPDATES_PATH, ActivityStream, create_activity_updates_router
from plugins.llm_chat.activity_changes import (
    ActivityChange, ActivityChangeState, initialize_activity_changes, record_activity_change,
)


class SocketClient:
    def __init__(self, app, scope_ref, *, origin="https://console.test", cookie="valid", query=None, block_updates=False):
        self.incoming = asyncio.Queue()
        self.outgoing = asyncio.Queue()
        self.block_updates = block_updates
        self.update_started = asyncio.Event()
        headers = [(b"host", b"console.test")]
        if origin is not None:
            headers.append((b"origin", origin.encode()))
        if cookie:
            headers.append((b"cookie", f"webui_sid={cookie}".encode()))
        scope = {
            "type": "websocket", "asgi": {"version": "3.0"}, "scheme": "wss",
            "path": UPDATES_PATH, "raw_path": UPDATES_PATH.encode(), "root_path": "",
            "query_string": (query if query is not None else urlencode({"scope_ref": scope_ref})).encode(),
            "headers": headers, "client": ("127.0.0.1", 32100), "server": ("console.test", 443),
            "subprotocols": [],
        }
        self.incoming.put_nowait({"type": "websocket.connect"})
        self.task = asyncio.create_task(app(scope, self.incoming.get, self.send))

    async def send(self, message):
        if self.block_updates and message["type"] == "websocket.send" and json.loads(message["text"])["type"] == "changed":
            self.update_started.set()
            await asyncio.Future()
        await self.outgoing.put(message)

    async def event(self):
        return await asyncio.wait_for(self.outgoing.get(), 2)

    async def ready(self):
        assert (await self.event())["type"] == "websocket.accept"
        notice = await self.notice()
        assert notice["type"] == "ready"
        return notice

    async def notice(self):
        message = await self.event()
        assert message["type"] == "websocket.send", message
        notice = json.loads(message["text"])
        assert set(notice) == {"type", "scope_ref", "epoch", "revision"}
        return notice

    async def quiet(self):
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(self.outgoing.get(), 0.04)

    async def close(self):
        if not self.task.done():
            self.incoming.put_nowait({"type": "websocket.disconnect", "code": 1000})
        await asyncio.wait_for(self.task, 2)


@asynccontextmanager
async def connected(app, scope_ref, **kwargs):
    client = SocketClient(app, scope_ref, **kwargs)
    try:
        yield client
    finally:
        await client.close()


@pytest_asyncio.fixture
async def stream_db(tmp_path):
    # Separate physical connections matter: a SAVEPOINT signal must not expose
    # the outer transaction's still-uncommitted rows to the stream reader.
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'activity.db'}")
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    async with factory() as db:
        await initialize_activity_changes(db)
        scopes = [ChatScope(platform="test", account_id="bot", channel_id=channel) for channel in ("one", "two")]
        db.add_all(scopes)
        await db.commit()
    access = {"valid": True}
    stream = ActivityStream(
        lambda socket: access.get(socket.cookies.get("webui_sid"), False), session_factory=factory,
        debounce_seconds=0.005, refresh_seconds=0.08, auth_seconds=0.03, io_seconds=0.5,
    )
    app = FastAPI()
    app.include_router(create_activity_updates_router(stream))
    try:
        yield factory, scopes, stream, app, access, engine
    finally:
        await stream.aclose()
        await engine.dispose()


async def change(factory, scope, ref="private-message-ref", *, commit=True):
    async with factory() as db:
        revision = await record_activity_change(
            db, scope_id=scope.id, session_id=None, kind="message", ref=ref,
        )
        if commit:
            await db.commit()
        else:
            await db.rollback()
        return revision


@pytest.mark.asyncio
@pytest.mark.parametrize("origin", [None, "null", "https://other.test", "http://console.test", "https://console.test:444"])
async def test_origin_is_required_even_with_a_valid_session(stream_db, origin):
    _, scopes, _, app, _, _ = stream_db
    async with connected(app, scopes[0].scope_ref, origin=origin) as client:
        assert await client.event() == {"type": "websocket.close", "code": 1008, "reason": ""}


@pytest.mark.asyncio
@pytest.mark.parametrize("cookie", ["", "invalid"])
async def test_session_is_required_before_accepting(stream_db, cookie):
    _, scopes, _, app, _, _ = stream_db
    async with connected(app, scopes[0].scope_ref, cookie=cookie) as client:
        assert (await client.event())["code"] == 1008


@pytest.mark.asyncio
@pytest.mark.parametrize("query", [
    "scope_ref=unknown", "scope_ref=", "scope_ref=one&scope_ref=two", "scope_ref=one&token=secret",
    "scope_ref=%20scope%20", "scope_ref=%00", "scope_ref=" + "x" * 201,
])
async def test_only_one_known_scope_and_no_credential_query_is_accepted(stream_db, query):
    _, scopes, _, app, _, _ = stream_db
    async with connected(app, scopes[0].scope_ref, query=query) as client:
        assert (await client.event())["code"] == 1008


@pytest.mark.asyncio
async def test_committed_invalidations_are_scoped_and_contain_no_raw_rows(stream_db):
    factory, scopes, _, app, _, _ = stream_db
    async with connected(app, scopes[0].scope_ref) as first, connected(app, scopes[1].scope_ref) as second:
        before = await first.ready()
        await second.ready()
        revision = await change(factory, scopes[0])
        assert await first.notice() == {
            "type": "changed", "scope_ref": scopes[0].scope_ref,
            "epoch": before["epoch"], "revision": revision,
        }
        await second.quiet()
        await change(factory, scopes[0], commit=False)
        await first.quiet()
        await second.quiet()


@pytest.mark.asyncio
async def test_savepoint_release_does_not_publish_before_outer_commit(stream_db):
    factory, scopes, _, app, _, _ = stream_db
    async with connected(app, scopes[0].scope_ref) as client:
        await client.ready()
        async with factory() as db:
            # Force a real outer write transaction before SQLite's SAVEPOINT.
            await db.execute(update(ActivityChangeState).values(last_id=ActivityChangeState.last_id))
            async with db.begin_nested():
                revision = await record_activity_change(
                    db, scope_id=scopes[0].id, session_id=None, kind="message", ref="nested-private",
                )
            await client.quiet()
            await db.commit()
        assert (await client.notice())["revision"] == revision
        async with factory() as db:
            await db.execute(update(ActivityChangeState).values(last_id=ActivityChangeState.last_id))
            async with db.begin_nested():
                await record_activity_change(db, scope_id=scopes[0].id, session_id=None, kind="message", ref="rollback")
            await db.rollback()
        await client.quiet()


@pytest.mark.asyncio
async def test_one_transaction_is_coalesced_and_ready_on_reconnect_recovers_cursor_gap(stream_db):
    factory, scopes, _, app, _, _ = stream_db
    async with connected(app, scopes[0].scope_ref) as client:
        before = await client.ready()
        async with factory() as db:
            for index in range(100):
                revision = await record_activity_change(
                    db, scope_id=scopes[0].id, session_id=None, kind="message", ref=f"private-{index}",
                )
            await db.commit()
        assert (await client.notice())["revision"] == revision
        await client.quiet()
    missed = await change(factory, scopes[0])
    async with connected(app, scopes[0].scope_ref) as replacement:
        ready = await replacement.ready()
        assert ready["revision"] == missed > before["revision"]
        assert ready["epoch"] == before["epoch"]


@pytest.mark.asyncio
async def test_shared_fallback_detects_commits_without_session_signals_and_epoch_reset(stream_db):
    _, scopes, _, app, _, engine = stream_db
    async with connected(app, scopes[0].scope_ref) as client:
        before = await client.ready()
        async with engine.begin() as connection:
            await connection.execute(insert(ActivityChange).values(
                id=1, scope_id=scopes[0].id, session_id=None, kind="message", ref="external-private", deleted=False,
            ))
            await connection.execute(update(ActivityChangeState).values(last_id=1))
        assert (await client.notice())["revision"] == 1
        async with engine.begin() as connection:
            await connection.execute(update(ActivityChangeState).values(epoch="new-durable-epoch", last_id=0))
        notice = await client.notice()
        assert notice["epoch"] != before["epoch"]
        assert notice["revision"] == 0


@pytest.mark.asyncio
async def test_expired_auth_and_inbound_data_close_connections(stream_db):
    _, scopes, _, app, access, _ = stream_db
    async with connected(app, scopes[0].scope_ref) as client:
        await client.ready()
        access["valid"] = False
        assert (await client.event())["code"] == 1008
    access["valid"] = True
    async with connected(app, scopes[0].scope_ref) as client:
        await client.ready()
        client.incoming.put_nowait({"type": "websocket.receive", "text": "not-a-command-channel"})
        assert (await client.event())["code"] == 1008


@pytest.mark.asyncio
async def test_scope_deletion_and_plugin_disposal_close_owned_connections(stream_db):
    factory, scopes, stream, app, _, _ = stream_db
    async with connected(app, scopes[0].scope_ref) as deleted:
        await deleted.ready()
        async with factory() as db:
            native = await db.get(ChatScope, scopes[0].id)
            await db.delete(native)
            await db.commit()
        assert (await deleted.event())["code"] == 1008
    async with connected(app, scopes[1].scope_ref) as unloading:
        await unloading.ready()
        await stream.aclose()
        assert (await unloading.event())["code"] == 1001
        assert unloading.task.done()
    async with connected(app, scopes[1].scope_ref) as rejected:
        assert (await rejected.event())["code"] == 1001
    # Removing this instance's listener must be idempotent and must not break
    # future database commits or a replacement transport instance.
    await stream.aclose()
    await change(factory, scopes[1])


@pytest.mark.asyncio
async def test_subscription_limits_are_service_wide_and_release_on_disconnect(stream_db):
    factory, scopes, _, _, _, _ = stream_db
    stream = ActivityStream(lambda socket: True, session_factory=factory, max_connections=2, max_scopes=1)
    app = FastAPI()
    app.include_router(create_activity_updates_router(stream))
    try:
        async with connected(app, scopes[0].scope_ref) as first:
            await first.ready()
            async with connected(app, scopes[1].scope_ref) as second:
                assert (await second.event())["code"] == 1013
            async with connected(app, scopes[0].scope_ref) as second:
                await second.ready()
                async with connected(app, scopes[0].scope_ref) as excess:
                    assert (await excess.event())["code"] == 1013
        async with connected(app, scopes[1].scope_ref) as replacement:
            await replacement.ready()
    finally:
        await stream.aclose()


@pytest.mark.asyncio
async def test_commit_between_snapshot_and_registration_is_caught_up(stream_db):
    factory, scopes, _, _, _, _ = stream_db
    armed = True

    @asynccontextmanager
    async def racing_factory():
        nonlocal armed
        async with factory() as db:
            yield db
        if armed:
            armed = False
            await change(factory, scopes[0], "snapshot-registration-gap")

    stream = ActivityStream(lambda socket: True, session_factory=racing_factory, debounce_seconds=0.005)
    app = FastAPI()
    app.include_router(create_activity_updates_router(stream))
    try:
        async with connected(app, scopes[0].scope_ref) as client:
            initial = await client.ready()
            changed = await client.notice()
            assert changed["revision"] > initial["revision"]
            assert changed["epoch"] == initial["epoch"]
    finally:
        await stream.aclose()


@pytest.mark.asyncio
async def test_slow_transport_is_closed_without_holding_other_clients(stream_db):
    factory, scopes, _, app, _, _ = stream_db
    async with connected(app, scopes[0].scope_ref, block_updates=True) as slow:
        await slow.ready()
        async with connected(app, scopes[0].scope_ref) as healthy:
            await healthy.ready()
            first = await change(factory, scopes[0], "first")
            await asyncio.wait_for(slow.update_started.wait(), 2)
            assert (await healthy.notice())["revision"] == first
            latest = await change(factory, scopes[0], "latest")
            assert (await healthy.notice())["revision"] == latest
            assert (await slow.event())["code"] == 1011
            await asyncio.wait_for(slow.task, 2)


NATIVE_STREAM_SCENARIO = r'''import asyncio
from importlib import import_module
from urllib.parse import urlencode

import httpx

from arclet.entari import Entari
from creart import it
from launart import Launart
from arclet.letoderea.utils import set_event_loop
from arclet.entari.plugin import find_plugin

async def scenario(app):
    from entari_plugin_server import get_asgi
    from entari_plugin_database import get_session
    from entari_plugin_webui.api.deps import get_session_store
    from entari_plugin_webui.core.security import set_local_mode
    from entari_plugin_webui.core.extension import get_all_menus, get_all_pages

    await import_module("llm_chat.agent_runtime").initialize_agent_store()
    models = import_module("llm_chat.models")
    async with get_session() as db:
        native = models.ChatScope(platform="test", account_id="bot", channel_id="transport-auth")
        db.add(native)
        await db.commit()
        scope_ref = native.scope_ref
    tasks = []

    async def connect(cookie="", origin="https://localhost"):
        incoming, outgoing = asyncio.Queue(), asyncio.Queue()
        headers = [(b"host", b"localhost"), (b"origin", origin.encode())]
        if cookie:
            headers.append((b"cookie", f"webui_sid={cookie}".encode()))
        scope = {
            "type": "websocket", "asgi": {"version": "3.0"}, "scheme": "wss",
            "path": "/api/llm-chat/sessions/updates", "root_path": "",
            "query_string": urlencode({"scope_ref": scope_ref}).encode(),
            "headers": headers, "client": ("127.0.0.1", 12345), "server": ("localhost", 443),
            "subprotocols": [],
        }
        incoming.put_nowait({"type": "websocket.connect"})
        task = asyncio.create_task(get_asgi()(scope, incoming.get, outgoing.put))
        tasks.append(task)
        return incoming, outgoing, task

    try:
        store = get_session_store()
        cookie = store.create(ip="isolated activity stream probe")
        set_local_mode(False)
        for invalid in ("", "not-a-session"):
            _, output, task = await connect(invalid)
            assert (await asyncio.wait_for(output.get(), 3))["code"] == 1008
            await task
        _, output, task = await connect(cookie, "https://foreign.invalid")
        assert (await asyncio.wait_for(output.get(), 3))["code"] == 1008
        await task
        for local in (False, True):
            set_local_mode(local)
            input, output, task = await connect("" if local else cookie)
            assert (await asyncio.wait_for(output.get(), 3))["type"] == "websocket.accept"
            message = await asyncio.wait_for(output.get(), 3)
            assert message["type"] == "websocket.send"
            import json
            notice = json.loads(message["text"])
            assert notice["type"] == "ready" and notice["scope_ref"] == scope_ref
            assert set(notice) == {"type", "scope_ref", "epoch", "revision"}
            input.put_nowait({"type": "websocket.disconnect", "code": 1000})
            await task
        set_local_mode(False)
        store.destroy(cookie)
        _, output, task = await connect(cookie)
        assert (await asyncio.wait_for(output.get(), 3))["code"] == 1008
        await task
        set_local_mode(True)
        _, output, task = await connect()
        assert (await asyncio.wait_for(output.get(), 3))["type"] == "websocket.accept"
        assert (await asyncio.wait_for(output.get(), 3))["type"] == "websocket.send"
        owner = find_plugin("llm_chat")
        assert owner is not None
        transport = httpx.ASGITransport(app=get_asgi())
        async with httpx.AsyncClient(transport=transport, base_url="https://localhost") as client:
            for path in ("/api/llm-chat/sessions/page", "/api/llm-chat/sessions/scopes"):
                assert (await client.get(path)).status_code == 200
            if disposes := owner.dispose():
                await asyncio.gather(*disposes)
            assert (await asyncio.wait_for(output.get(), 3))["code"] == 1001
            await asyncio.wait_for(task, 3)
            assert find_plugin("llm_chat") is None
            assert find_plugin("llm_chat.agent_webui") is None
            assert "/extension/llm-chat-sessions" not in {row["path"] for row in get_all_menus()}
            assert "llm-chat-sessions" not in {row["key"] for row in get_all_pages()}
            for path in ("/api/llm-chat/sessions/page", "/api/llm-chat/sessions/scopes"):
                assert (await client.get(path)).status_code == 404
            assert (await client.get("/api/llm-chat/memes/page")).status_code == 404
        assert not any(
            getattr(route, "path", None) == "/api/llm-chat/sessions/updates"
            for route in get_asgi().routes
        )
        _, output, task = await connect()
        assert (await asyncio.wait_for(output.get(), 3))["type"] == "websocket.close"
        await asyncio.wait_for(task, 3)
    finally:
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
'''


def test_registered_stream_reuses_native_session_local_auth_and_unload(tmp_path):
    from test_webui_native_lifecycle import (
        NATIVE_RUNNER, test_native_webui_preserves_root_configuration_and_atomic_reload,
    )

    test_native_webui_preserves_root_configuration_and_atomic_reload(
        tmp_path, NATIVE_STREAM_SCENARIO + NATIVE_RUNNER, True,
    )
