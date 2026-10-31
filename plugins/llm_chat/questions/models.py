"""Additive native ORM records for suspended, member-bound work."""

from __future__ import annotations

from secrets import token_hex
from datetime import datetime

from sqlalchemy import Text, Index, UniqueConstraint
from entari_plugin_database import Base, Mapped, mapped_column


def _ref(prefix: str) -> str:
    return f"{prefix}_{token_hex(16)}"


class QuestionTask(Base):
    __tablename__ = "chat_question_tasks"
    id: Mapped[int] = mapped_column(primary_key=True)
    task_ref: Mapped[str] = mapped_column(unique=True, default=lambda: _ref("task"))
    scope_id: Mapped[int] = mapped_column(index=True)
    session_id: Mapped[int] = mapped_column(index=True)
    user_id: Mapped[str]
    platform_user_id: Mapped[str]
    original_turn_id: Mapped[int]
    original_work: Mapped[str] = mapped_column(Text)
    authorized_work: Mapped[str] = mapped_column(Text, default="")
    persona_key: Mapped[str]
    persona_hash: Mapped[str]
    status: Mapped[str] = mapped_column(default="running")
    checkpoint_json: Mapped[str] = mapped_column(Text, default="{}")
    revision: Mapped[int] = mapped_column(default=1)
    created_at: Mapped[datetime] = mapped_column(default=datetime.utcnow)
    updated_at: Mapped[datetime] = mapped_column(default=datetime.utcnow)


class PendingQuestion(Base):
    __tablename__ = "chat_pending_questions"
    __table_args__ = (
        UniqueConstraint("source_turn_id", name="uq_chat_question_source_turn"),
        UniqueConstraint("scope_id", "platform_user_id", "source_message_id", name="uq_chat_question_source_native"),
        Index("ix_chat_question_scope_owner_status", "scope_id", "user_id", "status"),
    )
    id: Mapped[int] = mapped_column(primary_key=True)
    question_ref: Mapped[str] = mapped_column(unique=True, default=lambda: _ref("question"))
    task_ref: Mapped[str] = mapped_column(index=True)
    scope_id: Mapped[int] = mapped_column(index=True)
    session_id: Mapped[int] = mapped_column(index=True)
    user_id: Mapped[str]
    platform_user_id: Mapped[str]
    source_turn_id: Mapped[int]
    source_message_id: Mapped[str | None] = mapped_column(default=None)
    resume_turn_id: Mapped[int | None] = mapped_column(default=None)
    status: Mapped[str] = mapped_column(default="intent")
    text: Mapped[str] = mapped_column(Text)
    options_json: Mapped[str] = mapped_column(Text, default="[]")
    allow_free_text: Mapped[bool] = mapped_column(default=True)
    receipts_json: Mapped[str] = mapped_column(Text, default="[]")
    answer_text: Mapped[str] = mapped_column(Text, default="")
    selected_option: Mapped[str] = mapped_column(default="")
    answer_has_image: Mapped[bool] = mapped_column(default=False)
    answer_message_id: Mapped[str] = mapped_column(default="")
    answer_source_revision: Mapped[str] = mapped_column(default="")
    answer_journal_source_json: Mapped[str] = mapped_column(Text, default="{}")
    revision: Mapped[int] = mapped_column(default=1)
    created_at: Mapped[datetime] = mapped_column(default=datetime.utcnow)
    expires_at: Mapped[datetime]
    answered_at: Mapped[datetime | None] = mapped_column(default=None)
    updated_at: Mapped[datetime] = mapped_column(default=datetime.utcnow)


class QuestionAnswer(Base):
    __tablename__ = "chat_question_answers"
    __table_args__ = (
        UniqueConstraint("scope_id", "platform_user_id", "message_id", name="uq_chat_question_answer_native"),
    )
    id: Mapped[int] = mapped_column(primary_key=True)
    question_ref: Mapped[str] = mapped_column(index=True)
    scope_id: Mapped[int] = mapped_column(index=True)
    user_id: Mapped[str]
    platform_user_id: Mapped[str]
    message_id: Mapped[str]
    source_revision: Mapped[str]
    answer_text: Mapped[str] = mapped_column(Text)
    selected_option: Mapped[str] = mapped_column(default="")
    answer_has_image: Mapped[bool] = mapped_column(default=False)
    status: Mapped[str] = mapped_column(default="accepted")
    created_at: Mapped[datetime] = mapped_column(default=datetime.utcnow)


OWNED_TABLES = (QuestionTask.__table__, PendingQuestion.__table__, QuestionAnswer.__table__)
