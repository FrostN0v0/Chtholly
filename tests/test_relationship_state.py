"""Retired simulation remains historical while factual profiles keep their maintenance."""

from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path

import pytest
from arclet.entari.config import EntariConfig

if not hasattr(EntariConfig, "instance"):
    EntariConfig.instance = EntariConfig.load(Path(__file__).resolve().parents[1] / "entari.full.example.yml")

from entari_plugin_database import Base
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from plugins.llm_chat.models import BotState, UserAffect, UserProfileFact, UserRelation
from plugins.llm_chat.persona import store


@pytest.mark.asyncio
async def test_factual_profile_maintenance_does_not_decay_or_rewrite_retired_simulation(tmp_path, monkeypatch):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'history.db'}")
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    monkeypatch.setattr(store, "get_session", factory)
    now = datetime.utcnow()
    idle = now - timedelta(days=40)
    try:
        async with factory() as db:
            db.add_all([
                UserRelation(
                    user_id="alice", channel_id="channel", affection=80, trust=75,
                    dependence=65, resentment=12, familiarity=90, impression="Historical impression",
                    last_interaction=idle,
                ),
                UserAffect(
                    user_id="alice", channel_id="channel", version=8,
                    description="Historical affect", emotions_json='[{"name":"joy","intensity":0.8}]',
                    processed_turn_id=42, updated_at=idle,
                ),
                BotState(channel_id="channel", mood=0.9, updated_at=idle),
                UserProfileFact(
                    user_id="alice", channel_id="channel", category="relationship", key="sibling",
                    value="有一个妹妹", confidence=0.8, evidence_count=3, updated_at=now,
                ),
                UserProfileFact(
                    user_id="alice", channel_id="channel", category="preference", key="tea",
                    value="喜欢红茶", confidence=0.8, evidence_count=2, updated_at=idle,
                ),
                UserProfileFact(
                    user_id="alice", channel_id="channel", category="interest", key="old_topic",
                    value="A weak old interest", confidence=0.2, evidence_count=1, updated_at=idle,
                ),
            ])
            await db.commit()
        await store.nightly_decay()
        async with factory() as db:
            relation = await db.get(UserRelation, ("alice", "channel"))
            affect = await db.get(UserAffect, ("alice", "channel"))
            mood = await db.get(BotState, "channel")
            facts = {row.key: row for row in (await db.scalars(select(UserProfileFact))).all()}
            assert relation is not None and affect is not None and mood is not None
            assert (
                relation.affection, relation.trust, relation.dependence, relation.resentment,
                relation.familiarity, relation.impression, relation.last_interaction,
            ) == (80, 75, 65, 12, 90, "Historical impression", idle)
            assert (
                affect.version, affect.description, affect.emotions_json,
                affect.processed_turn_id, affect.updated_at,
            ) == (8, "Historical affect", '[{"name":"joy","intensity":0.8}]', 42, idle)
            assert (mood.mood, mood.updated_at) == (0.9, idle)
            assert set(facts) == {"sibling", "tea"}
            assert facts["sibling"].value == "有一个妹妹"
            assert facts["sibling"].confidence == 0.8
            assert facts["tea"].confidence == pytest.approx(0.79)
            assert facts["tea"].evidence_count == 2
    finally:
        await engine.dispose()
