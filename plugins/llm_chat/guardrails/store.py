"""Private SQLite counters and review records; none of these rows can replay a send."""

from __future__ import annotations

import asyncio
from datetime import date, datetime
from collections.abc import Callable

from sqlalchemy import BigInteger, Index, Text, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Mapped, DeclarativeBase, mapped_column

from ..db import session, transaction

GroupKey = tuple[str, str, str]
SessionFactory = Callable[[], AsyncSession]


class _Base(DeclarativeBase):
    # This store owns its tables; keep them out of Entari's automatic DDL and migrations.
    pass


class _DailyUsage(_Base):
    __tablename__ = "chat_group_daily_usage"

    platform: Mapped[str] = mapped_column(primary_key=True)
    account: Mapped[str] = mapped_column(primary_key=True)
    channel: Mapped[str] = mapped_column(primary_key=True)
    utc_day: Mapped[date] = mapped_column(primary_key=True)
    tokens: Mapped[int] = mapped_column(BigInteger)


class ReviewRecord(_Base):
    __tablename__ = "chat_group_delivery_reviews"
    __table_args__ = (Index("ix_chat_group_reviews_created", "created_at", "ref"),)

    ref: Mapped[str] = mapped_column(primary_key=True)
    instance: Mapped[str]
    platform: Mapped[str]
    account: Mapped[str]
    channel: Mapped[str]
    source_id: Mapped[str]
    text: Mapped[str] = mapped_column(Text)
    image_count: Mapped[int]
    editable: Mapped[bool]
    created_at: Mapped[datetime]
    expires_at: Mapped[datetime]
    updated_at: Mapped[datetime]
    status: Mapped[str]
    action: Mapped[str | None]
    replacement: Mapped[str | None] = mapped_column(Text)


class GuardrailStore:
    def __init__(self, instance: str, session_factory: SessionFactory | None = None) -> None:
        self.instance = instance
        self.factory = session_factory
        self._ready = False
        self._initializing = asyncio.Lock()

    async def open(self, now: datetime) -> None:
        if self._ready:
            return
        async with self._initializing:
            if self._ready:
                return
            async with transaction(self.factory) as db:
                connection = await db.connection()
                await connection.run_sync(_Base.metadata.create_all)
                await db.execute(update(ReviewRecord).where(ReviewRecord.status.in_(("pending", "approved"))).values(
                    status="interrupted", updated_at=now,
                ))
                await db.execute(update(ReviewRecord).where(ReviewRecord.status == "sending").values(
                    status="unknown", updated_at=now,
                ))
            self._ready = True

    async def tokens(self, key: GroupKey, day: date) -> int:
        async with session(self.factory) as db:
            usage = await db.get(_DailyUsage, (*key, day))
            return usage.tokens if usage is not None else 0

    async def add_tokens(self, key: GroupKey, day: date, tokens: int) -> None:
        async with transaction(self.factory) as db:
            usage = await db.get(_DailyUsage, (*key, day))
            if usage is None:
                db.add(_DailyUsage(platform=key[0], account=key[1], channel=key[2], utc_day=day, tokens=tokens))
            else:
                usage.tokens += tokens

    async def create_review(self, row: ReviewRecord) -> None:
        async with transaction(self.factory) as db:
            db.add(row)

    async def transition(
        self, ref: str, expected: tuple[str, ...], status: str, now: datetime, *,
        action: str | None = None, replacement: str | None = None,
    ) -> bool:
        values = {"status": status, "updated_at": now}
        if action is not None:
            values.update(action=action, replacement=replacement)
        async with transaction(self.factory) as db:
            result = await db.execute(update(ReviewRecord).where(
                ReviewRecord.ref == ref, ReviewRecord.instance == self.instance, ReviewRecord.status.in_(expected),
            ).values(**values))
            return result.rowcount == 1

    async def reviews(self, *, offset: int, limit: int, active_only: bool) -> list[ReviewRecord]:
        statement = select(ReviewRecord)
        if active_only:
            statement = statement.where(ReviewRecord.status == "pending", ReviewRecord.instance == self.instance)
        async with session(self.factory) as db:
            return list((await db.scalars(statement.order_by(ReviewRecord.created_at.desc(), ReviewRecord.ref.desc())
                                          .offset(offset).limit(limit))).all())
