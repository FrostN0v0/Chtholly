"""Evidence chronology, immutable action bounds and source-item contact identity."""

from __future__ import annotations

import json
from datetime import datetime
from hashlib import sha256
from collections.abc import Sequence

from sqlalchemy import select

from utils.companion_core import ContactProposal

from ..canonical_identity import resolve_canonical_owner
from ..models import ChatScope
from ..temporal import turn_time_evidence
from .models import CompanionMember, ContactSourceItem
from .persistence import dumps, naive
from .types import CompanionConflict, CompanionCorruptState


async def member_time_evidence(db, *, user_id: str, channel_id: str, turn_ids: Sequence[int]) -> dict[int, list[dict[str, object]]]:
    """The shared time reader grants no ownership; enforce this scoped member here."""
    owner = await resolve_canonical_owner(db, user_id, channel_id)
    evidence = await turn_time_evidence(db, turn_ids)
    return {
        turn_id: [dict(source) for source in evidence.get(turn_id, ()) if source.get("author_id") == owner]
        for turn_id in turn_ids
    }


def source_identity(sources: Sequence[str]) -> str:
    return sha256(dumps(sorted(set(sources))).encode("utf-8")).hexdigest()


def source_items(raw: str) -> tuple[str, ...]:
    try:
        value = json.loads(raw)
        if not isinstance(value, list) or any(not isinstance(item, str) or not item for item in value):
            raise ValueError("Invalid source items")
        if len(value) != len(set(value)):
            raise ValueError("Duplicate source items")
        return tuple(value)
    except (ValueError, TypeError) as error:
        raise CompanionCorruptState("Invalid persisted contact source identity") from error


async def proposal_sources(db, scope_id: int, persona_key: str, proposal: ContactProposal) -> tuple[str, ...]:
    if not proposal.evidence_turn_ids:
        return ()
    scope = await db.get(ChatScope, scope_id)
    member = await db.get(CompanionMember, (scope_id, persona_key, proposal.member_ref))
    if scope is None or member is None:
        raise CompanionConflict("Contact source owner no longer exists")
    evidence = await member_time_evidence(
        db, user_id=member.user_id, channel_id=scope.channel_id, turn_ids=proposal.evidence_turn_ids
    )
    sources: set[str] = set()
    for turn_id in proposal.evidence_turn_ids:
        own = evidence.get(turn_id, ())
        for source in own:
            native = source.get("source_message_id")
            ref = source.get("source_ref")
            fingerprint = source.get("source_fingerprint")
            fingerprint = fingerprint if isinstance(fingerprint, str) and fingerprint else None
            if isinstance(native, str) and native:
                sources.add(dumps(["message", native, fingerprint]))
            elif isinstance(ref, str) and ref:
                stable_ref = ref.rsplit(":v", 1)[0] if fingerprint else ref
                sources.add(dumps(["source", stable_ref, fingerprint]))
        if not own:
            # Proven turn ownership is still useful identity, not an invented
            # event timestamp or a claim that unknown sources are equivalent.
            sources.add(f"turn:{turn_id}")
    window = proposal.action_window
    if window is not None:
        for turn_id in window.evidence_turn_ids:
            if not any(source.get("event_at") or source.get("observed_at") for source in evidence.get(turn_id, ())):
                raise CompanionConflict("Action window requires trusted source timing, not turn creation time")
    return tuple(sorted(sources))


def action_block_reason(proposal: ContactProposal, now: datetime) -> str | None:
    window = proposal.action_window
    if window is None:
        return None
    if window.not_after is not None and now >= datetime.fromisoformat(window.not_after):
        return "action_window_expired"
    if window.not_before is not None and now < datetime.fromisoformat(window.not_before):
        return "action_window_not_started"
    return None


async def bind_action_window(db, scope_id: int, persona_key: str, proposal: ContactProposal, sources: Sequence[str]) -> None:
    """Commit only non-renewing bounds; newly relevant sources get a new item."""
    if not sources:
        return
    window = proposal.action_window
    start = naive(datetime.fromisoformat(window.not_before)) if window and window.not_before else None
    end = naive(datetime.fromisoformat(window.not_after)) if window and window.not_after else None
    history = (await db.scalars(select(ContactSourceItem).where(
        ContactSourceItem.scope_id == scope_id,
        ContactSourceItem.persona_key == persona_key,
        ContactSourceItem.member_ref == (proposal.member_ref or ""),
    ))).all()
    known: set[str] = set()
    indexed = []
    for previous in history:
        previous_sources = set(source_items(previous.source_items_json))
        known.update(previous_sources)
        indexed.append((previous, previous_sources))
    window_sources: set[str] = set()
    if window is not None:
        value = proposal.model_dump(mode="json")
        value["evidence_turn_ids"], value["action_window"] = list(window.evidence_turn_ids), None
        window_sources.update(await proposal_sources(db, scope_id, persona_key, ContactProposal.model_validate(value)))
    has_new_window_evidence = bool(window_sources - known)
    for previous, previous_sources in indexed:
        if not previous_sources.intersection(sources):
            continue
        if not has_new_window_evidence:
            if previous.not_after is not None and (end is None or end > previous.not_after):
                raise CompanionConflict("Existing source evidence cannot renew an action deadline")
            if previous.not_before is not None and (start is None or start < previous.not_before):
                raise CompanionConflict("Existing source evidence cannot widen an action window")
    identity = source_identity(sources)
    row = next((previous for previous in history if previous.identity == identity), None)
    if row is None:
        row = ContactSourceItem(
            scope_id=scope_id, persona_key=persona_key, member_ref=proposal.member_ref or "",
            identity=identity, source_items_json=dumps(list(sources)), not_before=start, not_after=end,
        )
        db.add(row)
        return
    if source_items(row.source_items_json) != tuple(sources):
        raise CompanionCorruptState("Contact source identity does not match its immutable evidence")
    if row.not_after is not None and (end is None or end > row.not_after):
        raise CompanionConflict("Existing source evidence cannot renew an action deadline")
    if row.not_before is not None and (start is None or start < row.not_before):
        raise CompanionConflict("Existing source evidence cannot widen an action window")
    # Tightening is safe; it never makes an old action eligible for longer.
    row.not_before, row.not_after = start, end


async def action_window_current(db, scope_id: int, persona_key: str, proposal: ContactProposal, sources: Sequence[str]) -> bool:
    if not sources:
        return proposal.action_window is None
    row = await db.get(ContactSourceItem, (scope_id, persona_key, proposal.member_ref or "", source_identity(sources)))
    if row is None:
        # Historical no-window proposals remain readable, but cannot introduce
        # new time authority without a committed source-bound record.
        return proposal.action_window is None
    window = proposal.action_window
    start = naive(datetime.fromisoformat(window.not_before)) if window and window.not_before else None
    end = naive(datetime.fromisoformat(window.not_after)) if window and window.not_after else None
    return row.not_before == start and row.not_after == end


async def expire_action(db, row, now: datetime) -> bool:
    """Stop only remaining sends; confirmed prefixes and unknown transport survive."""
    from .persistence import ACTIVE, aware, contact_proposal, receipts

    if row is None or row.status != ACTIVE:
        return False
    if action_block_reason(contact_proposal(row.proposal_json), aware(now)) != "action_window_expired":
        return False
    confirmed = receipts(row)
    row.status = "unknown" if row.transport_inflight else (
        "delivered" if confirmed else "unknown" if row.transport_started_at is not None else "expired"
    )
    row.reason, row.finished_at, row.lease_deadline = "action_window_expired", now, now
    if confirmed:
        from .claim_store import _waiting_reply

        await _waiting_reply(db, row, now)
    return True
