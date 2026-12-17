"""Long-term memory read and prompt formatting boundary."""

from __future__ import annotations

import asyncio
from datetime import datetime
from dataclasses import field, dataclass
from collections.abc import Sequence

from arclet.entari.logger import log
from entari_plugin_database import select, get_session
from sqlalchemy import text

from ..group_knowledge.privacy import hidden_personal_keys
from ..group_knowledge.store import GroupScope
from ..models import UserMemory, UserProfileFact
from .embedding import embed_text
from .config_types import LLMChatConfigLike
from ..core.profile import decode_embedding, cosine_similarity
from ..memory.provenance import prompt_memory, read_provenance, unknown_provenance
from ..core.memory_policy import (
    MemoryCandidate,
    ProfileFactData,
    ProfileFactCandidate,
    group_profile_facts,
    normalize_prompt_text,
    select_relevant_memories,
    select_chat_profile_facts,
)

_LOGGER = log.wrapper("[llm_chat]")
_QUERY_EMBEDDING_TIMEOUT_SECONDS = 3.0
_query_embedding_timeout_warned = False


@dataclass(slots=True, frozen=True)
class MemoryContext:
    chat_profile: dict[str, list[str]]
    evaluator_profile_facts: list[ProfileFactData]
    relevant_memories: list[str]
    retrieval: dict[str, object] = field(default_factory=dict)


def _profile_candidates(
    rows: Sequence[UserProfileFact], provenance: dict[tuple[str, int], dict[str, object]] | None = None,
) -> list[ProfileFactCandidate]:
    return [
        ProfileFactCandidate(
            id=row.id,
            category=row.category,
            key=row.key,
            value=row.value,
            confidence=row.confidence,
            evidence_count=row.evidence_count,
            updated_at=row.updated_at,
            embedding=decode_embedding(row.embedding_json),
            provenance=(provenance or {}).get(("profile", row.id), unknown_provenance()),
        )
        for row in rows
    ]


def _evaluator_facts(
    config: LLMChatConfigLike,
    grouped_facts: Sequence[ProfileFactCandidate],
) -> list[ProfileFactData]:
    selected = sorted(
        grouped_facts,
        key=lambda fact: (fact.confidence, fact.evidence_count, fact.updated_at or datetime.min, -fact.id),
        reverse=True,
    )[:config.memory.extraction.profile_fact_limit]
    selected.sort(key=lambda fact: (fact.category, fact.key))
    return [
        ProfileFactData(
            category=fact.category,
            key=fact.key,
            value=fact.value,
            confidence=fact.confidence,
            aliases=list(fact.alias_keys),
            provenance=fact.provenance,
        )
        for fact in selected
    ]


async def _load_query_embedding(config: LLMChatConfigLike, query: str) -> list[float] | None:
    """Use semantic retrieval when the embedding service responds promptly."""
    global _query_embedding_timeout_warned

    try:
        return await asyncio.wait_for(
            embed_text(config, query),
            timeout=_QUERY_EMBEDDING_TIMEOUT_SECONDS,
        )
    except TimeoutError:
        if not _query_embedding_timeout_warned:
            _LOGGER.warning("memory query embedding timed out; continuing without semantic retrieval")
            _query_embedding_timeout_warned = True
        return None


async def load_evaluator_profile_facts(
    config: LLMChatConfigLike,
    user_id: str,
    channel_id: str,
) -> list[ProfileFactData]:
    """Read canonical evaluator facts without a second embedding request."""
    if not config.memory.enabled:
        return []
    async with get_session() as session:
        rows = list(
            (
                await session.execute(
                    select(UserProfileFact).where(
                        UserProfileFact.user_id == user_id,
                        UserProfileFact.channel_id == channel_id,
                    )
                )
            ).scalars()
        )
        hidden = await hidden_personal_keys(session, channel_id, [("profile", row.id) for row in rows])
        rows = [row for row in rows if ("profile", row.id) not in hidden]
        provenance = await read_provenance(session, [("profile", row.id) for row in rows])
    grouped = group_profile_facts(_profile_candidates(rows, provenance), min_similarity=config.memory.profile_alias_similarity)
    return _evaluator_facts(config, grouped)


async def load_memory_context(
    config: LLMChatConfigLike,
    user_id: str,
    channel_id: str,
    query: str,
    *, group_scope: GroupScope | None = None,
) -> MemoryContext:
    """Load separate chat and evaluator views without mutating stored rows."""
    if not config.memory.enabled:
        return MemoryContext(
            chat_profile={},
            evaluator_profile_facts=[],
            relevant_memories=[],
            retrieval={"enabled": False},
        )
    pilot = getattr(config, "group_knowledge", None)
    if pilot is not None and not pilot.enabled:
        group_scope = None

    profiles = select(UserProfileFact).where(UserProfileFact.user_id == user_id, UserProfileFact.channel_id == channel_id)
    memories = select(UserMemory).where(UserMemory.user_id == user_id, UserMemory.channel_id == channel_id)
    async with get_session() as session:
        present = (await session.execute(select(profiles.exists(), memories.exists()))).one()
    query_embedding = await _load_query_embedding(config, query) if any(present) else None
    async with get_session() as session:
        if session.get_bind().dialect.name == "sqlite":
            await session.execute(text("BEGIN"))
        profile_rows = (await session.scalars(profiles)).all()
        memory_rows = (await session.scalars(memories)).all()
        hidden = await hidden_personal_keys(
            session, channel_id, [("profile", row.id) for row in profile_rows] + [("memory", row.id) for row in memory_rows],
            scope=group_scope,
        )
        profile_rows = [row for row in profile_rows if ("profile", row.id) not in hidden]
        memory_rows = [row for row in memory_rows if ("memory", row.id) not in hidden]
        provenance = await read_provenance(
            session, [("profile", row.id) for row in profile_rows] + [("memory", row.id) for row in memory_rows],
        )

    profile_candidates = _profile_candidates(profile_rows, provenance)
    grouped_facts = group_profile_facts(
        profile_candidates,
        min_similarity=config.memory.profile_alias_similarity,
    )

    evaluator_profile_facts = _evaluator_facts(config, grouped_facts)

    chat_candidates = select_chat_profile_facts(
        [fact for fact in grouped_facts if fact.confidence >= config.memory.profile_fact_min_confidence],
        query_embedding,
        limit=config.memory.top_profile_facts,
    )
    chat_profile: dict[str, list[str]] = {}
    for fact in chat_candidates:
        chat_profile.setdefault(fact.category, []).append(prompt_memory(normalize_prompt_text(fact.value), fact.provenance))

    memory_candidates = [
        MemoryCandidate(
            id=row.id,
            text=row.text,
            importance=row.importance,
            created_at=row.created_at,
            embedding=decode_embedding(row.embedding_json),
            provenance=provenance.get(("memory", row.id), unknown_provenance()),
        )
        for row in memory_rows
    ]
    selected_memories = select_relevant_memories(
        query_embedding,
        memory_candidates,
        min_importance=config.memory.min_importance,
        min_similarity=config.memory.min_similarity,
        dedup_similarity=config.memory.prompt_dedup_similarity,
        limit=config.memory.top_memories,
    )

    return MemoryContext(
        chat_profile=chat_profile,
        evaluator_profile_facts=evaluator_profile_facts,
        relevant_memories=[prompt_memory(normalize_prompt_text(memory.text), memory.provenance) for memory in selected_memories],
        retrieval={
            "enabled": True,
            "query_embedded": query_embedding is not None,
            "stored_profile_facts": len(profile_rows),
            "stored_memories": len(memory_rows),
            "profile_facts": [
                {
                    "category": fact.category,
                    "key": fact.key,
                    "value": normalize_prompt_text(fact.value),
                    "confidence": round(fact.confidence, 4),
                    "evidence_count": fact.evidence_count,
                    "similarity": _similarity_score(query_embedding, fact.embedding),
                    "provenance": fact.provenance,
                }
                for fact in chat_candidates
            ],
            "memories": [
                {
                    "text": normalize_prompt_text(memory.text),
                    "importance": round(memory.importance, 4),
                    "similarity": _similarity_score(query_embedding, memory.embedding),
                    "provenance": memory.provenance,
                }
                for memory in selected_memories
            ],
            "thresholds": {
                "min_similarity": config.memory.min_similarity,
                "min_importance": config.memory.min_importance,
                "dedup_similarity": config.memory.prompt_dedup_similarity,
                "profile_fact_min_confidence": config.memory.profile_fact_min_confidence,
                "top_profile_facts": config.memory.top_profile_facts,
                "top_memories": config.memory.top_memories,
            },
        },
    )


def _similarity_score(
    query_embedding: list[float] | None,
    embedding: list[float] | None,
) -> float | None:
    """Return the query similarity actually used for retrieval, when computable."""

    if query_embedding is None or embedding is None or not query_embedding:
        return None
    if len(query_embedding) != len(embedding):
        return None
    return round(cosine_similarity(query_embedding, embedding), 4)
