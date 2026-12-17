"""Bounded daily projection, topic lifecycle and optional background embeddings."""

from __future__ import annotations

import json
import math
import re
from collections import defaultdict
from collections.abc import Mapping, Sequence
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any

from sqlalchemy import bindparam, text

from ..db import session, transaction
from .search import embedding_namespace, knowledge_embedding, topic_terms
from .store import GroupScope, KnowledgeStore, stamp

if TYPE_CHECKING:
    from ..config import LLMChatConfig

_SLANG = re.compile(r"[「『“\"]([^」』”\"\n]{1,24})[」』”\"]\s*(?:是指|指的是|意思是|就是|=|＝)")
_DAILY_SAMPLE = 128


def _entries(rows: Sequence[Mapping[str, Any]]) -> list[tuple[str, str, Sequence[Mapping[str, Any]]]]:
    if not rows:
        return []
    topics: dict[str, list[Mapping[str, Any]]] = defaultdict(list)
    slang: dict[str, list[Mapping[str, Any]]] = defaultdict(list)
    for row in rows:
        for term in topic_terms(row["body"]):
            topics[term].append(row)
        for term in {match.group(1).strip() for match in _SLANG.finditer(row["body"])} - {""}:
            slang[term].append(row)
    result: list[tuple[str, str, Sequence[Mapping[str, Any]]]] = []
    clusters = set()
    for term, evidence in sorted(topics.items(), key=lambda item: (-len(item[1]), item[0])):
        if len(evidence) < 2 or len({row["author_id"] for row in evidence}) < 2:
            continue
        identity = tuple(row["id"] for row in evidence)
        if identity in clusters:
            continue
        clusters.add(identity)
        result.append(("topic", term, evidence[:12]))
        if len(result) == 5:
            break
    result.extend(("slang", term, evidence[:12]) for term, evidence in sorted(
        slang.items(), key=lambda item: (-len(item[1]), item[0])
    )[:10])
    # A digest is an evidence view, not an invented summary or a copy of audit data.
    daily = {row["id"]: row for _, _, evidence in result for row in evidence[:2]}
    daily.update((row["id"], row) for row in rows[:6])
    result.append(("daily", "群聊日报", sorted(daily.values(), key=lambda row: row["created_at"], reverse=True)[:20]))
    return result


async def maintain(store: KnowledgeStore, config: LLMChatConfig, now: datetime) -> None:
    settings = config.group_knowledge
    idle = stamp(now - timedelta(hours=settings.idle_hours))
    archive = stamp(now - timedelta(days=settings.archive_days))
    async with transaction(store.session_factory) as db:
        args = {"idle": idle, "archive": archive, "batch": settings.batch_size,
                "expired": stamp(now - timedelta(days=settings.retention_days)), "rows": 16 * settings.batch_size}
        await db.execute(text("""
            DELETE FROM llm_knowledge_messages WHERE id IN (
                SELECT id FROM llm_knowledge_messages WHERE created_at < :expired
                ORDER BY created_at, id LIMIT :rows)
        """), args)
        days = (await db.execute(text("""
            SELECT d.scope, d.day FROM llm_knowledge_dirty d JOIN llm_knowledge_groups g ON g.scope = d.scope
            WHERE g.enabled = 1 ORDER BY d.touched_at, d.scope, d.day LIMIT :batch
        """), args)).all()
        for scope, day in days:
            bind = {**args, "scope": scope, "day": day, "sample": _DAILY_SAMPLE}
            rows = (await db.execute(text("""
                SELECT id, author_id, body, created_at FROM llm_knowledge_messages
                WHERE scope = :scope AND day = :day AND body IS NOT NULL AND created_at >= :expired
                ORDER BY created_at DESC, id DESC LIMIT :sample
            """), bind)).mappings().all()
            keep = []
            for kind, label, evidence in _entries(rows):
                last = evidence[0]["created_at"]
                value = len(evidence)
                state = "open" if last > idle else "archived" if kind != "daily" and value < 4 and last <= archive else "closed"
                entry_id = await db.scalar(text("""
                    INSERT INTO llm_knowledge_entries(scope, day, kind, label, last_at, value, state)
                    VALUES(:scope, :day, :kind, :label, :last, :value, :state)
                    ON CONFLICT(scope, day, kind, label) DO UPDATE SET
                        last_at = excluded.last_at, value = excluded.value,
                        state = CASE WHEN restored = 1 AND excluded.state = 'archived' THEN 'closed' ELSE excluded.state END
                    RETURNING id
                """), {**bind, "kind": kind, "label": label, "last": last, "value": value, "state": state})
                keep.append(entry_id)
                await db.execute(text("DELETE FROM llm_knowledge_entry_sources WHERE entry_id = :entry"), {"entry": entry_id})
                await db.execute(text("INSERT INTO llm_knowledge_entry_sources VALUES(:entry, :message)"),
                                 [{"entry": entry_id, "message": row["id"]} for row in evidence])
            await db.execute(text("""
                DELETE FROM llm_knowledge_entries WHERE scope = :scope AND day = :day AND id NOT IN :keep
            """).bindparams(bindparam("keep", expanding=True)), {**bind, "keep": keep})
            await db.execute(text("DELETE FROM llm_knowledge_dirty WHERE scope = :scope AND day = :day"), bind)
        await db.execute(text("""
            UPDATE llm_knowledge_entries SET state = 'closed' WHERE id IN (
                SELECT id FROM llm_knowledge_entries WHERE state = 'open' AND last_at <= :idle
                ORDER BY last_at LIMIT :rows)
        """), args)
        await db.execute(text("""
            UPDATE llm_knowledge_entries SET state = 'archived' WHERE id IN (
                SELECT id FROM llm_knowledge_entries WHERE state = 'closed' AND last_at <= :archive
                AND kind <> 'daily' AND restored = 0 AND value < 4 ORDER BY last_at LIMIT :rows)
        """), args)


async def restore(store: KnowledgeStore, scope: GroupScope, entry_id: int) -> bool:
    await store.initialize()
    async with transaction(store.session_factory) as db:
        return await db.scalar(text("""
            UPDATE llm_knowledge_entries SET state = 'closed', restored = 1
            WHERE id = :entry AND scope = :scope AND state = 'archived'
              AND EXISTS (SELECT 1 FROM llm_knowledge_groups WHERE scope = :scope AND enabled = 1)
            RETURNING id
        """), {"scope": scope.key, "entry": entry_id}) is not None


async def embed_pending(store: KnowledgeStore, config: LLMChatConfig) -> bool:
    """Return false on provider failure so the caller can cool down without affecting BM25."""
    namespace = embedding_namespace(config)
    if not namespace:
        return True
    async with session(store.session_factory) as db:
        candidates = tuple((await db.execute(text("""
            SELECT m.id, m.revision FROM llm_knowledge_messages m JOIN llm_knowledge_groups g ON g.scope = m.scope
            WHERE g.enabled = 1 AND m.body IS NOT NULL AND m.vector_model IS NOT :model AND m.created_at >= :earliest
            ORDER BY m.created_at, m.id LIMIT :batch
        """), {"model": namespace, "batch": config.group_knowledge.batch_size,
                 "earliest": stamp(datetime.now().astimezone() - timedelta(days=config.group_knowledge.retention_days))})).all())
    for ident, revision in candidates:
        args = {"id": ident, "revision": revision, "model": namespace}
        async with session(store.session_factory) as db:
            body = await db.scalar(text("""
                SELECT m.body FROM llm_knowledge_messages m JOIN llm_knowledge_groups g ON g.scope = m.scope
                WHERE g.enabled = 1 AND m.id = :id AND m.revision = :revision
            """), args)
        if not body:
            continue
        vector = await knowledge_embedding(config, body)
        if not vector or len(vector) > 4096 or not all(map(math.isfinite, vector)):
            return False
        async with transaction(store.session_factory) as db:
            await db.execute(text("""
                UPDATE llm_knowledge_messages SET vector = :vector, vector_model = :model
                WHERE id = :id AND revision = :revision AND body IS NOT NULL
                  AND EXISTS (SELECT 1 FROM llm_knowledge_groups g WHERE g.scope = llm_knowledge_messages.scope AND g.enabled = 1)
            """), {**args, "vector": json.dumps(vector, separators=(",", ":"))})
    return True
