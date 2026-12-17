"""Atomic owner claims, fact writes, evidence consumption and claim compensation."""

from __future__ import annotations

import json
from datetime import datetime
from secrets import token_hex
from typing import cast
from dataclasses import replace

from entari_plugin_database import get_session
from sqlalchemy import select, tuple_, update
from sqlalchemy.ext.asyncio import AsyncSession

from ..canonical_identity import resolve_canonical_owner
from ..core.types import JSONType
from ..group_knowledge.privacy import batch_group_scope, batch_sources_current, bind_personal_inputs, managed_turns, purge_revoked_personal
from ..persona.memory_update import PreparedMemoryUpdates, apply_memory_updates
from ..persona.relationship import write_relationship_observations
from .audit import extraction_payload, update_extraction_events
from .extraction import MemoryExtractionResult
from .models import MemoryEvidence, MemoryOwner
from .sqlite import begin_sqlite_write, commit_memory_write
from .types import MemoryBatch, MemoryClaimDeferred, MemoryConflict
from .provenance import captured_sources, item_sources
from .evidence import capture_member_inputs
from ..models import AgentTurn, ContextSession
from ..participant_evidence import member_input_events

_MAX_BATCH_CHARS = 96_000


async def ensure_memory_owner(db: AsyncSession, user_id: str, channel_id: str) -> MemoryOwner:
    owner = await db.get(MemoryOwner, (user_id, channel_id))
    if owner is not None:
        return owner
    dialect = db.get_bind().dialect.name
    if dialect == "sqlite":
        from sqlalchemy.dialects.sqlite import insert
    elif dialect == "postgresql":
        from sqlalchemy.dialects.postgresql import insert
    else:
        owner = MemoryOwner(user_id=user_id, channel_id=channel_id)
        db.add(owner)
        await db.flush()
        return owner
    await db.execute(insert(MemoryOwner).values(
        user_id=user_id, channel_id=channel_id, revision=0, claim_ref="", updated_at=datetime.utcnow(),
    ).on_conflict_do_nothing(index_elements=["user_id", "channel_id"]))
    owner = await db.get(MemoryOwner, (user_id, channel_id))
    if owner is None:
        raise RuntimeError("Memory owner insertion did not produce an owner")
    return owner


async def claim_memory_extraction(
    user_id: str,
    channel_id: str,
    *,
    batch_size: int,
    model: str,
) -> MemoryBatch | None:
    async with get_session() as db:
        await begin_sqlite_write(db)
        user_id = await resolve_canonical_owner(db, user_id, channel_id)
        turn_ids = (
            select(MemoryEvidence.turn_id)
            .where(
                MemoryEvidence.user_id == user_id,
                MemoryEvidence.channel_id == channel_id,
                MemoryEvidence.status.in_(("pending", "failed")),
            )
            .distinct().order_by(MemoryEvidence.turn_id).limit(batch_size)
        )
        candidates = (await db.execute(
            select(MemoryEvidence, (AgentTurn.trigger_kind == "message") & (ContextSession.purpose == "chat"))
            .outerjoin(AgentTurn, AgentTurn.id == MemoryEvidence.turn_id)
            .outerjoin(ContextSession, ContextSession.id == AgentTurn.session_id)
            .where(
                MemoryEvidence.user_id == user_id,
                MemoryEvidence.channel_id == channel_id,
                MemoryEvidence.status.in_(("pending", "failed")),
                MemoryEvidence.turn_id.in_(turn_ids),
            ).order_by(MemoryEvidence.turn_id, MemoryEvidence.subject_user_id)
        )).all()
        if not candidates:
            return None
        owner = await ensure_memory_owner(db, user_id, channel_id)
        if owner.claim_ref:
            raise MemoryClaimDeferred
        managed = await managed_turns(db, [row.turn_id for row, _ in candidates])
        revoked = False
        grouped: dict[int, list[tuple[MemoryEvidence, bool | None]]] = {}
        for evidence, native_chat in candidates:
            grouped.setdefault(evidence.turn_id, []).append((evidence, native_chat))
        selected: list[MemoryEvidence] = []
        episodes: list[dict[str, JSONType]] = []
        characters = 0
        for group in grouped.values():
            rows = [row for row, _ in group]
            if any(row.persona_prompt != candidates[0][0].persona_prompt for row in rows):
                break
            size = sum(len(row.payload_json) for row in rows)
            if selected and characters + size > _MAX_BATCH_CHARS:
                break
            native_chat = group[0][1] is True
            sources = []
            admitted = []
            legacy_source = None
            for row in rows:
                payload = json.loads(row.payload_json)
                if not isinstance(payload, dict) or payload.get("turn_id") != row.turn_id or not isinstance(payload.get("user"), str):
                    raise ValueError("Memory evidence has an invalid captured episode")
                if not native_chat or "inputs" not in payload:
                    # Rebuild historical input from exact native events, not simulated prose.
                    if legacy_source is None:
                        turn = await db.get(AgentTurn, row.turn_id)
                        if turn is None:
                            raise ValueError("Legacy memory evidence has no source turn")
                        legacy_source = turn, await member_input_events(db, row.turn_id)
                    turn, events = legacy_source
                    inputs = await capture_member_inputs(
                        db, turn, events, row.subject_user_id, user_id, native_chat=native_chat,
                    )
                    payload["inputs"] = inputs
                    payload["user"] = "\n\n".join(str(item["text"]) for item in inputs)
                    payload.pop("assistant", None)
                    if "received_at" in payload:
                        payload["turn_created_at"] = payload.pop("received_at")
                if (scope := managed.get(row.turn_id)) is not None:
                    inputs = await bind_personal_inputs(db, scope, row.subject_user_id, payload["inputs"])
                    if not inputs:
                        row.status = "revoked"
                        row.payload_json = "{}"
                        row.finished_at = datetime.utcnow()
                        revoked = True
                        if row.event_id is not None:
                            await update_extraction_events(db, [row.event_id], status="revoked", payload={})
                        continue
                    payload["inputs"] = inputs
                    payload["user"] = "\n\n".join(item["text"] for item in inputs)
                    payload.pop("assistant", None)
                admitted.append(row)
                sources.append(cast(dict[str, JSONType], payload))
            if not sources:
                continue
            episode = dict(sources[0])
            if len(sources) > 1:
                episode.pop("subject_user_id", None)
                episode["subject_user_ids"] = [row.subject_user_id for row in admitted]
                episode["user"] = "\n\n".join(str(source["user"]) for source in sources)
                episode["inputs"] = [item for source in sources for item in source.get("inputs", [])
                                     if isinstance(item, dict)]
            episodes.append(episode)
            selected.extend(admitted)
            characters += size
        if not selected:
            if revoked:
                await commit_memory_write(db)
                return None
            raise ValueError("Memory evidence has inconsistent persona snapshots in its first turn")
        now = datetime.utcnow()
        ref = f"extraction_{token_hex(12)}"
        revision = owner.revision
        claimed_owner = await db.execute(
            update(MemoryOwner).where(
                MemoryOwner.user_id == user_id,
                MemoryOwner.channel_id == channel_id,
                MemoryOwner.revision == revision,
                MemoryOwner.claim_ref == "",
            ).values(revision=revision + 1, claim_ref=ref, updated_at=now)
        )
        if getattr(claimed_owner, "rowcount", 0) != 1:
            raise MemoryClaimDeferred
        event_ids = tuple(row.event_id for row in selected if row.event_id is not None)
        if len(event_ids) != len(selected):
            raise ValueError("Unconsumed memory evidence lacks extraction audit")
        batch = MemoryBatch(
            extraction_ref=ref,
            user_id=user_id,
            channel_id=channel_id,
            persona_prompt=selected[0].persona_prompt,
            turn_ids=tuple(grouped_key for grouped_key in dict.fromkeys(row.turn_id for row in selected)),
            evidence_keys=tuple((row.turn_id, row.subject_user_id) for row in selected),
            event_ids=event_ids,
            episodes=tuple(episodes),
            revision=revision + 1,
            queued_at=selected[0].queued_at,
            started_at=now,
            model=model,
        )
        settled = await db.execute(
            update(MemoryEvidence).where(
                tuple_(MemoryEvidence.turn_id, MemoryEvidence.subject_user_id).in_(batch.evidence_keys),
                MemoryEvidence.user_id == user_id,
                MemoryEvidence.channel_id == channel_id,
                MemoryEvidence.status.in_(("pending", "failed")),
            ).values(
                status="running", extraction_ref=ref, claimed_at=now, finished_at=None,
                attempts=MemoryEvidence.attempts + 1, error="",
            )
        )
        if getattr(settled, "rowcount", 0) != len(selected):
            raise MemoryConflict("Memory evidence changed while its claim was acquired")
        await update_extraction_events(db, batch.event_ids, status="running", payload=extraction_payload(batch))
        await commit_memory_write(db)
        return batch


async def commit_memory_extraction(
    batch: MemoryBatch,
    result: MemoryExtractionResult,
    *,
    memory: PreparedMemoryUpdates | None = None,
) -> dict[str, JSONType]:
    if result.processed_turn_ids != batch.turn_ids:
        raise ValueError("Memory extraction did not account for its complete ordered evidence batch")
    if memory is None and (result.profile_patches or result.memory_items):
        raise ValueError("Memory updates must be prepared before evidence consumption")
    if memory is not None and (memory.user_id, memory.channel_id) != (batch.user_id, batch.channel_id):
        raise MemoryConflict("Prepared memory belongs to a different extraction owner")
    now = datetime.utcnow()
    sources = captured_sources(batch.episodes)
    for item in [*result.profile_patches, *result.memory_items]:
        item_sources(item.source_refs, sources)
        if sources and item.temporal_kind != "unknown" and not item.source_refs:
            raise ValueError("A temporally classified memory requires its exact captured source")
    if memory is not None:
        memory = replace(memory, source_evidence=sources)
    async with get_session() as db:
        changed = await db.execute(
            update(MemoryOwner).where(
                MemoryOwner.user_id == batch.user_id,
                MemoryOwner.channel_id == batch.channel_id,
                MemoryOwner.revision == batch.revision,
                MemoryOwner.claim_ref == batch.extraction_ref,
            ).values(revision=MemoryOwner.revision + 1, claim_ref="", updated_at=now)
        )
        if getattr(changed, "rowcount", 0) != 1:
            raise MemoryConflict("Memory owner changed while extraction was running")
        if await resolve_canonical_owner(db, batch.user_id, batch.channel_id) != batch.user_id:
            raise MemoryConflict("Memory owner was rebound while extraction was running")
        current = await batch_sources_current(db, batch.turn_ids, sources)
        evidence_changes = {"status": "processed" if current else "revoked", "finished_at": now, "error": ""}
        if not current:
            evidence_changes["payload_json"] = "{}"
        settled = await db.execute(
            update(MemoryEvidence).where(
                tuple_(MemoryEvidence.turn_id, MemoryEvidence.subject_user_id).in_(batch.evidence_keys),
                MemoryEvidence.user_id == batch.user_id,
                MemoryEvidence.channel_id == batch.channel_id,
                MemoryEvidence.extraction_ref == batch.extraction_ref,
                MemoryEvidence.status == "running",
            ).values(**evidence_changes)
        )
        if getattr(settled, "rowcount", 0) != len(batch.evidence_keys):
            raise MemoryConflict("Memory evidence claim was superseded")
        if not current:
            await update_extraction_events(db, batch.event_ids, status="revoked",
                                           payload=extraction_payload(batch, finished_at=now))
            await commit_memory_write(db)
            return {"profile_facts": 0, "new_memories": 0, "reinforced_memories": 0}
        if memory is not None and (scope := batch_group_scope(sources)) is not None:
            await purge_revoked_personal(db, batch.user_id, batch.channel_id, scope)
        counts = await apply_memory_updates(db, memory) if memory is not None else {
            "profile_facts": 0, "new_memories": 0, "reinforced_memories": 0,
        }
        if result.relationship_signals is not None:
            await write_relationship_observations(db, batch.episodes, result.relationship_signals, now=now)
        changes: dict[str, JSONType] = dict(counts)
        await update_extraction_events(
            db, batch.event_ids, status="succeeded",
            payload=extraction_payload(batch, changes=changes, finished_at=now),
            duration_ms=int((now - batch.started_at).total_seconds() * 1000),
        )
        await commit_memory_write(db)
        return changes


async def release_memory_extraction(batch: MemoryBatch, error: str, *, cancelled: bool = False) -> None:
    now = datetime.utcnow()
    status = "pending" if cancelled else "failed"
    async with get_session() as db:
        changed = await db.execute(
            update(MemoryOwner).where(
                MemoryOwner.user_id == batch.user_id,
                MemoryOwner.channel_id == batch.channel_id,
                MemoryOwner.revision == batch.revision,
                MemoryOwner.claim_ref == batch.extraction_ref,
            ).values(revision=MemoryOwner.revision + 1, claim_ref="", updated_at=now)
        )
        if getattr(changed, "rowcount", 0) != 1:
            return
        event_ids = list((await db.scalars(
            update(MemoryEvidence).where(
                tuple_(MemoryEvidence.turn_id, MemoryEvidence.subject_user_id).in_(batch.evidence_keys),
                MemoryEvidence.user_id == batch.user_id,
                MemoryEvidence.channel_id == batch.channel_id,
                MemoryEvidence.extraction_ref == batch.extraction_ref,
                MemoryEvidence.status == "running",
            ).values(status=status, finished_at=now, error=error[:400])
            .returning(MemoryEvidence.event_id)
        )).all())
        if len(event_ids) != len(batch.event_ids) or any(event_id is None for event_id in event_ids):
            raise MemoryConflict("Memory claim compensation found incomplete evidence")
        await update_extraction_events(
            db, batch.event_ids, status=status,
            payload=extraction_payload(batch, error=error[:400], finished_at=now),
            duration_ms=int((now - batch.started_at).total_seconds() * 1000),
        )
        await commit_memory_write(db)


async def pending_memory_owners(*, turn_id: int | None = None) -> list[tuple[str, str]]:
    async with get_session() as db:
        query = select(MemoryEvidence.user_id, MemoryEvidence.channel_id).where(
            MemoryEvidence.status.in_(("pending", "failed")),
        )
        if turn_id is not None:
            query = query.where(MemoryEvidence.turn_id == turn_id)
        rows = (await db.execute(query.distinct())).all()
        return [(user_id, channel_id) for user_id, channel_id in rows]
