"""Transaction-local cutover of old autonomous capabilities; never replay sends."""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..scope_policy_models import ScopePolicy
from .models import ContactReview, CompanionContact, CompanionMember
from .persistence import naive, receipts
from .temporal_schema import migrate_contact_temporal_columns


async def migrate_contact_state(db: AsyncSession, now: datetime) -> None:
    """Run once with the product migration, after scope policies exist; do not commit.

    Old reviews/life remain immutable historical records. Their review consumption
    is counted alongside new reviews at reservation time. Old waits and claims
    cannot become new planning authority, even when their lease has time left.
    """
    moment = naive(now)
    connection = await db.connection()
    await connection.run_sync(migrate_contact_temporal_columns)
    policies = (await db.scalars(select(ScopePolicy))).all()
    for policy in policies:
        if policy.review_token and await db.get(ContactReview, policy.review_token) is None:
            policy.review_token = policy.review_deadline = None
            # Preserve the pre-cutover due time, including null and future values.
    contacts = (await db.scalars(select(CompanionContact).where(CompanionContact.status == "active"))).all()
    for contact in contacts:
        review = await db.scalar(
            select(ContactReview).where(ContactReview.committed_ref == contact.origin_review_token)
        ) if contact.origin_review_token else None
        if review is not None:
            continue
        confirmed = receipts(contact)
        contact.status = "unknown" if contact.transport_inflight else (
            "delivered" if confirmed else ("unknown" if contact.transport_started_at is not None else "cancelled")
        )
        contact.reason = "contact_policy_cutover"
        contact.finished_at = contact.lease_deadline = moment
        if contact.transport_started_at is not None:
            member = await db.get(CompanionMember, (contact.scope_id, contact.persona_key, contact.member_ref))
            if member is not None:
                member.last_contact_at = max(member.last_contact_at or contact.transport_started_at,
                                             contact.transport_started_at)
