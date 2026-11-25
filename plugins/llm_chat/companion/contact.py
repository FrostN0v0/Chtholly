"""Bounded committed contact facts shared by the single native dialogue executor."""

from __future__ import annotations

from datetime import datetime
from collections.abc import Mapping, Callable, Awaitable

from utils.companion_core import ContactProposal

from ..temporal import clock_context, model_time_evidence
from .persistence import session
from .validity import member_time_evidence

Runner = Callable[..., Awaitable[str]]


async def _contact_context(
    proposal: ContactProposal, state: Mapping[str, object], *, now: datetime, user_id: str, channel_id: str
) -> dict[str, object]:
    attention = state.get("attention")
    own_attention = []
    if isinstance(attention, (tuple, list)):
        for item in attention:
            if not isinstance(item, Mapping):
                raise ValueError("Companion contact attention must be structured scoped state")
            own_attention.append(
                {key: item[key] for key in ("key", "kind", "summary", "status", "evidence_turn_ids") if key in item}
            )
    ids = sorted(set(proposal.evidence_turn_ids) | {
        turn_id for item in own_attention for turn_id in item.get("evidence_turn_ids", ())
    })
    async with session() as db:
        evidence = await member_time_evidence(db, user_id=user_id, channel_id=channel_id, turn_ids=ids) if ids else {}
    return {
        "purpose": proposal.purpose,
        "topic": proposal.topic,
        "reason": proposal.reason,
        "evidence_turn_ids": list(proposal.evidence_turn_ids),
        "now": now.isoformat(),
        "clock": clock_context(now),
        "action_window": proposal.action_window.model_dump(mode="json") if proposal.action_window else None,
        "time_evidence": [
            {"turn_id": turn_id, "sources": [model_time_evidence(source) for source in evidence.get(turn_id, [])]}
            for turn_id in ids
        ],
        "attention": own_attention,
    }
