"""Transaction, authorization and strict decoding primitives for the companion store."""

from __future__ import annotations

import json
from typing import Any
from hashlib import sha256
from secrets import token_hex
from datetime import UTC, datetime, timezone, timedelta
from itertools import chain
from contextlib import asynccontextmanager
from collections.abc import AsyncIterator

from sqlalchemy import text, event, select, inspect
from sqlalchemy.ext.asyncio import AsyncSession

from utils.companion_core import AttentionUpdate, ContactProposal, ReflectionProposal

from .types import (
    ReviewClaim,
    ContactClaim,
    ScopePolicySnapshot,
    MemberSnapshot,
    CompanionConflict,
    CompanionCorruptState,
    freeze,
)
from .models import ContactReview, CompanionMember, CompanionContact
from ..scope_policy_models import ScopePolicy
from ..models import ChatScope, ReminderPreference, ScopePersonaSelection
from ..activity_changes import record_turn_change, record_activity_change
from .scope_kind_models import CompanionScopeKind

UTC = UTC
SHANGHAI = timezone(timedelta(hours=8))
ACTIVE = "active"
FINAL_STATUSES = frozenset({"delivered", "silent", "declined", "failed", "cancelled", "unknown", "expired"})


def naive(value: datetime, name: str = "now") -> datetime:
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"{name} must be timezone-aware")
    return value.astimezone(UTC).replace(tzinfo=None)


def aware(value: datetime | None) -> datetime | None:
    return value.replace(tzinfo=UTC) if value is not None else None


def bounded(value: str, name: str, size: int = 200, *, required: bool = True) -> str:
    if not isinstance(value, str) or len(value) > size or (required and not value.strip()):
        raise ValueError(f"Invalid {name}")
    return value


def positive(value: int, name: str, *, maximum: int = 10000) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= maximum:
        raise ValueError(f"Invalid {name}")
    return value


def token(prefix: str) -> str:
    return f"{prefix}_{token_hex(16)}"


def dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True, allow_nan=False)


def decode(model: Any, raw: str, label: str) -> Any:
    try:
        return model.model_validate(json.loads(raw))
    except (ValueError, TypeError) as error:
        raise CompanionCorruptState(f"Invalid persisted {label}") from error


def attention_state(raw: str) -> AttentionUpdate:
    return decode(AttentionUpdate, raw, "attention")


def contact_proposal(raw: str) -> ContactProposal:
    return decode(ContactProposal, raw, "contact proposal")


def receipts(row: CompanionContact) -> tuple[str, ...]:
    try:
        values = json.loads(row.confirmed_receipts_json)
        if (
            not isinstance(values, list)
            or any(not isinstance(value, str) or not value.strip() or len(value) > 200 for value in values)
            or len(values) != len(set(values))
        ):
            raise ValueError("Invalid receipt list")
        return tuple(values)
    except (ValueError, TypeError) as error:
        raise CompanionCorruptState("Invalid persisted contact receipts") from error


@asynccontextmanager
async def session(session_factory: Any = None) -> AsyncIterator[AsyncSession]:
    if session_factory is None:
        from .store import get_session

        session_factory = get_session
    async with session_factory() as db:
        yield db


@asynccontextmanager
async def transaction(session_factory: Any = None) -> AsyncIterator[AsyncSession]:
    async with session(session_factory) as db:
        async with db.begin():
            # SQLite serializes the read/modify/write decision, including absent rows.
            # The transaction context always rolls back exceptions and failed commits.
            if db.get_bind().dialect.name == "sqlite":
                await db.execute(text("BEGIN IMMEDIATE"))
            reviews: dict[tuple[int, str], bool] = {}
            turns: dict[int, bool] = {}

            def collect_changes(sync_session, _context, _instances) -> None:
                # Capture before autoflush clears attribute history. This covers
                # cancellation/recovery and transport in-place updates alike.
                for row in chain(sync_session.new, sync_session.dirty, sync_session.deleted):
                    if not isinstance(row, (ContactReview, CompanionContact)):
                        continue
                    if (
                        row not in sync_session.new
                        and row not in sync_session.deleted
                        and not sync_session.is_modified(row)
                    ):
                        continue
                    if isinstance(row, ContactReview):
                        reviews[(row.scope_id, row.committed_ref or row.lease_token)] = row in sync_session.deleted
                    elif isinstance(row, CompanionContact):
                        state = inspect(row)
                        ownership_changed = row not in sync_session.new and any(
                            state.attrs[name].history.deleted
                            for name in ("scope_id", "persona_key", "member_ref", "user_id", "platform_user_id")
                        )
                        if row.turn_id is not None:
                            removed = row in sync_session.deleted or ownership_changed
                            turns[row.turn_id] = turns.get(row.turn_id, False) or removed
                        for previous in state.attrs.turn_id.history.deleted:
                            if previous is not None and previous != row.turn_id:
                                turns[previous] = True
                        if row.origin_review_token:
                            reviews.setdefault((row.scope_id, row.origin_review_token), False)
                        previous_scope = next(iter(state.attrs.scope_id.history.deleted), row.scope_id)
                        for previous_ref in state.attrs.origin_review_token.history.deleted:
                            if previous_ref:
                                reviews.setdefault((previous_scope, previous_ref), False)

            event.listen(db.sync_session, "before_flush", collect_changes)
            try:
                yield db
                await db.flush()
            finally:
                event.remove(db.sync_session, "before_flush", collect_changes)
            for (scope_id, ref), deleted in reviews.items():
                await record_activity_change(
                    db, scope_id=scope_id, session_id=None, kind="review", ref=ref, deleted=deleted
                )
            for turn_id, deleted in sorted(turns.items()):
                await record_turn_change(db, turn_id, deleted=deleted)


def policy_snapshot(row: ScopePolicy | None, scope_id: int, persona_key: str = "") -> ScopePolicySnapshot:
    if row is None:
        return ScopePolicySnapshot(scope_id, "followup", False, 0, persona_key, None, 0)
    if row.participation not in {"directed", "followup", "ambient"} or row.revision < 0 or row.context_revision < 0:
        raise CompanionCorruptState("Invalid persisted scope policy")
    return ScopePolicySnapshot(
        row.scope_id, row.participation, row.proactive_contact, row.revision, row.persona_key,
        aware(row.next_review_at), row.context_revision
    )


def member_snapshot(row: CompanionMember) -> MemberSnapshot:
    if row.version < 0 or row.last_turn_id < 0 or not row.user_id or not row.platform_user_id:
        raise CompanionCorruptState("Invalid persisted companion member")
    return MemberSnapshot(
        row.scope_id,
        row.persona_key,
        row.member_ref,
        row.user_id,
        row.platform_user_id,
        row.display_name,
        row.version,
        row.last_turn_id,
        aware(row.last_user_at),
        aware(row.last_contact_at),
    )


async def native_scope(db: AsyncSession, scope_id: int, persona_key: str | None = None) -> ChatScope:
    scope = await db.get(ChatScope, scope_id)
    if scope is None:
        raise CompanionConflict("Unknown chat scope")
    if persona_key is not None:
        selection = await db.get(ScopePersonaSelection, scope_id)
        policy = await db.get(ScopePolicy, scope_id)
        if policy is None or policy.persona_key != persona_key or (
            selection is not None and selection.persona_key != persona_key
        ):
            raise CompanionConflict("Contact persona does not match the effective scope policy")
    return scope


async def contact_policy(db: AsyncSession, scope_id: int, persona_key: str) -> ScopePolicy | None:
    row = await db.get(ScopePolicy, scope_id)
    if row is None or not row.proactive_contact or row.persona_key != persona_key:
        return None
    selection = await db.get(ScopePersonaSelection, scope_id)
    if (selection is not None and selection.persona_key != persona_key) or await db.get(ChatScope, scope_id) is None:
        return None
    return row


async def permitted(db: AsyncSession, scope_id: int, user_id: str) -> bool:
    scope = await db.get(ChatScope, scope_id)
    if scope is None:
        return False
    preference = await db.get(ReminderPreference, (scope.account_id, user_id))
    return preference is None or preference.enabled


async def review_rows(
    db: AsyncSession, claim: ReviewClaim, now: datetime
) -> tuple[ScopePolicy, ContactReview] | None:
    mode = await contact_policy(db, claim.scope_id, claim.persona_key)
    review = await db.get(ContactReview, claim.lease_token)
    if (
        mode is None
        or review is None
        or review.status != ACTIVE
        or mode.review_token != claim.lease_token
        or mode.review_deadline is None
        or mode.review_deadline <= now
        or mode.revision != claim.policy_revision
        or mode.context_revision != claim.context_revision
        or review.scope_id != claim.scope_id
        or review.persona_key != claim.persona_key
        or review.policy_revision != claim.policy_revision
        or review.context_revision != claim.context_revision
    ):
        return None
    return mode, review


def bound_contact(row: CompanionContact | None, claim: ContactClaim) -> bool:
    return row is not None and (
        row.attempt_ref,
        row.scope_id,
        row.persona_key,
        row.policy_revision,
        row.context_revision,
        row.member_ref,
        row.member_version,
        row.user_id,
        row.platform_user_id,
        row.display_name,
        row.lease_token,
        row.origin_proposal_digest or "",
    ) == (
        claim.attempt_ref,
        claim.scope_id,
        claim.persona_key,
        claim.policy_revision,
        claim.context_revision,
        claim.member_ref,
        claim.member_version,
        claim.user_id,
        claim.platform_user_id,
        claim.display_name,
        claim.lease_token,
        claim.origin_proposal_digest,
    )


async def validate_contact_target(db: AsyncSession, scope_id: int, proposal: ContactProposal) -> None:
    """Validate destination semantics without creating a recipient for a channel topic."""
    await native_scope(db, scope_id)
    kind = await db.get(CompanionScopeKind, scope_id)
    if proposal.target == "channel":
        if kind is None or kind.kind != "text":
            raise CompanionConflict("Channel contact requires a host-observed native text channel")
        return
    mode = await db.get(ScopePolicy, scope_id)
    member = await db.get(CompanionMember, (scope_id, mode.persona_key, proposal.member_ref)) if mode else None
    if member is None:
        raise CompanionConflict("Companion contact requires a registered member")
    if kind is not None and kind.kind == "direct":
        peers = (await db.scalars(select(CompanionMember.user_id).where(CompanionMember.scope_id == scope_id))).all()
        if set(peers) != {member.user_id}:
            raise CompanionConflict("Private companion contact must target its one known peer")


async def valid_contact(db: AsyncSession, row: CompanionContact | None, claim: ContactClaim, now: datetime) -> bool:
    if not bound_contact(row, claim) or row.status != ACTIVE or row.lease_deadline <= now:
        return False
    from .validity import action_block_reason, action_window_current, source_items

    proposal = contact_proposal(row.proposal_json)
    window = proposal.action_window
    if (claim.action_not_before, claim.action_not_after) != (
        datetime.fromisoformat(window.not_before) if window and window.not_before else None,
        datetime.fromisoformat(window.not_after) if window and window.not_after else None,
    ):
        return False
    if action_block_reason(proposal, now.replace(tzinfo=UTC)) is not None:
        return False
    if not await action_window_current(
        db, claim.scope_id, claim.persona_key, proposal, source_items(row.source_items_json)
    ):
        return False
    mode = await contact_policy(db, claim.scope_id, claim.persona_key)
    if mode is None or mode.revision != claim.policy_revision or mode.context_revision != claim.context_revision:
        return False
    review = await db.scalar(select(ContactReview).where(ContactReview.committed_ref == row.origin_review_token))
    if (
        review is None or review.status != "completed" or review.proposal_json is None
        or (review.scope_id, review.persona_key, review.policy_revision, review.context_revision)
        != (claim.scope_id, claim.persona_key, claim.policy_revision, claim.context_revision)
        or sha256(review.proposal_json.encode("utf-8")).hexdigest() != review.proposal_digest
        or row.origin_proposal_digest is None
        or review.proposal_digest != row.origin_proposal_digest
    ):
        return False
    committed = decode(ReflectionProposal, review.proposal_json, "contact review")
    if committed.contact != contact_proposal(row.proposal_json):
        return False
    if claim.target == "channel":
        kind = await db.get(CompanionScopeKind, claim.scope_id)
        return bool(kind is not None and kind.kind == "text" and not claim.user_id and not claim.platform_user_id)
    member = await db.get(CompanionMember, (claim.scope_id, claim.persona_key, claim.member_ref))
    return (
        member is not None
        and member.version == claim.member_version
        and member.user_id == claim.user_id
        and member.platform_user_id == claim.platform_user_id
        and await permitted(db, claim.scope_id, claim.user_id)
    )


async def invalidate(db: AsyncSession, mode: ScopePolicy, now: datetime, reason: str) -> None:
    if mode.review_token is not None:
        review = await db.get(ContactReview, mode.review_token)
        if review is not None and review.status == ACTIVE:
            review.status, review.reason, review.finished_at = "cancelled", reason, now
    mode.review_token = mode.review_deadline = None
    rows = (
        await db.scalars(
            select(CompanionContact).where(
                CompanionContact.scope_id == mode.scope_id,
                CompanionContact.status == ACTIVE,
            )
        )
    ).all()
    for row in rows:
        confirmed = receipts(row)
        row.status = "unknown" if row.transport_inflight else (
            "delivered" if confirmed else ("unknown" if row.transport_started_at is not None else "cancelled")
        )
        row.reason, row.finished_at = reason, now
        row.lease_deadline = now
        if row.transport_started_at is not None:
            member = await db.get(CompanionMember, (row.scope_id, row.persona_key, row.member_ref))
            if member is not None:
                member.last_contact_at = max(
                    member.last_contact_at or row.transport_started_at, row.transport_started_at
                )
        if confirmed:
            from .claim_store import _waiting_reply

            await _waiting_reply(db, row, now)


def contact_snapshot(row: CompanionContact) -> dict:
    proposal = contact_proposal(row.proposal_json)
    return freeze(
        {
            "attempt_ref": row.attempt_ref,
            "scope_id": row.scope_id,
            "persona_key": row.persona_key,
            "member_ref": row.member_ref,
            "user_id": row.user_id,
            "platform_user_id": row.platform_user_id,
            "status": row.status,
            "reason": row.reason,
            "proposal": proposal.model_dump(mode="json"),
            "turn_id": row.turn_id,
            "transport_started_at": aware(row.transport_started_at),
            "transport_inflight": row.transport_inflight,
            "receipts": receipts(row),
            "created_at": aware(row.created_at),
            "finished_at": aware(row.finished_at),
            "origin_proposal_digest": row.origin_proposal_digest,
            "source_items": tuple(json.loads(row.source_items_json)),
        }
    )
