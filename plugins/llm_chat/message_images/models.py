"""Disposable cache metadata, without protocol locators or model-visible resources."""

from datetime import datetime

from sqlalchemy import Index
from entari_plugin_database import Base, Mapped, mapped_column


class MessageImageCacheEntry(Base):
    __tablename__ = "chat_message_image_cache"
    __table_args__ = (
        Index("ix_chat_message_image_cache_lru", "last_access_at"),
        Index("ix_chat_message_image_cache_expiry", "expires_at"),
        Index("ix_chat_message_image_cache_digest", "digest"),
    )
    scope_id: Mapped[int] = mapped_column(primary_key=True)
    message_ref: Mapped[str] = mapped_column(primary_key=True)
    source_revision: Mapped[int] = mapped_column(primary_key=True)
    image_index: Mapped[int] = mapped_column(primary_key=True)
    digest: Mapped[str]
    mime: Mapped[str]
    byte_count: Mapped[int]
    created_at: Mapped[datetime]
    expires_at: Mapped[datetime]
    last_access_at: Mapped[datetime]
