"""Persist independent participation and autonomous-contact permissions."""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import CheckConstraint, Index
from entari_plugin_database import Base, Mapped, mapped_column


class ScopePolicy(Base):
    __tablename__ = "chat_scope_policies"
    __table_args__ = (
        CheckConstraint("participation IN ('directed', 'followup', 'ambient')", name="ck_scope_participation"),
        Index("ix_scope_contact_review_due", "proactive_contact", "next_review_at"),
    )
    scope_id: Mapped[int] = mapped_column(primary_key=True)
    participation: Mapped[str]
    proactive_contact: Mapped[bool] = mapped_column(default=False)
    revision: Mapped[int] = mapped_column(default=0)
    persona_key: Mapped[str]
    context_revision: Mapped[int] = mapped_column(default=0)
    next_review_at: Mapped[datetime | None] = mapped_column(default=None)
    review_token: Mapped[str | None] = mapped_column(default=None)
    review_deadline: Mapped[datetime | None] = mapped_column(default=None)
    updated_at: Mapped[datetime] = mapped_column(default=datetime.utcnow)
