"""Explicit real-member identity bindings, without rewriting historical simulation."""

from __future__ import annotations

from collections.abc import Iterable
from datetime import datetime

from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from .models import CanonicalIdentity
from .memory.audit import update_extraction_events
from .memory.models import MemoryEvidence, MemoryOwner


async def resolve_canonical_owners(
    db: AsyncSession, user_ids: Iterable[str], channel_id: str
) -> dict[str, str]:
    """Resolve only the supplied identities, in bounded, channel-scoped batches."""
    identifiers = set(user_ids)
    aliases: dict[str, str] = {}
    queried: set[str] = set()
    pending = identifiers
    for _ in range(16):
        unknown = pending - queried
        if not unknown:
            break
        queried.update(unknown)
        ordered = sorted(unknown)
        pending = set()
        for offset in range(0, len(ordered), 100):
            rows = (
                await db.execute(
                    select(CanonicalIdentity.source_user_id, CanonicalIdentity.target_user_id).where(
                        CanonicalIdentity.channel_id == channel_id,
                        CanonicalIdentity.source_user_id.in_(ordered[offset : offset + 100]),
                    )
                )
            ).all()
            aliases.update(rows)
            pending.update(target for _, target in rows)
    canonical = {}
    for identifier in identifiers:
        current, seen = identifier, set()
        while current not in seen and len(seen) < 16:
            seen.add(current)
            if current not in aliases:
                canonical[identifier] = current
                break
            current = aliases[current]
        else:
            raise ValueError("Canonical identity mapping contains a cycle or excessive depth")
    return canonical


async def resolve_canonical_owner(db: AsyncSession, user_id: str, channel_id: str) -> str:
    return (await resolve_canonical_owners(db, [user_id], channel_id))[user_id]


async def merge_canonical_identity(
    db: AsyncSession,
    channel_id: str,
    source_ids: set[str],
    target_id: str,
) -> None:
    """Rebind pending fact evidence and fence claims in the caller's transaction.

    Immutable subject IDs, processed evidence, legacy relationships and affect are
    never rewritten. Historical attribution follows the retained binding table.
    """
    source_ids = source_ids - {target_id}
    if not source_ids:
        return
    now = datetime.utcnow()
    changed = await db.get(CanonicalIdentity, (target_id, channel_id)) is not None
    await db.execute(delete(CanonicalIdentity).where(
        CanonicalIdentity.source_user_id == target_id,
        CanonicalIdentity.channel_id == channel_id,
    ))
    await db.execute(update(CanonicalIdentity).where(
        CanonicalIdentity.target_user_id.in_(source_ids),
        CanonicalIdentity.channel_id == channel_id,
    ).values(target_user_id=target_id, updated_at=now))
    for source in sorted(source_ids):
        mapping = await db.get(CanonicalIdentity, (source, channel_id))
        if mapping is None:
            db.add(CanonicalIdentity(source_user_id=source, channel_id=channel_id, target_user_id=target_id))
            changed = True
        elif mapping.target_user_id != target_id:
            mapping.target_user_id = target_id
            mapping.updated_at = now
            changed = True
    source_evidence = await db.scalar(select(MemoryEvidence.turn_id).where(
        MemoryEvidence.channel_id == channel_id,
        MemoryEvidence.user_id.in_(source_ids),
        MemoryEvidence.status != "processed",
    ).limit(1))
    source_owner = await db.scalar(select(MemoryOwner.user_id).where(
        MemoryOwner.channel_id == channel_id,
        MemoryOwner.user_id.in_(source_ids),
        MemoryOwner.claim_ref != "",
    ).limit(1))
    if not changed and source_evidence is None and source_owner is None:
        return
    await db.execute(update(MemoryOwner).where(
        MemoryOwner.channel_id == channel_id,
        MemoryOwner.user_id.in_([target_id, *source_ids]),
    ).values(revision=MemoryOwner.revision + 1, claim_ref="", updated_at=now))
    running = list((await db.scalars(select(MemoryEvidence).where(
        MemoryEvidence.channel_id == channel_id,
        MemoryEvidence.user_id.in_([target_id, *source_ids]),
        MemoryEvidence.status == "running",
    ))).all())
    for evidence in running:
        evidence.status = "pending"
        evidence.extraction_ref = ""
        evidence.claimed_at = None
        evidence.finished_at = None
        evidence.error = "Canonical identity changed before memory commit"
        if evidence.event_id is None:
            raise ValueError("Running memory evidence has no audit")
        await update_extraction_events(db, [evidence.event_id], status="pending", payload={
            "extraction_ref": "", "owner_user_id": target_id, "started_at": None,
            "finished_at": None, "error": evidence.error,
        })
    await db.execute(update(MemoryEvidence).where(
        MemoryEvidence.channel_id == channel_id,
        MemoryEvidence.user_id.in_(source_ids),
        MemoryEvidence.status != "processed",
    ).values(user_id=target_id))
