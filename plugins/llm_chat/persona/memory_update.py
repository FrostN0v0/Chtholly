"""Long-term fact-memory preparation and transactional writes."""

from __future__ import annotations

from typing import Protocol, cast
from datetime import datetime
from dataclasses import field, dataclass

from sqlalchemy import case, func, update
from entari_plugin_database import select, get_session
from sqlalchemy.ext.asyncio import AsyncSession

from ..group_knowledge.privacy import hidden_personal_keys, link_record
from ..models import UserMemory, UserProfileFact
from .embedding import embed_text
from .config_types import LLMChatConfigLike
from ..core.profile import (
    MEMORY_ITEM_LIMIT,
    MemoryItem,
    ProfilePatch,
    ProfileFactSnapshot,
    decode_embedding,
    encode_embedding,
    cosine_similarity,
    match_duplicate_memory,
    merge_profile_snapshot,
)
from ..core.memory_policy import select_admitted_memory_indexes

from ..memory.provenance import item_sources, read_provenance, write_provenance

class MemoryUpdatesSource(Protocol):
    @property
    def profile_patches(self) -> list[ProfilePatch]: ...

    @property
    def memory_items(self) -> list[MemoryItem]: ...


@dataclass(slots=True, frozen=True)
class ExistingMemory:
    id: int
    text: str
    importance: float
    embedding: list[float] | None
    temporal_kind: str = "unknown"


@dataclass(slots=True)
class PendingMemory:
    text: str
    importance: float
    embedding_json: str
    embedding: list[float] | None
    temporal_kind: str = "unknown"
    source_refs: tuple[str, ...] = ()


@dataclass(slots=True, frozen=True)
class MergedFact:
    patch: ProfilePatch
    snapshot: ProfileFactSnapshot
    embedding_json: str
    patch_vector: list[float] | None


@dataclass(slots=True, frozen=True)
class PreparedMemoryUpdates:
    user_id: str
    channel_id: str
    facts: tuple[MergedFact, ...] = ()
    importance_bumps: dict[int, float] = field(default_factory=dict)
    memories: tuple[PendingMemory, ...] = ()
    profile_value_similarity: float = 0.9
    memory_max_records: int = 200
    source_evidence: tuple[dict[str, object], ...] = ()
    reinforcement_items: dict[int, MemoryItem] = field(default_factory=dict)


def resolve_fact_embedding_update(
    merged_value: str,
    patch_value: str,
    patch_vector: list[float] | None,
    existing_vector: list[float] | None,
    backfill_vector: list[float] | None,
) -> tuple[str, bool]:
    """Decide whether a merged profile fact must rewrite its embedding."""
    if merged_value == patch_value:
        return (encode_embedding(patch_vector) if patch_vector is not None else "", True)
    if existing_vector is not None:
        return "", False
    if backfill_vector is not None:
        return encode_embedding(backfill_vector), True
    return "", False


async def _find_profile_fact(
    session: AsyncSession,
    user_id: str,
    channel_id: str,
    category: str,
    key: str,
) -> UserProfileFact | None:
    result = await session.execute(
        select(UserProfileFact)
        .where(
            UserProfileFact.user_id == user_id,
            UserProfileFact.channel_id == channel_id,
            UserProfileFact.category == category,
            UserProfileFact.key == key,
        )
        .order_by(UserProfileFact.id.asc())
    )
    return result.scalars().first()


async def prepare_memory_updates(
    config: LLMChatConfigLike,
    user_id: str,
    channel_id: str,
    result: MemoryUpdatesSource,
) -> PreparedMemoryUpdates:
    """Perform memory reads and embedding calls before opening a write transaction."""
    if not config.memory.enabled:
        return PreparedMemoryUpdates(user_id, channel_id)

    patches: dict[tuple[str, str], ProfilePatch] = {}
    for patch in result.profile_patches:
        patches.setdefault((patch.category, patch.key), patch)
    eligible_memory_items = [item for item in result.memory_items if item.importance >= config.memory.min_importance][
        :MEMORY_ITEM_LIMIT
    ]
    if not patches and not eligible_memory_items:
        return PreparedMemoryUpdates(user_id, channel_id)

    snapshots: dict[tuple[str, str], ProfileFactSnapshot | None] = {}
    fact_vectors: dict[tuple[str, str], list[float] | None] = {}
    existing_memories: list[ExistingMemory] = []
    async with get_session() as raw_session:
        session = cast(AsyncSession, raw_session)
        for key, patch in patches.items():
            fact = await _find_profile_fact(session, user_id, channel_id, patch.category, patch.key)
            if fact is not None and await hidden_personal_keys(session, channel_id, [("profile", fact.id)], for_merge=True):
                fact = None
            fact_vectors[key] = None if fact is None else decode_embedding(fact.embedding_json)
            snapshots[key] = (
                None
                if fact is None
                else ProfileFactSnapshot(
                    value=fact.value,
                    confidence=fact.confidence,
                    evidence_count=fact.evidence_count,
                )
            )
        if eligible_memory_items:
            rows = (
                (
                    await session.execute(
                        select(UserMemory).where(
                            UserMemory.user_id == user_id,
                            UserMemory.channel_id == channel_id,
                        )
                    )
                )
                .scalars()
                .all()
            )
            hidden = await hidden_personal_keys(session, channel_id, [("memory", row.id) for row in rows], for_merge=True)
            rows = [row for row in rows if ("memory", row.id) not in hidden]
            provenance = await read_provenance(session, [("memory", row.id) for row in rows])
            existing_memories = [
                ExistingMemory(row.id, row.text, row.importance, decode_embedding(row.embedding_json),
                               str(provenance.get(("memory", row.id), {}).get("temporal_kind", "unknown")))
                for row in rows
            ]
    merged_facts: list[MergedFact] = []
    for key, patch in patches.items():
        patch_vector = await embed_text(config, f"{patch.category}:{patch.key}:{patch.value}")
        existing_vector = fact_vectors[key]
        values_match: bool | None = None
        if patch_vector is not None and existing_vector is not None:
            score = cosine_similarity(patch_vector, existing_vector)
            values_match = score >= config.memory.profile_value_similarity
        merged = merge_profile_snapshot(snapshots[key], patch, values_match=values_match)
        backfill_vector: list[float] | None = None
        if merged.value != patch.value and existing_vector is None:
            backfill_vector = await embed_text(config, f"{patch.category}:{patch.key}:{merged.value}")
        embedding_json, _ = resolve_fact_embedding_update(
            merged.value,
            patch.value,
            patch_vector,
            existing_vector,
            backfill_vector,
        )
        merged_facts.append(
            MergedFact(
                patch=patch,
                snapshot=merged,
                embedding_json=embedding_json,
                patch_vector=patch_vector,
            )
        )

    existing_candidates: list[tuple[int, str, list[float] | None]] = [
        (memory.id, memory.text, memory.embedding) for memory in existing_memories
    ]
    existing_importance = {memory.id: memory.importance for memory in existing_memories}
    importance_bumps: dict[int, float] = {}
    pending: list[PendingMemory] = []
    existing_kinds = {memory.id: memory.temporal_kind for memory in existing_memories}
    reinforcement_items: dict[int, MemoryItem] = {}
    for item in eligible_memory_items:
        vector = await embed_text(config, item.text)
        duplicate_id = match_duplicate_memory(
            vector,
            item.text,
            [candidate for candidate in existing_candidates if existing_kinds[candidate[0]] == item.temporal_kind],
            min_similarity=config.memory.dedup_similarity,
        )
        if duplicate_id is not None:
            current = importance_bumps.get(duplicate_id, existing_importance[duplicate_id])
            importance_bumps[duplicate_id] = max(current, item.importance)
            reinforcement_items[duplicate_id] = item
            continue
        pending_candidates: list[tuple[int, str, list[float] | None]] = [
            (index, row.text, row.embedding) for index, row in enumerate(pending)
            if row.temporal_kind == item.temporal_kind
        ]
        pending_index = match_duplicate_memory(
            vector,
            item.text,
            pending_candidates,
            min_similarity=config.memory.dedup_similarity,
        )
        if pending_index is not None:
            pending[pending_index].importance = max(pending[pending_index].importance, item.importance)
            continue
        pending.append(
            PendingMemory(item.text, item.importance, encode_embedding(vector) if vector is not None else "", vector,
                          item.temporal_kind, item.source_refs)
        )

    admitted_indexes = select_admitted_memory_indexes(
        [item.importance for item in pending],
        existing_count=len(existing_memories),
        limit=config.memory.max_records_per_user,
    )
    admitted_pending = [pending[index] for index in admitted_indexes]

    return PreparedMemoryUpdates(
        user_id,
        channel_id,
        tuple(merged_facts),
        importance_bumps,
        tuple(admitted_pending),
        config.memory.profile_value_similarity,
        config.memory.max_records_per_user,
        reinforcement_items=reinforcement_items,
    )


async def apply_memory_updates(session: AsyncSession, prepared: PreparedMemoryUpdates) -> dict[str, int]:
    """Apply prepared memory writes in the caller's transaction without network IO or commit."""
    now = datetime.utcnow()
    user_id, channel_id = prepared.user_id, prepared.channel_id
    changes = {"profile_facts": 0, "new_memories": 0, "reinforced_memories": 0}
    for fact in prepared.facts:
        patch = fact.patch
        current = await _find_profile_fact(session, user_id, channel_id, patch.category, patch.key)
        current_vector = decode_embedding(current.embedding_json) if current is not None else None
        values_match = (
            cosine_similarity(fact.patch_vector, current_vector) >= prepared.profile_value_similarity
            if fact.patch_vector is not None and current_vector is not None
            else None
        )
        current_snapshot = (
            ProfileFactSnapshot(current.value, current.confidence, current.evidence_count)
            if current is not None
            else None
        )
        merged = merge_profile_snapshot(current_snapshot, patch, values_match=values_match)
        backfill = decode_embedding(fact.embedding_json) if merged.value == fact.snapshot.value else None
        embedding_json, embedding_should_update = resolve_fact_embedding_update(
            merged.value,
            patch.value,
            fact.patch_vector,
            current_vector,
            backfill,
        )
        if current is None:
            current = UserProfileFact(
                user_id=user_id,
                channel_id=channel_id,
                category=patch.category,
                key=patch.key,
                value=merged.value,
                confidence=merged.confidence,
                evidence_count=merged.evidence_count,
                last_evidence=patch.evidence,
                embedding_json=embedding_json,
                created_at=now,
                updated_at=now,
            )
            session.add(current)
            await session.flush()
            await write_provenance(
                session, "profile", current.id, temporal_kind=patch.temporal_kind,
                sources=item_sources(patch.source_refs, prepared.source_evidence),
                replace_origin=False, new_record=True,
            )
        else:
            current.value = merged.value
            current.confidence = merged.confidence
            current.evidence_count = merged.evidence_count
            current.last_evidence = patch.evidence
            current.updated_at = now
            if embedding_should_update:
                current.embedding_json = embedding_json
            accepted = merged.value == patch.value or values_match is True
            await write_provenance(
                session, "profile", current.id, temporal_kind=patch.temporal_kind,
                sources=item_sources(patch.source_refs, prepared.source_evidence) if accepted else [],
                replace_origin=current_snapshot is not None and merged.value != current_snapshot.value,
            )
        await link_record(session, "profile", current.id, prepared.source_evidence, new=current_snapshot is None)
        changes["profile_facts"] += 1
    for memory_id, importance in prepared.importance_bumps.items():
        updated = await session.execute(
            update(UserMemory)
            .where(UserMemory.id == memory_id, UserMemory.user_id == user_id, UserMemory.channel_id == channel_id)
            .values(
                importance=case((UserMemory.importance < importance, importance), else_=UserMemory.importance),
            )
        )
        changes["reinforced_memories"] += max(0, getattr(updated, "rowcount", 0))
        if getattr(updated, "rowcount", 0):
            item = prepared.reinforcement_items.get(memory_id)
            await write_provenance(
                session, "memory", memory_id, temporal_kind=item.temporal_kind if item else "unknown",
                sources=item_sources(item.source_refs, prepared.source_evidence) if item else [],
                replace_origin=False,
            )
            await link_record(session, "memory", memory_id, prepared.source_evidence, new=False)
    if prepared.memories:
        count = (
            await session.scalar(
                select(func.count())
                .select_from(UserMemory)
                .where(
                    UserMemory.user_id == user_id,
                    UserMemory.channel_id == channel_id,
                )
            )
            or 0
        )
        for item in prepared.memories[: max(0, prepared.memory_max_records - count)]:
            row = UserMemory(
                user_id=user_id,
                channel_id=channel_id,
                text=item.text,
                importance=item.importance,
                embedding_json=item.embedding_json,
                source="conversation",
            )
            session.add(row)
            await session.flush()
            await write_provenance(
                session, "memory", row.id, temporal_kind=item.temporal_kind,
                sources=item_sources(item.source_refs, prepared.source_evidence),
                replace_origin=False, new_record=True,
            )
            await link_record(session, "memory", row.id, prepared.source_evidence, new=True)
            changes["new_memories"] += 1
    return changes
