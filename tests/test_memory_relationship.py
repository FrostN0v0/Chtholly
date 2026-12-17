"""Relationship expression uses only current, repeated native evidence."""

import json
from pathlib import Path
from datetime import UTC, datetime, timedelta

import pytest
from arclet.entari.config import EntariConfig
from satori.element import Text
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

if not hasattr(EntariConfig, "instance"):
    EntariConfig.instance = EntariConfig.load(Path(__file__).resolve().parents[1] / "entari.full.example.yml")

from entari_plugin_database import Base

from plugins.llm_chat.config import LLMChatConfig
from plugins.llm_chat.conversation_journal.projection import project
from plugins.llm_chat.conversation_journal.runtime import link_persisted_sources
from plugins.llm_chat.conversation_journal.store import observe_message
from plugins.llm_chat.core.compose import compose_persona_prompt
from plugins.llm_chat.group_knowledge.store import GroupScope, KnowledgeStore, NativeObservation
from plugins.llm_chat.memory import evidence, store
from plugins.llm_chat.memory.extraction import parse_extraction_response
from plugins.llm_chat.memory.models import RelationshipObservation
from plugins.llm_chat.models import AgentEvent, AgentTurn, ChatScope, ContextSession, SessionPersonaSnapshot
from plugins.llm_chat.persona import relationship


@pytest.fixture
async def native_db(tmp_path, monkeypatch):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'relationship.db'}")
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    for module in (evidence, store, relationship):
        monkeypatch.setattr(module, "get_session", factory)
    try:
        yield factory
    finally:
        await engine.dispose()


async def _scope(factory, *, account="bot", channel="group"):
    async with factory.begin() as db:
        scope = ChatScope(platform="test", account_id=account, channel_id=channel)
        db.add(scope)
    return scope


async def _exchange(
    factory, scope, at, native_id, own_text, *, author="alice", persona="alpha", collaborator=None, knowledge=None,
):
    at = at.replace(tzinfo=None)
    projection = project([Text(own_text)])
    if knowledge is not None:
        native_scope = GroupScope(scope.platform, scope.account_id, scope.channel_id)
        await knowledge.observe(NativeObservation(native_scope, native_id, author, author, at, "create",
                                                  projection.fingerprint, own_text))
    async with factory.begin() as db:
        sequence = (await db.scalar(
            select(func.max(ContextSession.sequence)).where(ContextSession.scope_id == scope.id)
        ) or 0) + 1
        context = ContextSession(scope_id=scope.id, sequence=sequence)
        db.add(context)
        await db.flush()
        db.add(SessionPersonaSnapshot(session_id=context.id, snapshot_json=json.dumps({"key": persona})))
        turn = AgentTurn(session_id=context.id, sequence=1, trigger_message_id=native_id,
                         user_id=author, user_name=author, status="completed", created_at=at, finished_at=at,
                         final_text="已收到。")
        db.add(turn)
        await db.flush()
        message = await observe_message(
            db, scope=scope, native_message_id=native_id, direction="incoming", speaker_id=author,
            speaker_name=author, projection=projection, observed_at=at,
        )
        payload = {
            "own_text": own_text, "content": own_text,
            "host_author": {"version": 1, "user_id": author, "speaker_id": author, "source_message_id": native_id,
                            "directed": True, "evidence_eligible": True},
            "journal_source": {
                "message_ref": message.message_ref, "revision": message.version, "native_message_id": native_id,
            },
        }
        events = [AgentEvent(turn_id=turn.id, sequence=1, event_type="user_input", model_visible=True,
                             payload_json=json.dumps(payload))]
        if collaborator is not None:
            events.append(AgentEvent(turn_id=turn.id, sequence=2, event_type="companion_context", model_visible=True,
                                     payload_json=json.dumps({"author": "bob", "text": collaborator})))
        events.append(AgentEvent(turn_id=turn.id, sequence=3, event_type="response_decision", model_visible=False,
                                 payload_json=json.dumps({"outcome": "delivered", "actual_delivery": {
                                     "confirmed_deliveries": 1, "media_messages": 0,
                                 }})))
        db.add_all(events)
        await db.flush()
        await link_persisted_sources(db, turn.id, events)
    await evidence.enqueue_participant_memory_evidence(turn_id=turn.id, persona_prompt="独立人设", model="test")
    return f"{message.message_ref}:v1"


async def _claim(scope, author="alice"):
    batch = await store.claim_memory_extraction(author, scope.channel_id, batch_size=16, model="test")
    assert batch is not None
    return batch


async def _settle(batch, signals=()):
    result = parse_extraction_response(json.dumps({
        "processed_turn_ids": batch.turn_ids, "profile_patches": [], "memory_items": [],
        "relationship_signals": [{"source_ref": ref, "quote": quote, "kind": kind} for ref, quote, kind in signals],
    }), expected_turn_ids=batch.turn_ids)
    assert result is not None
    await store.commit_memory_extraction(batch, result)


async def _retract(factory, scope, message_id, at):
    async with factory.begin() as db:
        await observe_message(
            db, scope=scope, native_message_id=message_id, direction="incoming", speaker_id="", speaker_name="",
            projection=None, observed_at=at, mutation="delete",
        )


async def test_repeated_phrases_and_one_day_flood_do_not_decide_relationship(native_db):
    now = datetime.now(UTC).replace(hour=12, minute=0, second=0, microsecond=0)
    scope = await _scope(native_db)
    config = LLMChatConfig()
    signals = []
    for ix, phrase in enumerate(("谢谢你的帮忙。", "谢谢 你的帮忙！", "谢谢你的帮忙", "今天也多谢你", "有你解释真好")):
        offset = 5 - min(ix, 2)
        ref = await _exchange(native_db, scope, now - timedelta(days=offset, minutes=ix), f"spam-{ix}", phrase)
        signals.append((ref, phrase, "appreciation"))
    await _settle(await _claim(scope), signals)
    assert await relationship.load_relationship_style(config, scope, "alpha", "alice", now=now) is None

    phrase = "你上次给的资料真的帮上忙了，谢谢"
    ref = await _exchange(native_db, scope, now - timedelta(days=1), "new", phrase)
    await _settle(await _claim(scope), [(ref, phrase, "appreciation")])
    style = await relationship.load_relationship_style(config, scope, "alpha", "alice", now=now)
    assert style is not None and "familiarity" in style and "affection" in style and "trust" not in style
    prompt = compose_persona_prompt("独立人设", user_name="Alice", relationship_style=style)
    runtime = json.loads(prompt.partition("<runtime_context>\n")[2].partition("\n</runtime_context>")[0])
    assert set(runtime["relationship_style"]) == {"familiarity", "affection"}
    assert phrase not in prompt and ref not in prompt
    assert await relationship.load_relationship_style(config, scope, "alpha", "alice", now=now + timedelta(days=50)) is None


async def test_trust_follows_exact_author_role_scope_and_current_source(native_db):
    now = datetime.now(UTC).replace(hour=12, minute=0, second=0, microsecond=0)
    scope = await _scope(native_db)
    other_bot = await _scope(native_db, account="other")
    other_group = await _scope(native_db, channel="other")
    config = LLMChatConfig()
    corrections = ("是我记错了日期，应该是周三", "我引用了错误的规格，正确的是 8GB", "刚才的姓名我标错了，应为田野")
    signals = []
    for ix, quote in enumerate(corrections):
        collaborator = f"谢谢你认真回答了第{ix}个问题"
        ref = await _exchange(native_db, scope, now - timedelta(days=5 - ix), f"correct-{ix}", quote, collaborator=collaborator)
        signals.extend(((ref, quote, "accountability"), (ref, collaborator, "appreciation")))
    batch = await _claim(scope)
    await _retract(native_db, scope, "correct-2", now - timedelta(days=2))
    await _settle(batch, signals)
    assert await relationship.load_relationship_style(config, scope, "alpha", "alice", now=now) is None

    quote = "原文件是我贴错了，应该是清单第二行"
    ref = await _exchange(native_db, scope, now - timedelta(days=1), "correct-3", quote)
    await _settle(await _claim(scope), [(ref, quote, "accountability")])
    style = await relationship.load_relationship_style(config, scope, "alpha", "alice", now=now)
    assert style is not None and "trust" in style and "affection" not in style
    for target, persona, author in ((other_bot, "alpha", "alice"), (other_group, "alpha", "alice"),
                                    (scope, "beta", "alice"), (scope, "alpha", "bob")):
        assert await relationship.load_relationship_style(config, target, persona, author, now=now) is None
    await _retract(native_db, scope, "correct-0", now)
    assert await relationship.load_relationship_style(config, scope, "alpha", "alice", now=now) is None


async def test_group_forget_erases_relationship_sources_and_resume_starts_fresh(native_db):
    now = datetime.now(UTC).replace(hour=12, minute=0, second=0, microsecond=0)
    scope = await _scope(native_db)
    native_scope = GroupScope(scope.platform, scope.account_id, scope.channel_id)
    knowledge = KnowledgeStore(native_db)
    config = LLMChatConfig(group_knowledge={"enabled": True})
    await knowledge.set_group(native_scope, True, now - timedelta(days=10))
    for ix, phrase in enumerate(("又碰到这个例子了", "我们可以再试另一个办法", "新方案比我预期省事")):
        await _exchange(native_db, scope, now - timedelta(days=6 - ix), f"before-{ix}", phrase, knowledge=knowledge)
    await _settle(await _claim(scope))
    style = await relationship.load_relationship_style(config, scope, "alpha", "alice", now=now)
    assert style is not None and "familiarity" in style
    assert await relationship.load_relationship_style(LLMChatConfig(), scope, "alpha", "alice", now=now) is None
    await knowledge.set_member(native_scope, "alice", "forget", now - timedelta(days=3))
    async with native_db() as db:
        assert not await db.scalar(select(RelationshipObservation.message_id).where(
            RelationshipObservation.scope_id == scope.id,
        ).limit(1))
    await knowledge.set_member(native_scope, "alice", "resume", now - timedelta(days=2))
    await _exchange(native_db, scope, now - timedelta(days=1), "after", "重新试试第三种做法", knowledge=knowledge)
    await _settle(await _claim(scope))
    assert await relationship.load_relationship_style(config, scope, "alpha", "alice", now=now) is None
