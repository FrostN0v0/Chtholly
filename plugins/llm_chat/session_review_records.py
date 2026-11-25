"""Read-only common projection of current contact plans and retired review history."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from sqlalchemy import case, func, literal, select, union_all

from .companion.models import CompanionReview, ContactReview


@dataclass(frozen=True, slots=True)
class ReviewRecord:
    lease_token: str
    committed_ref: str | None
    scope_id: int
    persona_key: str
    policy_revision: int
    context_revision: int
    started_at: datetime
    finished_at: datetime | None
    status: str
    reason: str
    life_version: int | None
    committed_life_version: int | None
    contact_proposal_json: str | None
    proposal_json: str | None
    legacy: bool
    committed: bool


def review_records():
    legacy = select(
        CompanionReview.lease_token.label("lease_token"), literal(None).label("committed_ref"),
        CompanionReview.scope_id, CompanionReview.persona_key,
        CompanionReview.mode_revision.label("policy_revision"), CompanionReview.context_revision,
        CompanionReview.started_at, CompanionReview.finished_at, CompanionReview.status, CompanionReview.reason,
        CompanionReview.life_version, CompanionReview.committed_life_version,
        CompanionReview.contact_proposal_json, literal(None).label("proposal_json"),
        literal(True).label("legacy"),
        ((CompanionReview.status == "completed") & CompanionReview.committed_life_version.is_not(None)).label("committed"),
    )
    proposal = case((func.json_valid(ContactReview.proposal_json) == 1, ContactReview.proposal_json), else_="{}")
    current = select(
        ContactReview.lease_token, ContactReview.committed_ref, ContactReview.scope_id, ContactReview.persona_key,
        ContactReview.policy_revision, ContactReview.context_revision,
        ContactReview.started_at, ContactReview.finished_at, ContactReview.status, ContactReview.reason,
        literal(None).label("life_version"), literal(None).label("committed_life_version"),
        func.json_extract(proposal, "$.contact").label("contact_proposal_json"), ContactReview.proposal_json,
        literal(False).label("legacy"),
        ((ContactReview.status == "completed") & ContactReview.committed_ref.is_not(None)).label("committed"),
    )
    return union_all(legacy, current).subquery()


def review_record(row) -> ReviewRecord | None:
    return ReviewRecord(**row._mapping) if row is not None else None
