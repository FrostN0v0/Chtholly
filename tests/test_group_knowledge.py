"""Consumer boundaries for real-message knowledge and private personal memory."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from arclet.entari.config import EntariConfig
from entari_plugin_database import Base
from satori import ChannelType, MessageObject
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

if not hasattr(EntariConfig, "instance"):
    EntariConfig.instance = EntariConfig.load(Path(__file__).resolve().parents[1] / "entari.full.example.yml")

from plugins.llm_chat.config import LLMChatConfig
from plugins.llm_chat.core.profile import MemoryItem
from plugins.llm_chat.group_knowledge import maintenance, runtime
from plugins.llm_chat.group_knowledge.search import search
from plugins.llm_chat.group_knowledge.store import GroupScope, KnowledgeStore
from plugins.llm_chat.memory import evidence, store
from plugins.llm_chat.memory.extraction import MemoryExtractionResult
from plugins.llm_chat.models import AgentEvent, AgentTurn, ChatScope, ContextSession, UserMemory
from plugins.llm_chat.persona import memory_context, memory_update


@pytest.fixture
async def knowledge_db(tmp_path, monkeypatch):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'knowledge.db'}")
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with engine.begin() as db:
        await db.run_sync(Base.metadata.create_all)
    index = KnowledgeStore(factory)
    monkeypatch.setattr(runtime, "_STORE", index)
    for module in (evidence, store, memory_context, memory_update):
        monkeypatch.setattr(module, "get_session", factory)

    async def matching_embedding(*_args):
        return [1.0, 0.0]

    monkeypatch.setattr(memory_context, "embed_text", matching_embedding)
    monkeypatch.setattr(memory_update, "embed_text", matching_embedding)
    try:
        yield index, factory
    finally:
        await engine.dispose()


def _config(*, use_embeddings=False, enabled=True):
    return LLMChatConfig(group_knowledge={"enabled": enabled, "use_embeddings": use_embeddings, "archive_days": 1},
                         memory={"embedding": {"api_key": "test"}})


def _event(scope, message_id, at, text, *, member="alice", direct=False):
    return SimpleNamespace(
        account=SimpleNamespace(platform=scope.platform, self_id=scope.account_id),
        channel=SimpleNamespace(type=ChannelType.DIRECT if direct else ChannelType.TEXT, id=scope.channel_id),
        user=SimpleNamespace(id=member, name="爱丽丝" if member == "alice" else member), member=None,
        message=MessageObject(message_id, text), timestamp=at,
    )


@pytest.mark.asyncio
async def test_native_quotes_archives_and_revocations(knowledge_db):
    index, _ = knowledge_db
    sampled_at = datetime.now(UTC) - timedelta(days=3)
    group = GroupScope("test", "bot", "public-1")
    other = GroupScope("test", "other-bot", "public-1")
    config = _config()
    first_text = "「猫咖」就是我们下班去喝咖啡的地方"
    first = _event(group, "same", sampled_at, first_text)
    await runtime._observe(config, first, "create")
    await index.set_group(group, True, sampled_at - timedelta(hours=1))
    await index.set_group(other, True, sampled_at - timedelta(hours=1))
    assert await search(index, config, group, kind="message", query="猫咖") == []
    await runtime._observe(_config(enabled=False), first, "create")
    await runtime._observe(config, _event(group, "dm", sampled_at, "猫咖只在私聊", direct=True), "create")
    await runtime._observe(config, first, "create")
    await runtime._observe(config, _event(group, "other", sampled_at, "周末去猫咖吧", member="bob"), "create")
    await runtime._observe(config, _event(other, "same", sampled_at, "猫咖：另一账号", member="carol"), "create")
    own = await search(index, config, group, kind="message", member_id="alice", query="猫咖")
    assert [(row["author"], row["member_id"], row["text"]) for row in own] == [("爱丽丝", "alice", first_text)]
    assert datetime.fromisoformat(own[0]["sent_at"]) == sampled_at
    assert [row["member_id"] for row in await search(index, config, other, kind="message", query="猫")] == ["carol"]
    await maintenance.maintain(index, config, sampled_at + timedelta(seconds=1))
    topics = await search(index, config, group, kind="topic", query="猫咖")
    assert topics[0]["state"] == "open"
    assert {quote["member_id"] for quote in topics[0]["evidence"]} == {"alice", "bob"}
    await maintenance.maintain(index, config, datetime.now(UTC))
    archive = await search(index, config, group, kind="slang", query="猫咖")
    assert archive[0]["state"] == "archived" and archive[0]["title"] == "猫咖"
    assert archive[0]["evidence"][0]["text"] == first_text
    assert await search(index, config, group, kind="slang", include_archived=False) == []
    assert not await maintenance.restore(index, other, archive[0]["entry_id"])
    assert await maintenance.restore(index, group, archive[0]["entry_id"])
    assert (await search(index, config, group, kind="slang", include_archived=False))[0]["state"] == "closed"
    assert await search(index, config, group, kind="daily", query="猫咖")
    assert await search(index, config, group, kind="daily", since=sampled_at + timedelta(seconds=1)) == []
    await runtime._observe(config, _event(group, "same", sampled_at + timedelta(seconds=1), "改去图书馆"), "update")
    assert await search(index, config, group, kind="slang", query="猫咖") == []
    edited = await search(index, config, group, kind="message", query="图书馆")
    assert edited[0]["text"] == "改去图书馆" and edited[0]["sent_at"] == own[0]["sent_at"]
    await runtime._observe(config, _event(group, "same", sampled_at + timedelta(seconds=2), ""), "delete")
    await runtime._observe(config, first, "create")
    assert await search(index, config, group, kind="message", query="图书馆") == []
    await index.set_member(group, "bob", "stop", sampled_at + timedelta(minutes=1))
    await index.set_member(group, "bob", "resume", sampled_at + timedelta(minutes=2))
    await runtime._observe(config, _event(group, "other", sampled_at, "周末去猫咖吧", member="bob"), "create")
    assert await search(index, config, group, kind="message", query="猫咖") == []


async def _claim(factory, scope, at):
    async with factory() as db, db.begin():
        group = ChatScope(platform=scope.platform, account_id=scope.account_id, channel_id=scope.channel_id)
        db.add(group)
        await db.flush()
        context = ContextSession(scope_id=group.id, sequence=1)
        db.add(context)
        await db.flush()
        turn = AgentTurn(session_id=context.id, sequence=1, user_id="alice", user_name="爱丽丝", status="completed",
                         finished_at=at.replace(tzinfo=None))
        db.add(turn)
        await db.flush()
        db.add_all([
            AgentEvent(turn_id=turn.id, sequence=1, event_type="user_input", role="user", model_visible=True,
                       payload_json=json.dumps({"own_text": "模型包装文本", "source_time": {"event_at": at.isoformat()},
                           "host_author": {"version": 1, "user_id": "alice", "speaker_id": "speaker",
                                           "source_message_id": "message", "directed": True, "evidence_eligible": True}})),
            AgentEvent(turn_id=turn.id, sequence=2, event_type="response_decision", role="assistant", model_visible=False,
                       payload_json=json.dumps({"outcome": "automatic", "actual_delivery": {"confirmed_deliveries": 1,
                                                                                          "media_messages": 0}})),
        ])
    assert await evidence.enqueue_memory_evidence(turn_id=turn.id, user_id="alice", channel_id=scope.channel_id,
                                                   persona_prompt="persona", model="test")
    return await store.claim_memory_extraction("alice", scope.channel_id, batch_size=3, model="test")


@pytest.mark.asyncio
@pytest.mark.parametrize("revoke_in_flight", [True, False])
async def test_forgotten_source_fences_personal_memory(knowledge_db, revoke_in_flight):
    index, factory = knowledge_db
    now = datetime.now(UTC)
    scope = GroupScope("test", "bot", "pilot")
    config = _config()
    await index.set_group(scope, True, now - timedelta(hours=1))
    await runtime._observe(config, _event(scope, "message", now, "昨天去过猫咖"), "create")
    batch = await _claim(factory, scope, now)
    assert batch is not None and batch.episodes[0]["user"] == "昨天去过猫咖"
    result = MemoryExtractionResult(batch.turn_ids, [], [MemoryItem(text="昨天去过猫咖", importance=0.9)])
    prepared = await memory_update.prepare_memory_updates(config, "alice", scope.channel_id, result)
    if revoke_in_flight:
        await index.set_member(scope, "alice", "forget", now + timedelta(seconds=1))
    counts = await store.commit_memory_extraction(batch, result, memory=prepared)
    if revoke_in_flight:
        assert counts["new_memories"] == 0
    else:
        assert counts["new_memories"] == 1
        own = await memory_context.load_memory_context(config, "alice", scope.channel_id, "猫咖", group_scope=scope)
        cross = await memory_context.load_memory_context(config, "alice", scope.channel_id, "猫咖",
                                                        group_scope=GroupScope("test", "other", scope.channel_id))
        assert "昨天去过猫咖" in own.relevant_memories[0] and not cross.relevant_memories
        await index.set_member(scope, "alice", "forget", now + timedelta(seconds=1))
    await index.set_member(scope, "alice", "resume", now + timedelta(seconds=2))
    own = await memory_context.load_memory_context(config, "alice", scope.channel_id, "猫咖", group_scope=scope)
    assert not own.relevant_memories
    async with factory() as db:
        assert not await runtime.sticker_retention_allowed(SimpleNamespace(
            event=_event(scope, "delayed", now, ""),
        ), db=db)
        assert await runtime.sticker_retention_allowed(SimpleNamespace(
            event=_event(scope, "new", now + timedelta(seconds=3), ""),
        ), db=db)
        assert await db.scalar(select(UserMemory.id)) is None
        assert await db.scalar(select(AgentEvent.id).where(AgentEvent.event_type == "user_input")) is not None


@pytest.mark.asyncio
async def test_embedding_failure_and_inflight_forget(knowledge_db, monkeypatch):
    from plugins.llm_chat.group_knowledge import search as search_module

    index, _ = knowledge_db
    when = datetime.now(UTC)
    group = GroupScope("test", "bot", "pilot")
    config = _config(use_embeddings=True)
    await index.set_group(group, True, when - timedelta(seconds=1))
    await runtime._observe(config, _event(group, "message", when, "短词猫咖"), "create")
    started, release = asyncio.Event(), asyncio.Event()

    async def slow_embedding(_config, _body):
        started.set()
        await release.wait()
        return [1.0, 0.0]

    async def offline(*_args):
        return None

    monkeypatch.setattr(maintenance, "knowledge_embedding", slow_embedding)
    monkeypatch.setattr(search_module, "knowledge_embedding", offline)
    work = asyncio.create_task(maintenance.embed_pending(index, config))
    try:
        await asyncio.wait_for(started.wait(), 1)
        assert (await search(index, config, group, kind="message", query="猫咖"))[0]["text"] == "短词猫咖"
        await index.set_member(group, "alice", "forget", when + timedelta(seconds=1))
    finally:
        release.set()
        await work
    assert await search(index, config, group, kind="message", query="猫咖") == []
