"""Historical companion rows, excluded from the live database schema."""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import Text
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class LegacyCompanionBase(DeclarativeBase):
    """Archive mappings are never created by production startup."""


class CompanionMode(LegacyCompanionBase):
    __tablename__ = "chat_companion_modes"
    scope_id: Mapped[int] = mapped_column(primary_key=True)
    mode: Mapped[str] = mapped_column(default="normal")
    revision: Mapped[int] = mapped_column(default=0)
    persona_key: Mapped[str]
    context_revision: Mapped[int] = mapped_column(default=0)
    next_review_at: Mapped[datetime | None] = mapped_column(default=None)
    review_token: Mapped[str | None] = mapped_column(default=None)
    review_deadline: Mapped[datetime | None] = mapped_column(default=None)
    updated_at: Mapped[datetime]


class CompanionMember(LegacyCompanionBase):
    __tablename__ = "chat_companion_members"
    scope_id: Mapped[int] = mapped_column(primary_key=True)
    persona_key: Mapped[str] = mapped_column(primary_key=True)
    member_ref: Mapped[str] = mapped_column(primary_key=True)
    user_id: Mapped[str]
    platform_user_id: Mapped[str]
    display_name: Mapped[str] = mapped_column(default="")
    version: Mapped[int] = mapped_column(default=0)
    last_turn_id: Mapped[int] = mapped_column(default=0)
    last_user_at: Mapped[datetime]
    last_contact_at: Mapped[datetime | None] = mapped_column(default=None)


class CompanionChatEvidence(LegacyCompanionBase):
    __tablename__ = "chat_companion_chat_evidence"
    scope_id: Mapped[int] = mapped_column(primary_key=True)
    persona_key: Mapped[str] = mapped_column(primary_key=True)
    turn_id: Mapped[int] = mapped_column(primary_key=True)
    member_ref: Mapped[str] = mapped_column(primary_key=True)
    received_at: Mapped[datetime]


class CompanionReview(LegacyCompanionBase):
    __tablename__ = "chat_companion_reviews"
    lease_token: Mapped[str] = mapped_column(primary_key=True)
    scope_id: Mapped[int]
    persona_key: Mapped[str]
    mode_revision: Mapped[int]
    context_revision: Mapped[int]
    life_version: Mapped[int]
    lease_deadline: Mapped[datetime]
    budget_day: Mapped[str]
    status: Mapped[str] = mapped_column(default="active")
    reason: Mapped[str] = mapped_column(Text, default="")
    started_at: Mapped[datetime]
    finished_at: Mapped[datetime | None] = mapped_column(default=None)
    committed_life_version: Mapped[int | None] = mapped_column(default=None)
    contact_proposal_json: Mapped[str | None] = mapped_column(Text, default=None)


class ContactReview(LegacyCompanionBase):
    __tablename__ = "chat_contact_reviews"
    lease_token: Mapped[str] = mapped_column(primary_key=True)
    scope_id: Mapped[int]
    persona_key: Mapped[str]
    policy_revision: Mapped[int]
    context_revision: Mapped[int]
    lease_deadline: Mapped[datetime]
    budget_day: Mapped[str]
    status: Mapped[str] = mapped_column(default="active")
    reason: Mapped[str] = mapped_column(Text, default="")
    started_at: Mapped[datetime]
    finished_at: Mapped[datetime | None] = mapped_column(default=None)
    committed_ref: Mapped[str | None] = mapped_column(default=None)
    proposal_json: Mapped[str | None] = mapped_column(Text, default=None)
    proposal_digest: Mapped[str | None] = mapped_column(default=None)


class CompanionContact(LegacyCompanionBase):
    __tablename__ = "chat_companion_contacts"
    attempt_ref: Mapped[str] = mapped_column(primary_key=True)
    scope_id: Mapped[int]
    persona_key: Mapped[str]
    policy_revision: Mapped[int] = mapped_column("mode_revision")
    context_revision: Mapped[int]
    origin_review_token: Mapped[str]
    member_ref: Mapped[str]
    member_version: Mapped[int]
    user_id: Mapped[str]
    platform_user_id: Mapped[str]
    display_name: Mapped[str]
    proposal_key: Mapped[str]
    identity: Mapped[str]
    proposal_json: Mapped[str] = mapped_column(Text)
    limits_json: Mapped[str] = mapped_column(Text)
    previous_contact_at: Mapped[datetime | None] = mapped_column(default=None)
    budget_day: Mapped[str]
    lease_token: Mapped[str]
    lease_deadline: Mapped[datetime]
    turn_id: Mapped[int | None] = mapped_column(default=None)
    status: Mapped[str] = mapped_column(default="active")
    reason: Mapped[str] = mapped_column(Text, default="")
    transport_started_at: Mapped[datetime | None] = mapped_column(default=None)
    transport_inflight: Mapped[bool] = mapped_column(default=False)
    confirmed_receipts_json: Mapped[str] = mapped_column(Text, default="[]")
    created_at: Mapped[datetime]
    finished_at: Mapped[datetime | None] = mapped_column(default=None)
