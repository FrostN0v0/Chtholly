"""Opt-in natural replies, archived policy migration, and bounded continuation."""
from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest
from satori import ChannelType
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from native_chat_helpers import NOW, config, install_provider, response, scope, set_policy
from entari_plugin_database import Base
from plugins.llm_chat import ambient
from plugins.llm_chat.models import ChatScope, MigrationState
from plugins.llm_chat.participant_exchange_models import ParticipantExchange
from plugins.llm_chat.participant_exchanges import begin_exchange, can_follow, settle_exchange
from plugins.llm_chat.product_migration import initialize_product_store
from plugins.llm_chat.scope_policy_store import ScopePolicySnapshot, ensure_scope_policy, load_scope_policy

pytest_plugins = ["native_chat_helpers"]
pytestmark = pytest.mark.asyncio
_POLICY = ScopePolicySnapshot(1, "ambient", 1, "alpha")


async def test_ambient_selects_current_public_text_only_and_controls_repeated_joins(native_transport, monkeypatch):
    requests = install_provider(monkeypatch, [response("join"), response("join"), response("join")])
    moment = 0.0
    monkeypatch.setattr(ambient, "monotonic", lambda: moment)
    settings = config()

    def source(message, content="大家觉得今晚看月亮怎么样？", channel="ambient-repeat", **kwargs):
        return native_transport.session(channel=channel, message=message, content=content, **kwargs)

    assert not await ambient.should_join(source("directed"), settings, ScopePolicySnapshot(1, "directed", 1, "alpha"))
    assert not await ambient.should_join(source("followup"), settings, ScopePolicySnapshot(1, "followup", 1, "alpha"))
    assert not await ambient.should_join(source("private", channel_type=ChannelType.DIRECT), settings, _POLICY)
    assert not await ambient.should_join(source("bot", user="companion-bot"), settings, _POLICY)
    assert not await ambient.should_join(source("mention", '<at id="other"/>大家怎么看？'), settings, _POLICY)
    assert not await ambient.should_join(source("quote", '<quote id="other"/>大家怎么看？'), settings, _POLICY)
    assert len(requests) == 0

    assert await ambient.should_join(source("moon"), settings, _POLICY)
    assert not await ambient.should_join(source("new-while-cooling", "有人想聊怎么调相机吗？"), settings, _POLICY)
    assert await ambient.should_join(source("other-channel", channel="ambient-neighbor"), settings, _POLICY)
    moment += 60
    assert not await ambient.should_join(source("moon", "有人想聊怎么调相机吗？"), settings, _POLICY)
    assert not await ambient.should_join(source("repeated", "大家觉得今晚看月亮怎么样?"), settings, _POLICY)
    assert not await ambient.should_join(source("reworded", "大家觉得今晚看月亮怎么样呀？"), settings, _POLICY)
    assert await ambient.should_join(source("new-topic", "有人想聊怎么调相机吗？"), settings, _POLICY)
    assert len(requests) == 3 and not any(request.get("tools") for request in requests)
    assert not native_transport.network.wire


async def test_ambient_serializes_concurrent_candidates_but_cancelled_decision_does_not_claim(native_transport, monkeypatch):
    entered = asyncio.Event()

    async def block(_payload):
        entered.set()
        await asyncio.Future()

    requests = install_provider(monkeypatch, [block, response("join")])
    first = native_transport.session(channel="ambient-concurrent", message="first", content="大家想试试这个办法吗？")
    second = native_transport.session(channel="ambient-concurrent", message="second", content="有人了解这些画的出处吗？")
    settings = config()
    running = asyncio.create_task(ambient.should_join(first, settings, _POLICY))
    try:
        async with asyncio.timeout(2):
            await entered.wait()
        assert not await ambient.should_join(second, settings, _POLICY)
    finally:
        running.cancel()
        await asyncio.gather(running, return_exceptions=True)
    assert running.cancelled()
    assert await ambient.should_join(second, settings, _POLICY)
    assert len(requests) == 2


async def test_ambient_uses_only_bounded_readable_history_and_requires_an_exact_decision(native_transport, monkeypatch):
    async def read_history(_session, *, limit, before_message_id=""):
        if before_message_id == "unknown":
            raise ValueError("Unknown message anchor")
        if before_message_id != "known":
            pytest.fail("An unanchored history read would see later messages")
        return [
            {"minutes_ago": 20, "content": "too old"},
            {"minutes_ago": 1, "content": "earlier note https://example.net/private", "participant_ref": "member-capability"},
        ][:limit], ""

    monkeypatch.setattr(ambient, "get_channel_perception", lambda: SimpleNamespace(recent_messages=read_history))
    requests = install_provider(monkeypatch, [response("join, but only after doing something else"), response("skip")])
    settings = config(context={"channel": {"enabled": True}})
    for native_id in ("known", "unknown"):
        source = native_transport.session(channel="ambient-history", message=native_id, content="大家知道这周有什么活动吗？")
        assert not await ambient.should_join(source, settings, _POLICY)
    known, unknown = (json.loads(request["messages"][-1]["content"]) for request in requests)
    assert known["earlier_group_context"] == [{"speaker": "member 1", "text": "earlier note [link redacted]"}]
    assert unknown["earlier_group_context"] == []
    assert not native_transport.network.wire


async def test_ambient_followup_is_member_local_and_expires_without_a_new_reply(chat_db):
    native = await scope(chat_db, channel="ambient-followup")
    policy = await set_policy(native.id, "ambient")
    claim = await begin_exchange(policy, "alice", 10, session_factory=chat_db.factory)
    await settle_exchange(claim, status="completed", confirmed=1, attempts=1, session_factory=chat_db.factory)
    async with chat_db.factory() as db, db.begin():
        assert await can_follow(db, native.id, "alice", policy)
        assert not await can_follow(db, native.id, "bob", policy)
        row = await db.get(ParticipantExchange, (native.id, "alice"))
        row.updated_at = datetime.utcnow() - timedelta(minutes=6)
        assert not await can_follow(db, native.id, "alice", policy, idle_minutes=360)


async def test_v2_directed_choice_wins_over_archived_ambient_and_new_opt_in_survives_restart(tmp_path):
    url = f"sqlite+aiosqlite:///{tmp_path / 'scope-policy.db'}"
    engine = create_async_engine(url)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
            await connection.execute(text(
                "CREATE TABLE chat_scope_policies (scope_id INTEGER PRIMARY KEY, participation TEXT, "
                "revision INTEGER, persona_key TEXT, updated_at DATETIME)"
            ))
            await connection.execute(text(
                "CREATE TABLE chat_scope_policies_v2 (scope_id INTEGER PRIMARY KEY, "
                "participation TEXT CHECK (participation IN ('directed','followup')), revision INTEGER, "
                "persona_key TEXT, updated_at DATETIME)"
            ))
        async with factory() as db, db.begin():
            directed = ChatScope(platform="onebot", account_id="bot", channel_id="existing-directed")
            not_yet_configured = ChatScope(platform="onebot", account_id="bot", channel_id="after-v2")
            db.add_all([directed, not_yet_configured])
            await db.flush()
            db.add_all([
                MigrationState(key="product_domains_v2", status="completed"),
                MigrationState(key="scope_policy_v2", status="completed", details_json=json.dumps({
                    "last_legacy_scope_id": directed.id,
                })),
            ])
            for table, mode, revision in (("chat_scope_policies", "ambient", 3), ("chat_scope_policies_v2", "directed", 4)):
                await db.execute(text(f"INSERT INTO {table} VALUES (:id, :mode, :revision, 'alpha', :now)"), {
                    "id": directed.id, "mode": mode, "revision": revision, "now": NOW.replace(tzinfo=None),
                })
        await initialize_product_store("alpha", session_factory=factory, now=NOW)
        async with factory() as db, db.begin():
            assert await ensure_scope_policy(db, directed, "alpha", default_mode="ambient") == ScopePolicySnapshot(
                directed.id, "directed", 4, "alpha",
            )
            assert await load_scope_policy(db, not_yet_configured.id) is None
            opted_in = await ensure_scope_policy(db, not_yet_configured, "alpha", default_mode="ambient")
    finally:
        await engine.dispose()

    restarted = create_async_engine(url)
    factory = async_sessionmaker(restarted)
    try:
        await initialize_product_store("alpha", session_factory=factory, now=NOW + timedelta(minutes=1))
        async with factory() as db:
            assert (await ensure_scope_policy(db, directed, "alpha", default_mode="followup")).participation == "directed"
            assert (await ensure_scope_policy(db, not_yet_configured, "alpha")) == opted_in
    finally:
        await restarted.dispose()
