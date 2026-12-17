"""Model-readable memory requires current native evidence in pilot groups."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any

from sqlalchemy import bindparam, delete, select, text

from ..canonical_identity import resolve_canonical_owner
from ..models import UserMemory, UserProfileFact
from .store import GroupScope, schema_exists, stamp

_BINDING = "_group_knowledge"
RecordKey = tuple[str, int]


async def managed_turns(db: Any, turn_ids: Sequence[int]) -> dict[int, str]:
    if not turn_ids or not await schema_exists(db):
        return {}
    # Personal memory predates native account scope. Do not merge pilot data
    # into an owner/channel key shared by more than one actual scope.
    statement = text("""
        SELECT t.id, CASE WHEN NOT EXISTS (
            SELECT 1 FROM chat_agent_scopes other WHERE other.channel_id = c.channel_id AND other.id <> c.id
        ) THEN coalesce(g.scope, '') ELSE '' END
        FROM chat_agent_turns t
        JOIN chat_context_sessions s ON t.session_id = s.id
        JOIN chat_agent_scopes c ON c.id = s.scope_id
        LEFT JOIN llm_knowledge_groups g ON g.scope = json_array(c.platform, c.account_id, c.channel_id)
        WHERE t.id IN :turns AND EXISTS (SELECT 1 FROM llm_knowledge_groups p WHERE p.channel_id = c.channel_id)
    """).bindparams(bindparam("turns", expanding=True))
    return dict((await db.execute(statement, {"turns": turn_ids})).tuples().all())


async def bind_personal_inputs(db: Any, scope: str, author: str,
                               inputs: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Replace extracted user text with the exact eligible native author/version."""
    result = []
    for item in inputs:
        evidence = item.get("time_evidence")
        if not isinstance(evidence, Mapping):
            continue
        native = evidence.get("source_message_id")
        event_at = evidence.get("event_at") or evidence.get("observed_at")
        if not isinstance(native, str) or not native or not isinstance(event_at, str):
            continue
        args = {"scope": scope, "native": native, "at": stamp(datetime.fromisoformat(event_at)),
                "fingerprint": evidence.get("source_fingerprint")}
        row = (await db.execute(text("""
            SELECT m.id, m.revision, m.body, m.author_id, g.channel_id
            FROM llm_knowledge_messages m JOIN llm_knowledge_groups g ON g.scope = m.scope
            WHERE g.enabled = 1 AND m.scope = :scope AND m.native_id = :native
              AND m.body IS NOT NULL AND m.updated_at = :at AND (:fingerprint IS NULL OR m.fingerprint = :fingerprint)
        """), args)).one_or_none()
        if row is not None:
            ident, revision, body, native_author, channel = row
            if native_author != author and (await resolve_canonical_owner(db, native_author, channel)
                                            != await resolve_canonical_owner(db, author, channel)):
                continue
            result.append({**item, "text": body, "time_evidence": {**evidence, _BINDING: [ident, revision, scope]}})
    return result


def _binding(source: Mapping[str, Any]) -> tuple[int, int, str] | None:
    binding = source.get(_BINDING)
    if isinstance(binding, list) and len(binding) == 3:
        ident, revision, scope = binding
        return ident, revision, scope
    return None


async def batch_sources_current(db: Any, turn_ids: Sequence[int], sources: Sequence[Mapping[str, Any]]) -> bool:
    managed = await managed_turns(db, turn_ids)
    if not managed:
        return True
    covered: set[int] = set()
    bindings: set[tuple[int, int, str]] = set()
    for source in sources:
        turn = source.get("turn_id")
        if turn not in managed:
            continue
        bound = _binding(source)
        if bound is None:
            return False
        if bound[2] != managed[turn]:
            return False
        bindings.add(bound)
        covered.add(turn)
    if covered != managed.keys():
        return False
    return not await db.scalar(text("""
        SELECT 1 FROM json_each(:bindings) b
        WHERE NOT EXISTS (
            SELECT 1 FROM llm_knowledge_messages m JOIN llm_knowledge_groups g ON g.scope = m.scope
            WHERE g.enabled = 1 AND m.id = json_extract(b.value, '$[0]') AND m.revision = json_extract(b.value, '$[1]')
              AND m.scope = json_extract(b.value, '$[2]') AND m.body IS NOT NULL
        ) LIMIT 1
    """), {"bindings": json.dumps(tuple(bindings), ensure_ascii=False)})


def batch_group_scope(sources: Sequence[Mapping[str, Any]]) -> GroupScope | None:
    bound = next((_binding(source) for source in sources if _BINDING in source), None)
    return GroupScope(*json.loads(bound[2])) if bound is not None else None


async def erase_personal_sources(db: Any, scope: str, *, author: str | None = None, source_id: int | None = None) -> None:
    """Erase only personal records derived from the affected projection, not turn/journal audit."""
    from ..persona.relationship import erase_relationship_observations

    await erase_relationship_observations(db, scope, author=author, source_id=source_id)
    if source_id is not None:
        sources = "SELECT :source"
    elif author is not None:
        sources = "SELECT id FROM llm_knowledge_messages WHERE scope = :scope AND author_id = :author"
    else:
        sources = "SELECT id FROM llm_knowledge_messages WHERE scope = :scope"
    args = {"scope": scope, "author": author, "source": source_id}
    if not await db.scalar(text(f"""
        SELECT 1 FROM llm_knowledge_personal_sources WHERE message_id IN ({sources}) LIMIT 1
    """), args):
        return
    from ..memory.models import MemoryProvenance

    for kind, model in (("profile", UserProfileFact), ("memory", UserMemory)):
        record_ids = f"""SELECT DISTINCT record_id FROM llm_knowledge_personal_sources
                        WHERE kind = :kind AND message_id IN ({sources})"""
        bound = {**args, "kind": kind}
        await db.execute(text(f"DELETE FROM {model.__tablename__} WHERE id IN ({record_ids})"), bound)
        await db.execute(text(f"""
            DELETE FROM {MemoryProvenance.__tablename__} WHERE record_kind = :kind AND record_id IN ({record_ids})
        """), bound)
        await db.execute(text(f"""
            DELETE FROM llm_knowledge_personal_sources WHERE kind = :kind AND record_id IN ({record_ids})
        """), bound)


async def link_record(db: Any, kind: str, record_id: int, sources: Sequence[Mapping[str, Any]], *, new: bool) -> None:
    dependencies = {bound[:2] for source in sources if (bound := _binding(source)) is not None}
    if not dependencies and (not new or not await schema_exists(db)):
        return
    args = {"kind": kind, "id": record_id}
    if new:
        await db.execute(text("DELETE FROM llm_knowledge_personal_sources WHERE kind = :kind AND record_id = :id"), args)
    if dependencies:
        await db.execute(text("""
            INSERT OR IGNORE INTO llm_knowledge_personal_sources VALUES(:kind, :id, :source, :revision)
        """), [{**args, "source": ident, "revision": revision} for ident, revision in dependencies])


async def hidden_personal_keys(db: Any, channel_id: str, keys: Sequence[RecordKey], *,
                               scope: GroupScope | None = None, for_merge: bool = False) -> set[RecordKey]:
    if not keys or not await schema_exists(db):
        return set()
    managed = await db.scalar(text("SELECT 1 FROM llm_knowledge_groups WHERE channel_id = :channel LIMIT 1"),
                              {"channel": channel_id})
    if managed is None:
        return set()
    if scope is None and not for_merge:
        return set(keys)
    statement = text("""
        SELECT d.kind, d.record_id, COUNT(DISTINCT m.scope), MIN(m.scope), MAX(
            CASE WHEN m.id IS NULL OR m.revision <> d.revision OR m.body IS NULL OR g.enabled <> 1 THEN 1 ELSE 0 END)
        FROM llm_knowledge_personal_sources d
        LEFT JOIN llm_knowledge_messages m ON m.id = d.message_id
        LEFT JOIN llm_knowledge_groups g ON g.scope = m.scope
        WHERE d.kind = :kind AND d.record_id IN :ids GROUP BY d.kind, d.record_id
    """).bindparams(bindparam("ids", expanding=True))
    found = set()
    hidden = set()
    for kind in {key[0] for key in keys}:
        ids = [ident for key_kind, ident in keys if key_kind == kind]
        for start in range(0, len(ids), 200):
            for row_kind, ident, count, native_scope, revoked in (await db.execute(
                statement, {"kind": kind, "ids": ids[start:start + 200]},
            )).all():
                found.add((row_kind, ident))
                if revoked or count != 1 or (scope is not None and scope.key != native_scope):
                    hidden.add((row_kind, ident))
    return hidden | (set(keys) - found)


async def purge_revoked_personal(db: Any, user_id: str, channel_id: str, scope: GroupScope) -> None:
    for kind, model in (("profile", UserProfileFact), ("memory", UserMemory)):
        ids = (await db.scalars(select(model.id).where(model.channel_id == channel_id, model.user_id == user_id))).all()
        revoked = await hidden_personal_keys(db, channel_id, [(kind, ident) for ident in ids], scope=scope)
        if revoked:
            from ..memory.models import MemoryProvenance

            selected = [ident for _, ident in revoked]
            for start in range(0, len(selected), 200):
                chunk = selected[start:start + 200]
                await db.execute(delete(model).where(model.id.in_(chunk)))
                await db.execute(delete(MemoryProvenance).where(
                    MemoryProvenance.record_kind == kind, MemoryProvenance.record_id.in_(chunk),
                ))
                await db.execute(text("DELETE FROM llm_knowledge_personal_sources WHERE kind = :kind AND record_id IN :ids")
                                 .bindparams(bindparam("ids", expanding=True)), {"kind": kind, "ids": chunk})
