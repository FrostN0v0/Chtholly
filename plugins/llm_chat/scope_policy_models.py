"""Persist scope participation and host-observed channel kinds."""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import CheckConstraint
from entari_plugin_database import Base, Mapped, mapped_column


class ScopePolicy(Base):
    # The v1 table has legacy NOT NULL columns and is retained untouched.
    __tablename__ = "chat_scope_policies_v2"
    __table_args__ = (
        CheckConstraint("participation IN ('directed', 'followup')", name="ck_scope_participation_v2"),
    )
    scope_id: Mapped[int] = mapped_column(primary_key=True)
    participation: Mapped[str]
    revision: Mapped[int] = mapped_column(default=0)
    persona_key: Mapped[str]
    updated_at: Mapped[datetime] = mapped_column(default=datetime.utcnow)


class ScopeChannelKind(Base):
    __tablename__ = "chat_companion_scope_kinds"
    __table_args__ = (CheckConstraint("kind IN ('text', 'direct')", name="ck_companion_scope_kind"),)
    scope_id: Mapped[int] = mapped_column(primary_key=True)
    kind: Mapped[str]
