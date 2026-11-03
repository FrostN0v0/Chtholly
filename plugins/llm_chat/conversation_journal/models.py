"""Administrative message observations; deliberately separate from LLM history."""

from __future__ import annotations

from secrets import token_hex
from datetime import datetime

from sqlalchemy import Text, Index, UniqueConstraint
from entari_plugin_database import Base, Mapped, mapped_column


def _ref(prefix: str) -> str:
    return prefix + "_" + token_hex(12)


class JournalCollectionState(Base):
    __tablename__ = "chat_journal_collection"
    id: Mapped[int] = mapped_column(primary_key=True)
    started_at: Mapped[datetime] = mapped_column(default=datetime.utcnow)
    last_observed_at: Mapped[datetime | None] = mapped_column(default=None)
    instance_id: Mapped[str]
    gaps_json: Mapped[str] = mapped_column(Text, default="[]")


class JournalMessage(Base):
    __tablename__ = "chat_journal_messages"
    __table_args__ = (
        UniqueConstraint("scope_id", "native_message_id", name="uq_chat_journal_native_message"),
        Index("ix_chat_journal_message_session_time", "receive_session_id", "created_at", "id"),
        Index("ix_chat_journal_message_scope_receive", "scope_id", "receive_session_id"),
        Index("ix_chat_journal_message_scope_time", "scope_id", "created_at", "message_ref"),
    )
    id: Mapped[int] = mapped_column(primary_key=True)
    message_ref: Mapped[str] = mapped_column(unique=True, default=lambda: _ref("message"))
    scope_id: Mapped[int] = mapped_column(index=True)
    receive_session_id: Mapped[int | None] = mapped_column(default=None, index=True)
    native_message_id: Mapped[str]
    direction: Mapped[str]
    speaker_id: Mapped[str] = mapped_column(default="")
    speaker_name: Mapped[str] = mapped_column(default="")
    revision: Mapped[int] = mapped_column(default=0)
    version: Mapped[int] = mapped_column(default=0)
    created_at: Mapped[datetime] = mapped_column(default=datetime.utcnow)
    observed_at: Mapped[datetime] = mapped_column(default=datetime.utcnow)


class JournalMessageVersion(Base):
    __tablename__ = "chat_journal_message_versions"
    __table_args__ = (UniqueConstraint("message_id", "version", name="uq_chat_journal_message_version"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    message_id: Mapped[int] = mapped_column(index=True)
    version: Mapped[int]
    fingerprint: Mapped[str] = mapped_column(index=True)
    observation_kind: Mapped[str] = mapped_column(default="create")
    content: Mapped[str] = mapped_column(Text, default="")
    content_available: Mapped[bool] = mapped_column(default=True)
    image_count: Mapped[int] = mapped_column(default=0)
    reply_to_native_id: Mapped[str] = mapped_column(default="")
    deleted: Mapped[bool] = mapped_column(default=False)
    edited: Mapped[bool] = mapped_column(default=False)
    no_save: Mapped[bool] = mapped_column(default=False)
    observed_at: Mapped[datetime] = mapped_column(default=datetime.utcnow)


class JournalTurnSource(Base):
    __tablename__ = "chat_journal_turn_sources"
    __table_args__ = (
        UniqueConstraint("turn_id", "message_id", "version_id", "event_id", name="uq_chat_journal_turn_source"),
        Index("ix_chat_journal_turn_source_session", "session_id", "message_id"),
    )
    id: Mapped[int] = mapped_column(primary_key=True)
    turn_id: Mapped[int] = mapped_column(index=True)
    session_id: Mapped[int] = mapped_column(index=True)
    message_id: Mapped[int] = mapped_column(index=True)
    version_id: Mapped[int]
    event_id: Mapped[int | None] = mapped_column(default=None)
    relation: Mapped[str] = mapped_column(default="input")


class JournalReceiptBinding(Base):
    """Order-independent native receipt/event join, never a send/retry queue."""

    __tablename__ = "chat_journal_receipt_bindings"
    __table_args__ = (
        UniqueConstraint("event_id", "native_message_id", name="uq_chat_journal_receipt_event"),
        Index("ix_chat_journal_receipt_native", "scope_id", "native_message_id"),
    )
    id: Mapped[int] = mapped_column(primary_key=True)
    scope_id: Mapped[int]
    turn_id: Mapped[int] = mapped_column(index=True)
    session_id: Mapped[int]
    event_id: Mapped[int]
    native_message_id: Mapped[str]
    fingerprint: Mapped[str]


class JournalAdmission(Base):
    __tablename__ = "chat_journal_admissions"
    id: Mapped[int] = mapped_column(primary_key=True)
    decision_ref: Mapped[str] = mapped_column(unique=True, default=lambda: _ref("decision"))
    scope_id: Mapped[int] = mapped_column(index=True)
    mode_revision: Mapped[int] = mapped_column(default=0)
    status: Mapped[str]
    raw_score: Mapped[float | None] = mapped_column(default=None)
    score: Mapped[float | None] = mapped_column(default=None)
    confidence: Mapped[float | None] = mapped_column(default=None)
    threshold: Mapped[float]
    admitted: Mapped[bool]
    fallback: Mapped[bool]
    started_at: Mapped[datetime]
    finished_at: Mapped[datetime]
    source_count: Mapped[int]
    sources_complete: Mapped[bool] = mapped_column(default=True)


class JournalAdmissionSource(Base):
    __tablename__ = "chat_journal_admission_sources"
    __table_args__ = (UniqueConstraint("decision_id", "position", name="uq_chat_journal_admission_position"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    decision_id: Mapped[int] = mapped_column(index=True)
    position: Mapped[int]
    native_message_id: Mapped[str] = mapped_column(default="")
    message_id: Mapped[int | None] = mapped_column(default=None, index=True)
    version_id: Mapped[int | None] = mapped_column(default=None)
    captured_version: Mapped[int | None] = mapped_column(default=None)
    receive_session_id: Mapped[int | None] = mapped_column(default=None)
    gap: Mapped[str] = mapped_column(default="")
