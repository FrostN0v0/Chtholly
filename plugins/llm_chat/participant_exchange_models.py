"""Durable member exchanges; live tasks remain owned by channel_turns."""
from __future__ import annotations

from datetime import datetime
from sqlalchemy import CheckConstraint
from entari_plugin_database import Base, Mapped, mapped_column


class ParticipantExchange(Base):
    __tablename__ = "chat_participant_exchanges"
    __table_args__ = (CheckConstraint("status IN ('closed','running','listening')", name="ck_participant_exchange_status"),)
    scope_id: Mapped[int] = mapped_column(primary_key=True)
    platform_user_id: Mapped[str] = mapped_column(primary_key=True)
    exchange_ref: Mapped[str]
    revision: Mapped[int] = mapped_column(default=0)
    policy_revision: Mapped[int]
    participation: Mapped[str]
    persona_key: Mapped[str]
    last_turn_id: Mapped[int | None] = mapped_column(default=None)
    status: Mapped[str] = mapped_column(default="closed")
    updated_at: Mapped[datetime] = mapped_column(default=datetime.utcnow)


OWNED_TABLES = (ParticipantExchange.__table__,)
