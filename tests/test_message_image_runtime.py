"""Native journal/cache integration and cancellation boundaries for admin pixels."""

from __future__ import annotations

from types import SimpleNamespace
import base64
import asyncio
from pathlib import Path

import httpx
import pytest
from fastapi import FastAPI, Request, HTTPException
from sqlalchemy import func, select, update
from arclet.entari.config import EntariConfig

if not hasattr(EntariConfig, "instance"):
    EntariConfig.instance = EntariConfig.load(Path(__file__).resolve().parents[1] / "entari.full.example.yml")

from entari_plugin_database import Base
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from plugins.llm_chat import agent_admin, session_manager
from plugins.llm_chat.config import LLMChatConfig
from plugins.llm_chat.models import AgentTurn, ChatScope
from plugins.llm_chat.agent_admin import AgentAdminService
from plugins.llm_chat.agent_webui_api import create_agent_sessions_router
from plugins.llm_chat.activity_changes import ActivityScope
from plugins.llm_chat.conversation_journal import store as journal
from plugins.llm_chat.message_images.cache import MessageImageCache
from plugins.llm_chat.message_images.models import MessageImageCacheEntry
from plugins.llm_chat.message_images.runtime import MessageImageReader
from plugins.llm_chat.conversation_journal.models import JournalMessage, JournalMessageVersion

PNG = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+aN0kAAAAASUVORK5CYII=")
PREFIX = "/api/llm-chat/sessions"


async def no_work_image(_source):
    return None


@pytest.fixture
async def image_db(tmp_path, monkeypatch):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'images.db'}")
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    await journal.initialize_journal_store(session_factory=factory)
    async with factory() as db, db.begin():
        db.add(ChatScope(id=1, scope_ref="scope_one", platform="test", account_id="bot", channel_id="room"))
        db.add(ChatScope(id=2, scope_ref="scope_two", platform="test", account_id="other", channel_id="room"))
        db.add(
            JournalMessage(
                id=1,
                scope_id=1,
                message_ref="message_one",
                native_message_id="native",
                direction="incoming",
                speaker_id="alice",
                version=1,
            )
        )
        db.add(JournalMessageVersion(message_id=1, version=1, fingerprint="source-fingerprint", image_count=2))
    monkeypatch.setattr(agent_admin, "get_session", factory)
    monkeypatch.setattr(session_manager, "get_session", factory)
    try:
        yield SimpleNamespace(factory=factory, root=tmp_path / "image-cache")
    finally:
        await engine.dispose()


def reader(database, fetcher):
    return MessageImageReader(
        session_factory=database.factory,
        cache=MessageImageCache(session_factory=database.factory, root=database.root),
        fetcher=fetcher,
        legacy_loader=no_work_image,
    )


@pytest.mark.asyncio
async def test_metadata_and_cached_pixels_do_not_create_model_turns_or_require_model_selection(image_db):
    calls = []

    async def fetch(source):
        calls.append(source.index)
        return PNG, "image/png"

    source = ActivityScope(1, "scope_one")
    detail = await journal.message_detail(source, "message_one", session_factory=image_db.factory)
    assert detail["message"]["images"] == [{"index": 0, "loadable": True}, {"index": 1, "loadable": True}]
    assert not image_db.root.exists()
    first = reader(image_db, fetch)
    try:
        assert await first.read(1, "message_one", 1, 1) == (PNG, "image/png")
    finally:
        await first.aclose()
    second = reader(image_db, fetch)
    try:
        assert await second.read(1, "message_one", 1, 1) == (PNG, "image/png")
        assert calls == [1]
        assert await second.read(2, "message_one", 1, 1) is None
        assert await second.read(1, "message_one", 2, 1) is None
        assert await second.read(1, "message_one", 1, 2) is None
        assert calls == [1]
        async with image_db.factory() as db:
            assert await db.scalar(select(func.count()).select_from(AgentTurn)) == 0
    finally:
        await second.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["no_save", "deleted", "version"])
async def test_source_changes_during_download_never_escape_or_remain_cached(image_db, change):
    started, release = asyncio.Event(), asyncio.Event()

    async def fetch(_source):
        started.set()
        await release.wait()
        return PNG, "image/png"

    service = reader(image_db, fetch)
    task = asyncio.create_task(service.read(1, "message_one", 0, 1))
    await asyncio.wait_for(started.wait(), 5)
    try:
        async with image_db.factory() as db, db.begin():
            if change == "version":
                await db.execute(update(JournalMessage).where(JournalMessage.id == 1).values(version=2))
                db.add(JournalMessageVersion(message_id=1, version=2, fingerprint="changed", image_count=2))
            else:
                await db.execute(
                    update(JournalMessageVersion).where(JournalMessageVersion.message_id == 1).values(**{change: True})
                )
        release.set()
        assert await task is None
        async with image_db.factory() as db:
            assert await db.scalar(select(func.count()).select_from(MessageImageCacheEntry)) == 0
    finally:
        release.set()
        await service.aclose()


@pytest.mark.asyncio
async def test_single_flight_survives_one_reader_cancellation_and_unload_stops_remaining_work(image_db):
    started, release, cancelled = asyncio.Event(), asyncio.Event(), asyncio.Event()
    calls = 0

    async def fetch(_source):
        nonlocal calls
        calls += 1
        started.set()
        try:
            await release.wait()
        except asyncio.CancelledError:
            cancelled.set()
            raise
        return PNG, "image/png"

    service = reader(image_db, fetch)
    tasks = [asyncio.create_task(service.read(1, "message_one", 0, 1)) for _ in range(2)]
    try:
        await asyncio.wait_for(started.wait(), 5)

        async def joined():
            while not any(flight.readers == 2 for flight in service._flights.values()):
                await asyncio.sleep(0)

        await asyncio.wait_for(joined(), 5)
        tasks[0].cancel()
        with pytest.raises(asyncio.CancelledError):
            await tasks[0]
        assert not cancelled.is_set()
        release.set()
        assert await tasks[1] == (PNG, "image/png")
        assert calls == 1
        release.clear()
        started.clear()
        other = asyncio.create_task(service.read(1, "message_one", 1, 1))
        await asyncio.wait_for(started.wait(), 5)
        await service.aclose()
        with pytest.raises(asyncio.CancelledError):
            await other
        assert cancelled.is_set()
        assert await service.read(1, "message_one", 1, 1) is None
        assert calls == 2
    finally:
        release.set()
        await service.aclose()
        await asyncio.gather(*tasks, return_exceptions=True)


@pytest.mark.asyncio
async def test_native_image_route_requires_auth_revision_and_rechecks_cached_no_save(image_db):
    calls = []

    async def fetch(source):
        calls.append(source.index)
        return PNG, "image/png"

    images = reader(image_db, fetch)
    service = AgentAdminService(LLMChatConfig(), [], message_images=images)

    async def authenticated(request: Request):
        if request.headers.get("x-admin") != "fixture":
            raise HTTPException(status_code=401)

    app = FastAPI()
    app.include_router(
        create_agent_sessions_router(
            service, asset_dir=Path("plugins/llm_chat/webui_sessions"), auth_dependency=authenticated
        )
    )
    path = f"{PREFIX}/scopes/scope_one/messages/message_one/images/0"
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            assert (await client.get(path + "?revision=1")).status_code == 401
            client.headers["x-admin"] = "fixture"
            assert (await client.get(path)).status_code == 422
            assert (await client.get(path + "?revision=2")).status_code == 404
            response = await client.get(path + "?revision=1")
            assert response.content == PNG
            assert response.headers["content-type"] == "image/png"
            assert response.headers["cache-control"] == "private, no-store"
            assert response.headers["x-content-type-options"] == "nosniff"
            async with image_db.factory() as db, db.begin():
                await db.execute(
                    update(JournalMessageVersion).where(JournalMessageVersion.message_id == 1).values(no_save=True)
                )
            assert (await client.get(path + "?revision=1")).status_code == 404
            assert calls == [0]
            async with image_db.factory() as db:
                assert await db.scalar(select(func.count()).select_from(MessageImageCacheEntry)) == 0
    finally:
        await service.aclose()
