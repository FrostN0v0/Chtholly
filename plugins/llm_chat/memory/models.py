"""Fact-memory ownership and immutable per-author evidence, independent of affect."""

from datetime import datetime

from sqlalchemy import Index, LargeBinary, Text
from entari_plugin_database import Base, Mapped, mapped_column


class MemoryOwner(Base):
    __tablename__ = "chat_memory_owners"
    user_id: Mapped[str] = mapped_column(primary_key=True)
    channel_id: Mapped[str] = mapped_column(primary_key=True)
    revision: Mapped[int] = mapped_column(default=0)
    claim_ref: Mapped[str] = mapped_column(default="")
    updated_at: Mapped[datetime] = mapped_column(default=datetime.utcnow)


class MemoryEvidence(Base):
    __tablename__ = "chat_memory_evidence"
    __table_args__ = (
        Index("ix_chat_memory_evidence_owner_status", "user_id", "channel_id", "status", "turn_id"),
    )
    turn_id: Mapped[int] = mapped_column(primary_key=True)
    subject_user_id: Mapped[str] = mapped_column(primary_key=True)
    user_id: Mapped[str]
    channel_id: Mapped[str]
    persona_prompt: Mapped[str] = mapped_column(Text)
    payload_json: Mapped[str] = mapped_column(Text)
    event_id: Mapped[int | None] = mapped_column(default=None)
    status: Mapped[str] = mapped_column(default="pending")
    extraction_ref: Mapped[str] = mapped_column(default="")
    attempts: Mapped[int] = mapped_column(default=0)
    queued_at: Mapped[datetime] = mapped_column(default=datetime.utcnow)
    claimed_at: Mapped[datetime | None] = mapped_column(default=None)
    finished_at: Mapped[datetime | None] = mapped_column(default=None)
    error: Mapped[str] = mapped_column(default="")


class MemoryProvenance(Base):
    """Source chronology is independent of memory insertion or reinforcement time."""

    __tablename__ = "chat_memory_provenance"
    record_kind: Mapped[str] = mapped_column(primary_key=True)
    record_id: Mapped[int] = mapped_column(primary_key=True)
    temporal_kind: Mapped[str] = mapped_column(default="unknown")
    origin_json: Mapped[str] = mapped_column(Text, default="[]")
    support_json: Mapped[str] = mapped_column(Text, default="[]")


class RelationshipObservation(Base):
    """One bounded interaction signal tied to a single exact native input version."""

    __tablename__ = "chat_rapport_observations"
    __table_args__ = (
        Index("ix_chat_rapport_member", "scope_id", "member_id", "persona_key", "occurred_at"),
    )
    message_id: Mapped[int] = mapped_column(primary_key=True)
    axis: Mapped[str] = mapped_column(primary_key=True)
    version_id: Mapped[int]
    turn_id: Mapped[int]
    scope_id: Mapped[int]
    member_id: Mapped[str]
    persona_key: Mapped[str]
    occurred_at: Mapped[str] = mapped_column(index=True)
    fingerprint: Mapped[bytes] = mapped_column(LargeBinary)
    value: Mapped[int]
    knowledge_id: Mapped[int | None] = mapped_column(default=None, index=True)
    knowledge_revision: Mapped[int | None] = mapped_column(default=None)


OWNED_TABLES = (
    MemoryOwner.__table__, MemoryEvidence.__table__, MemoryProvenance.__table__, RelationshipObservation.__table__,
)
