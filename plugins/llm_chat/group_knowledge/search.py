"""Bounded BM25 and optional cosine retrieval over the authorized group projection."""

from __future__ import annotations

import asyncio
import re
import unicodedata
from datetime import UTC, date, datetime, time, timedelta
from typing import TYPE_CHECKING, Any, Literal
from zoneinfo import ZoneInfo

from sqlalchemy import bindparam, text

from ..core.profile import cosine_similarity, decode_embedding
from ..db import session
from ..persona.embedding import embed_text
from .store import GroupScope, KnowledgeStore, stamp

if TYPE_CHECKING:
    from ..config import LLMChatConfig

Kind = Literal["message", "topic", "slang", "daily"]
Terms = tuple[str, ...]
_HAN = r"\u3400-\u4dbf\u4e00-\u9fff\U00020000-\U000323af"
_WORDS = re.compile(rf"[{_HAN}]+|[^\W_{_HAN}]+", re.UNICODE)
_CJK = re.compile(rf"[{_HAN}]")
_CANDIDATES = 96
_FILTER = """m.scope = :scope AND m.body IS NOT NULL AND m.created_at >= :since AND m.created_at < :until
             AND (:member IS NULL OR m.author_id = :member)"""
_FIELDS = "m.id, m.native_id, m.author_id, m.author_name, m.created_at, m.updated_at, m.body"


def topic_terms(body: str) -> set[str]:
    result = set()
    for token in _WORDS.findall(unicodedata.normalize("NFKC", body).casefold()):
        if _CJK.match(token):
            result.update(token[i:i + 2] for i in range(len(token) - 1))
        elif 2 < len(token) < 24 and not token.isdecimal():
            result.add(token)
    return result


def index_terms(body: str) -> str:
    result = []
    for token in _WORDS.findall(unicodedata.normalize("NFKC", body).casefold()):
        if _CJK.match(token):
            result.extend(token)
            result.extend(token[i:i + 2] for i in range(len(token) - 1))
        else:
            result.append(token)
    return " ".join(result)


def query_terms(query: str) -> Terms:
    result = []
    for token in _WORDS.findall(unicodedata.normalize("NFKC", query).casefold()):
        if len(token) > 1 and _CJK.match(token):
            result.extend(token[i:i + 2] for i in range(len(token) - 1))
        else:
            result.append(token)
    return tuple(dict.fromkeys(result))[:16]


def embedding_namespace(config: LLMChatConfig) -> str | None:
    embedding = config.memory.embedding
    if config.group_knowledge.use_embeddings and config.memory.enabled and embedding.model and embedding.api_key:
        return f"{embedding.model}@{embedding.base_url}"
    return None


async def knowledge_embedding(config: LLMChatConfig, body: str) -> list[float] | None:
    try:
        return await asyncio.wait_for(embed_text(config, body), 2.5)
    except TimeoutError:
        return None


def _quote(row: Any, *, max_chars: int) -> dict[str, object]:
    return {
        "message_id": row["native_id"], "member_id": row["author_id"], "author": row["author_name"],
        "sent_at": row["created_at"], "version_at": row["updated_at"], "text": row["body"][:max_chars],
    }


def date_bound(value: str | None) -> datetime | None:
    if value is None:
        return None
    if len(value) == 10:
        return datetime.combine(date.fromisoformat(value), time.min, ZoneInfo("Asia/Shanghai"))
    moment = datetime.fromisoformat(value)
    if moment.tzinfo is None:
        raise ValueError("使用日期或带时区的 ISO 8601 时间。")
    return moment


async def search(
    store: KnowledgeStore, config: LLMChatConfig, scope: GroupScope, *, kind: Kind, query: str = "",
    member_id: str | None = None, since: datetime | None = None, until: datetime | None = None,
    include_archived: bool = True, limit: int | None = None, now: datetime | None = None,
) -> list[dict[str, object]]:
    settings = config.group_knowledge
    if not settings.enabled or not (await store.group_settings(scope, ""))[0]:
        return []
    now = now or datetime.now(UTC)
    earliest = stamp(now - timedelta(days=settings.retention_days))
    first = max(earliest, stamp(since)) if since else earliest
    last = stamp(until) if until else "9999"
    if first >= last:
        return []
    query = query.strip()[:500]
    terms = query_terms(query)
    if query and not terms:
        return []
    namespace = embedding_namespace(config) if terms else None
    vector = await knowledge_embedding(config, query) if namespace else None
    results_limit = min(settings.search_limit, max(1, limit or settings.search_limit))
    args = {"scope": scope.key, "since": first, "until": last, "member": member_id or None,
            "kind": kind, "archives": include_archived, "max": _CANDIDATES, "model": namespace}
    async with session(store.session_factory) as db, db.begin():
        # Explicit BEGIN holds a consistent read snapshot across candidates and source links.
        await db.execute(text("BEGIN"))
        if await db.scalar(text("SELECT 1 FROM llm_knowledge_groups WHERE scope = :scope AND enabled = 1"), args) is None:
            return []
        scores: dict[int, float] = {}
        if terms:
            expression = "tenant:z" + scope.key.encode().hex() + " AND terms:(" + " AND ".join(
                f'"{token}"' for token in terms
            ) + ")"
            lexical = (await db.execute(text(f"""
                SELECT m.id FROM llm_knowledge_fts f JOIN llm_knowledge_messages m ON m.id = f.rowid
                WHERE llm_knowledge_fts MATCH :expression AND {_FILTER}
                ORDER BY bm25(llm_knowledge_fts, 0, 1), m.created_at DESC, m.id DESC LIMIT :max
            """), {**args, "expression": expression})).scalars().all()
            scores = {ident: 1 / (16 + rank) for rank, ident in enumerate(lexical)}
            if vector:
                candidates = (await db.execute(text(f"""
                    SELECT m.id, m.vector FROM llm_knowledge_messages m
                    WHERE {_FILTER} AND m.vector_model = :model
                    ORDER BY m.created_at DESC, m.id DESC LIMIT :max
                """), args)).all()
                similar = []
                for ident, raw_vector in candidates:
                    other = decode_embedding(raw_vector)
                    if other and len(other) == len(vector):
                        score = cosine_similarity(vector, other)
                        if score >= 0.40:
                            similar.append((score, ident))
                similar.sort(reverse=True)
                for rank, (_, ident) in enumerate(similar):
                    scores[ident] = scores.get(ident, 0.0) + 0.8 / (16 + rank)
            if not scores:
                return []
        if kind == "message":
            statement = f"SELECT {_FIELDS} FROM llm_knowledge_messages m WHERE {_FILTER}"
            if terms:
                result_ids = sorted(scores, key=scores.__getitem__, reverse=True)[:results_limit]
                rows = (await db.execute(text(statement + " AND m.id IN :ids").bindparams(
                    bindparam("ids", expanding=True)), {**args, "ids": result_ids})).mappings().all()
                by_id = {row["id"]: row for row in rows}
                rows = [by_id[ident] for ident in result_ids if ident in by_id]
            else:
                rows = (await db.execute(text(statement + " ORDER BY m.created_at DESC, m.id DESC LIMIT :limit"),
                                         {**args, "limit": results_limit})).mappings().all()
            return [_quote(row, max_chars=1000) for row in rows]
        predicate = " AND m.id IN :ids" if terms else ""
        entries_query = text(f"""
            SELECT e.id, e.kind, e.label, e.day, e.state, e.last_at
            FROM llm_knowledge_entries e WHERE e.scope = :scope AND e.kind = :kind
              AND (:archives OR e.state <> 'archived') AND e.last_at >= :since
              AND EXISTS (SELECT 1 FROM llm_knowledge_entry_sources s JOIN llm_knowledge_messages m ON m.id = s.message_id
                          WHERE s.entry_id = e.id AND {_FILTER}{predicate})
            ORDER BY e.last_at DESC, e.id DESC LIMIT :limit
        """)
        if terms:
            entries_query = entries_query.bindparams(bindparam("ids", expanding=True))
            args["ids"] = tuple(scores)
        entries = (await db.execute(entries_query, {**args, "limit": results_limit})).mappings().all()
        if not entries:
            return []
        priority = "CASE WHEN m.id IN :ids THEN 0 ELSE 1 END, " if terms else ""
        evidence_query = text(f"""
            SELECT * FROM (
                SELECT s.entry_id, {_FIELDS}, row_number() OVER (
                    PARTITION BY s.entry_id ORDER BY {priority}m.created_at DESC, m.id DESC) AS position
                FROM llm_knowledge_entry_sources s JOIN llm_knowledge_messages m ON m.id = s.message_id
                WHERE s.entry_id IN :entries AND {_FILTER}
            ) WHERE position <= 12 ORDER BY entry_id, position
        """).bindparams(bindparam("entries", expanding=True))
        if terms:
            evidence_query = evidence_query.bindparams(bindparam("ids", expanding=True))
        evidence = (await db.execute(evidence_query, {**args, "entries": tuple(entry["id"] for entry in entries)})).mappings().all()
    grouped: dict[int, list[Any]] = {}
    for row in evidence:
        grouped.setdefault(row["entry_id"], []).append(row)
    if scores:
        for rows in grouped.values():
            rows.sort(key=lambda row: scores.get(row["id"], 0.0), reverse=True)
    return [{"entry_id": entry["id"], "kind": kind, "title": entry["label"], "date": entry["day"],
             "state": entry["state"], "evidence": [_quote(row, max_chars=500) for row in grouped[entry["id"]][:3]]}
            for entry in entries if entry["id"] in grouped]
