"""Native ORM metadata for image work resources; never delivery capabilities."""

from datetime import datetime

from sqlalchemy import Index, UniqueConstraint
from entari_plugin_database import Base, Mapped, mapped_column


class ImageResourceBlob(Base):
    __tablename__ = "chat_image_resource_blobs"
    digest: Mapped[str] = mapped_column(primary_key=True)
    mime: Mapped[str]
    byte_count: Mapped[int]
    created_at: Mapped[datetime] = mapped_column(default=datetime.utcnow)


class ImageResource(Base):
    __tablename__ = "chat_image_resources"
    __table_args__ = (Index("ix_chat_image_resource_owner", "scope_id", "user_id", "created_at"),)
    resource_ref: Mapped[str] = mapped_column(primary_key=True)
    scope_id: Mapped[int] = mapped_column(index=True)
    user_id: Mapped[str]
    platform: Mapped[str]
    account_id: Mapped[str]
    channel_id: Mapped[str]
    actor_id: Mapped[str]
    digest: Mapped[str] = mapped_column(index=True)
    source: Mapped[str]
    produced: Mapped[bool] = mapped_column(default=False)
    source_message_id: Mapped[str] = mapped_column(default="")
    source_message_ref: Mapped[str] = mapped_column(default="", index=True)
    source_revision: Mapped[int] = mapped_column(default=0)
    source_cursor: Mapped[str] = mapped_column(default="")
    source_index: Mapped[int] = mapped_column(default=0)
    collection_allowed: Mapped[bool] = mapped_column(default=False)
    no_save: Mapped[bool] = mapped_column(default=False)
    revoked: Mapped[bool] = mapped_column(default=False)
    created_at: Mapped[datetime] = mapped_column(default=datetime.utcnow)
    expires_at: Mapped[datetime] = mapped_column(index=True)


class ImageResourceUse(Base):
    __tablename__ = "chat_image_resource_uses"
    __table_args__ = (UniqueConstraint("resource_ref", "turn_id", name="uq_chat_image_resource_turn"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    resource_ref: Mapped[str] = mapped_column(index=True)
    scope_id: Mapped[int] = mapped_column(index=True)
    user_id: Mapped[str]
    turn_id: Mapped[int] = mapped_column(index=True)
    task_ref: Mapped[str] = mapped_column(default="", index=True)
    required_role: Mapped[str] = mapped_column(default="")
