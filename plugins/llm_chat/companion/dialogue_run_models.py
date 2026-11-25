"""Foreground ambient/contact claims, separate from retired alarm history."""
from __future__ import annotations
from datetime import datetime
from entari_plugin_database import Base, Mapped, mapped_column


class DialogueRun(Base):
    __tablename__ = "chat_dialogue_runs"
    scope_id: Mapped[int] = mapped_column(primary_key=True)
    policy_revision: Mapped[int]
    persona_key: Mapped[str]
    revision: Mapped[int] = mapped_column(default=0)
    run_token: Mapped[str | None] = mapped_column(default=None)
    status: Mapped[str] = mapped_column(default="idle")
    confirmed_deliveries: Mapped[int] = mapped_column(default=0)
    updated_at: Mapped[datetime] = mapped_column(default=datetime.utcnow)


OWNED_TABLES = (DialogueRun.__table__,)
