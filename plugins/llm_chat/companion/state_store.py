"""Durable reflection reservations and revision-fenced generated-state commits."""

from __future__ import annotations

from typing import Any
from datetime import datetime, timedelta
from collections.abc import Sequence

from sqlalchemy import func, select

from hashlib import sha256

from utils.companion_core import ReflectionProposal

from .types import ReviewClaim, CommittedReview, ScopePolicySnapshot, CompanionConflict, ReflectionSnapshot, CompanionCorruptState, freeze
from .models import (
    ContactReview,
    CompanionMember,
    CompanionReview,
    CompanionContact,
    CompanionAttention,
    CompanionChatEvidence,
)
from ..models import AgentTurn, ChatScope, ContextSession, ScopePersonaSelection
from ..scope_policy_models import ScopePolicy
from ..participant_evidence import has_member_input
from .persistence import (
    ACTIVE,
    SHANGHAI,
    aware,
    dumps,
    naive,
    token,
    bounded,
    session,
    positive,
    permitted,
    review_rows,
    transaction,
    contact_policy,
    policy_snapshot,
    attention_state,
    contact_snapshot,
    validate_contact_target,
)
from .validity import bind_action_window, proposal_sources


async def validate_evidence(
    db: Any,
    scope_id: int,
    persona_key: str,
    member_ref: str,
    turn_ids: Sequence[int],
    *,
    required: bool,
) -> CompanionMember:
    member = await db.get(CompanionMember, (scope_id, persona_key, member_ref))
    if member is None or not await permitted(db, scope_id, member.user_id):
        raise CompanionConflict("Proposal does not name an eligible registered member")
    if required and not turn_ids:
        raise CompanionConflict("Private attention and follow-up contacts require actual member evidence")
    if len(turn_ids) != len(set(turn_ids)):
        raise CompanionConflict("Duplicate contact or attention evidence")
    scope = await db.get(ChatScope, scope_id)
    if scope is None:
        raise CompanionConflict("Evidence scope no longer exists")
    for turn_id in turn_ids:
        positive(turn_id, "evidence turn_id", maximum=2**63 - 1)
        evidence = await db.get(CompanionChatEvidence, (scope_id, persona_key, turn_id, member_ref))
        native = (
            await db.execute(
                select(AgentTurn, ContextSession)
                .join(
                    ContextSession,
                    ContextSession.id == AgentTurn.session_id,
                )
                .where(AgentTurn.id == turn_id)
            )
        ).one_or_none()
        if evidence is None or evidence.member_ref != member_ref or native is None:
            raise CompanionConflict("Evidence is not owned by the proposal's scoped member")
        turn, context = native
        if (
            context.scope_id != scope_id
            or (turn.trigger_kind, context.purpose) not in {("message", "chat"), ("autonomous", "companion")}
            or turn.status not in {"completed", "silent", "declined"}
            or turn.finished_at is None
        ):
            raise CompanionConflict("Evidence is not a completed ordinary chat from this member")
        if not await has_member_input(
            db,
            turn,
            user_id=member.user_id,
            platform_user_id=member.platform_user_id,
            channel_id=scope.channel_id,
        ):
            raise CompanionConflict("Evidence has no eligible input from this member")
    return member




async def due_scopes(*, now: datetime, limit: int = 20) -> tuple[ScopePolicySnapshot, ...]:
    current_time = naive(now)
    positive(limit, "limit", maximum=100)
    async with session() as db:
        rows = (
            await db.scalars(
                select(ScopePolicy)
                .outerjoin(ScopePersonaSelection, ScopePersonaSelection.scope_id == ScopePolicy.scope_id)
                .where(
                    ScopePolicy.proactive_contact.is_(True),
                    (ScopePersonaSelection.scope_id.is_(None))
                    | (ScopePolicy.persona_key == ScopePersonaSelection.persona_key),
                    ScopePolicy.next_review_at <= current_time,
                    (ScopePolicy.review_token.is_(None)) | (ScopePolicy.review_deadline <= current_time),
                )
                .order_by(ScopePolicy.next_review_at, ScopePolicy.scope_id)
                .limit(limit)
            )
        ).all()
        return tuple(policy_snapshot(row, row.scope_id) for row in rows)


async def claim_review(
    scope_id: int,
    persona_key: str,
    *,
    now: datetime,
    lease_seconds: int = 180,
    daily_limit: int = 12,
) -> ReviewClaim | None:
    current_time = naive(now)
    if type(lease_seconds) is not int:
        raise ValueError("Invalid lease_seconds")
    if type(daily_limit) is not int:
        raise ValueError("Invalid daily_limit")
    budget_day = now.astimezone(SHANGHAI).date().isoformat()
    async with transaction() as db:
        mode = await contact_policy(db, scope_id, persona_key)
        if mode is None or mode.next_review_at is None or mode.next_review_at > current_time:
            return None
        if mode.review_token is not None:
            if mode.review_deadline is None:
                raise CompanionCorruptState("Reflection lease is missing its deadline")
            if mode.review_deadline > current_time:
                return None
            old = await db.get(ContactReview, mode.review_token)
            if old is not None and old.status == ACTIVE:
                old.status, old.reason, old.finished_at = "expired", "lease_expired", current_time
            mode.review_token = mode.review_deadline = None
        used = 0
        for model in (CompanionReview, ContactReview):
            used += await db.scalar(
                select(func.count()).select_from(model).where(
                    model.scope_id == scope_id, model.budget_day == budget_day
                )
            )
        if used >= daily_limit:
            next_day = now.astimezone(SHANGHAI).replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1)
            mode.next_review_at = naive(next_day)
            return None
        lease_token = token("review")
        deadline = current_time + timedelta(seconds=lease_seconds)
        review = ContactReview(
            lease_token=lease_token,
            scope_id=scope_id,
            persona_key=persona_key,
            policy_revision=mode.revision,
            context_revision=mode.context_revision,
            lease_deadline=deadline,
            budget_day=budget_day,
            status=ACTIVE,
            started_at=current_time,
        )
        db.add(review)
        mode.review_token, mode.review_deadline = lease_token, deadline
        return ReviewClaim(
            scope_id, persona_key, mode.revision, mode.context_revision, lease_token, aware(deadline)
        )


async def load_reflection(claim: ReviewClaim, *, now: datetime, member_idle_days: int = 14) -> ReflectionSnapshot:
    current_time = naive(now)
    if type(member_idle_days) is not int:
        raise ValueError("Invalid member_idle_days")
    async with session() as db:
        rows = await review_rows(db, claim, current_time)
        if rows is None:
            raise CompanionConflict("Reflection capability is no longer current")
        mode, _ = rows
        from .store import active_members

        members = await active_members(db, claim.scope_id, claim.persona_key, current_time, member_idle_days)
        member_refs = {member.member_ref for member in members}
        attention_rows = (
            await db.scalars(
                select(CompanionAttention)
                .where(
                    CompanionAttention.scope_id == claim.scope_id,
                    CompanionAttention.persona_key == claim.persona_key,
                    CompanionAttention.member_ref.in_(member_refs),
                )
                .order_by(CompanionAttention.updated_at.desc(), CompanionAttention.member_ref, CompanionAttention.key)
                .limit(100)
            )
        ).all()
        attention = []
        historical_ids: dict[str, set[int]] = {ref: set() for ref in member_refs}
        for row in attention_rows:
            item = attention_state(row.state_json)
            if item.member_ref != row.member_ref or item.key != row.key:
                raise CompanionCorruptState("Persisted attention is not bound to its indexed owner")
            await validate_evidence(
                db, claim.scope_id, claim.persona_key, item.member_ref, item.evidence_turn_ids, required=True
            )
            historical_ids[item.member_ref].update(item.evidence_turn_ids)
            attention.append(freeze(item.model_dump(mode="json")))
        evidence_ids = {}
        for member in members:
            ids = (
                await db.scalars(
                    select(CompanionChatEvidence.turn_id)
                    .where(
                        CompanionChatEvidence.scope_id == claim.scope_id,
                        CompanionChatEvidence.persona_key == claim.persona_key,
                        CompanionChatEvidence.member_ref == member.member_ref,
                    )
                    .order_by(CompanionChatEvidence.turn_id.desc())
                    .limit(32)
                )
            ).all()
            all_ids = sorted(set(ids) | historical_ids[member.member_ref])
            await validate_evidence(db, claim.scope_id, claim.persona_key, member.member_ref, all_ids, required=False)
            evidence_ids[member.member_ref] = tuple(all_ids)
        contact_rows = (
            await db.scalars(
                select(CompanionContact)
                .where(
                    CompanionContact.scope_id == claim.scope_id,
                    CompanionContact.persona_key == claim.persona_key,
                    CompanionContact.member_ref.in_(member_refs),
                )
                .order_by(CompanionContact.created_at.desc(), CompanionContact.attempt_ref)
                .limit(20)
            )
        ).all()
        return ReflectionSnapshot(
            policy_snapshot(mode, mode.scope_id),
            members,
            tuple(attention),
            tuple(contact_snapshot(row) for row in contact_rows),
            freeze(evidence_ids),
        )


async def finish_review(
    claim: ReviewClaim,
    proposal: ReflectionProposal,
    *,
    now: datetime,
    next_review_at: datetime,
) -> CommittedReview | None:
    current_time = naive(now)
    desired_due = naive(next_review_at, "next_review_at")
    # Revalidate nested containers rather than trusting a frozen model's mutable lists.
    validated = ReflectionProposal.model_validate(proposal.model_dump(mode="json"))
    keys = {(item.member_ref, item.key) for item in validated.attention}
    if len(keys) != len(validated.attention):
        raise ValueError("Duplicate attention keys")
    async with transaction() as db:
        rows = await review_rows(db, claim, current_time)
        if rows is None:
            return None
        mode, review = rows
        for item in validated.attention:
            await validate_evidence(
                db, claim.scope_id, claim.persona_key, item.member_ref, item.evidence_turn_ids, required=True
            )
        if validated.contact is not None:
            item = validated.contact
            await validate_contact_target(db, claim.scope_id, item)
            if item.target == "member":
                await validate_evidence(
                    db,
                    claim.scope_id,
                    claim.persona_key,
                    item.member_ref,
                    item.evidence_turn_ids,
                    required=item.purpose in {"check_in", "continue"},
                )
            sources = await proposal_sources(db, claim.scope_id, claim.persona_key, item)
            await bind_action_window(db, claim.scope_id, claim.persona_key, item, sources)
        for item in validated.attention:
            key = (claim.scope_id, claim.persona_key, item.member_ref, item.key)
            attention = await db.get(CompanionAttention, key)
            encoded_attention = dumps(item.model_dump(mode="json"))
            if attention is None:
                db.add(
                    CompanionAttention(
                        scope_id=claim.scope_id,
                        persona_key=claim.persona_key,
                        member_ref=item.member_ref,
                        key=item.key,
                        state_json=encoded_attention,
                        version=1,
                        updated_at=current_time,
                    )
                )
            else:
                prior = attention_state(attention.state_json)
                if prior.member_ref != attention.member_ref or prior.key != attention.key:
                    raise CompanionCorruptState("Persisted attention is not bound to its indexed owner")
                if dumps(prior.model_dump(mode="json")) != encoded_attention:
                    attention.state_json, attention.updated_at = encoded_attention, current_time
                    attention.version += 1
        review.proposal_json = dumps(validated.model_dump(mode="json"))
        review.proposal_digest = sha256(review.proposal_json.encode("utf-8")).hexdigest()
        review.committed_ref = token("committed_review")
        review.status, review.finished_at = "completed", current_time
        mode.review_token = mode.review_deadline = None
        mode.next_review_at, mode.updated_at = desired_due, current_time
        return CommittedReview(
            claim.scope_id, claim.persona_key, claim.policy_revision, claim.context_revision,
            review.committed_ref, review.proposal_digest
        )


async def fail_review(claim: ReviewClaim, *, now: datetime, retry_at: datetime, reason: str) -> bool:
    current_time = naive(now)
    retry = naive(retry_at, "retry_at")
    bounded(reason, "reason", 1000, required=False)
    async with transaction() as db:
        mode = await contact_policy(db, claim.scope_id, claim.persona_key)
        review = await db.get(ContactReview, claim.lease_token)
        if (
            mode is None
            or review is None
            or review.status != ACTIVE
            or mode.review_token != claim.lease_token
            or mode.revision != claim.policy_revision
            or mode.context_revision != claim.context_revision
        ):
            return False
        review.status, review.reason, review.finished_at = "failed", reason, current_time
        mode.review_token = mode.review_deadline = None
        mode.next_review_at, mode.updated_at = retry, current_time
        return True
