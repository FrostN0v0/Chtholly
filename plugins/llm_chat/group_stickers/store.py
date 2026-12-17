"""Group-only sticker blobs, revocable sightings, and durable drop limits."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from collections.abc import Awaitable, Callable

from sqlalchemy import Index, LargeBinary, delete, exists, func, select
from sqlalchemy.ext.asyncio import AsyncSession
from entari_plugin_database import Base, Mapped, mapped_column

from .config import GroupStickerSettings
from ..db import session, transaction

_MAX_SIGHTINGS_PER_STICKER = 64


class StickerImage(Base):
    __tablename__ = "llm_chat_sticker_images"

    scope: Mapped[str] = mapped_column(primary_key=True)
    digest: Mapped[str] = mapped_column(primary_key=True)
    tags: Mapped[str]
    data: Mapped[bytes] = mapped_column(LargeBinary)


class StickerSighting(Base):
    __tablename__ = "llm_chat_sticker_sightings"
    __table_args__ = (Index("ix_llm_sticker_sightings_author", "scope", "author_id"),)

    scope: Mapped[str] = mapped_column(primary_key=True)
    digest: Mapped[str] = mapped_column(primary_key=True)
    message_id: Mapped[str] = mapped_column(primary_key=True)
    author_id: Mapped[str]
    observed_at: Mapped[float]


class StickerDrop(Base):
    __tablename__ = "llm_chat_sticker_drops"

    scope: Mapped[str] = mapped_column(primary_key=True)
    day: Mapped[str]
    attempts: Mapped[int]
    last_at: Mapped[float]
    last_digest: Mapped[str]


@dataclass(frozen=True, slots=True)
class StickerCandidate:
    digest: str
    tags: str
    sightings: int


async def needs_classification(scope: str, digest: str, settings: GroupStickerSettings) -> bool | None:
    """True for a new blob, False for an existing blob, None at capacity."""
    async with session() as db:
        if await db.scalar(select(StickerImage.digest).filter_by(scope=scope, digest=digest)) is not None:
            return False
        count = await db.scalar(select(func.count()).select_from(StickerImage).filter_by(scope=scope))
        return True if (count or 0) < settings.max_entries else None


async def record_sighting(
    scope: str,
    digest: str,
    message_id: str,
    author_id: str,
    data: bytes,
    tags: str | None,
    observed_at: float,
    settings: GroupStickerSettings,
    valid: Callable[[AsyncSession], Awaitable[bool]],
) -> None:
    async with transaction() as db:
        if not await valid(db):
            return
        if await db.get(StickerSighting, (scope, digest, message_id)) is not None:
            return
        if await db.scalar(select(StickerImage.digest).filter_by(scope=scope, digest=digest)) is None:
            if tags is None:
                return
            count = await db.scalar(select(func.count()).select_from(StickerImage).filter_by(scope=scope))
            if (count or 0) >= settings.max_entries:
                return
            db.add(StickerImage(scope=scope, digest=digest, tags=tags, data=data))
        db.add(StickerSighting(
            scope=scope, digest=digest, message_id=message_id, author_id=author_id, observed_at=observed_at,
        ))
        await db.flush()
        excess = select(StickerSighting.message_id).filter_by(scope=scope, digest=digest).order_by(
            StickerSighting.observed_at.desc(), StickerSighting.message_id.desc(),
        ).offset(_MAX_SIGHTINGS_PER_STICKER)
        await db.execute(delete(StickerSighting).where(
            StickerSighting.scope == scope, StickerSighting.digest == digest, StickerSighting.message_id.in_(excess),
        ))


async def _remove_sources(db: AsyncSession, scope: str, predicate) -> None:
    statement = delete(StickerSighting).where(StickerSighting.scope == scope, predicate).returning(StickerSighting.digest)
    removed = set((await db.scalars(statement)).all())
    if removed:
        await db.execute(delete(StickerImage).where(
            StickerImage.scope == scope,
            StickerImage.digest.in_(removed),
            ~exists().where(StickerSighting.scope == StickerImage.scope, StickerSighting.digest == StickerImage.digest),
        ))


async def remove_message(scope: str, message_id: str) -> None:
    async with transaction() as db:
        await _remove_sources(db, scope, StickerSighting.message_id == message_id)


async def forget_sticker_member(db: AsyncSession, scope: str, author_id: str) -> None:
    """Share the privacy writer's transaction; keep only independently observed copies."""
    from .runtime import forget_sticker_activity

    forget_sticker_activity(scope, author_id)
    await _remove_sources(db, scope, StickerSighting.author_id == author_id)


async def candidates(scope: str, limit: int) -> list[StickerCandidate]:
    async with session() as db:
        count = func.count(StickerSighting.message_id)
        rows = (await db.execute(
            select(StickerImage.digest, StickerImage.tags, count).join(
                StickerSighting, (StickerSighting.scope == StickerImage.scope) & (StickerSighting.digest == StickerImage.digest),
            ).where(StickerImage.scope == scope).group_by(StickerImage.digest, StickerImage.tags)
            .order_by(count.desc(), StickerImage.digest).limit(limit)
        )).all()
    return [StickerCandidate(digest, tags, sightings) for digest, tags, sightings in rows]


async def image_bytes(scope: str, digest: str) -> bytes | None:
    async with session() as db:
        return await db.scalar(select(StickerImage.data).filter_by(scope=scope, digest=digest))


def _may_drop(state: StickerDrop | None, day: str, now: float, settings: GroupStickerSettings) -> bool:
    return settings.daily_drops > 0 and (state is None or (
        now - state.last_at >= settings.interval_seconds
        and (state.day != day or state.attempts < settings.daily_drops)
    ))


async def drop_status(scope: str, now: float, settings: GroupStickerSettings) -> tuple[bool, str]:
    day = datetime.fromtimestamp(now, UTC).date().isoformat()
    async with session() as db:
        state = await db.get(StickerDrop, scope)
        return _may_drop(state, day, now, settings), state.last_digest if state is not None else ""


async def claim_drop(scope: str, digest: str, now: float, settings: GroupStickerSettings) -> bytes | None:
    """Reserve a delivery attempt once; ambiguous transport outcomes are not retried."""
    day = datetime.fromtimestamp(now, UTC).date().isoformat()
    async with transaction() as db:
        state = await db.get(StickerDrop, scope)
        if not _may_drop(state, day, now, settings):
            return None
        data = await db.scalar(select(StickerImage.data).filter_by(scope=scope, digest=digest))
        if data is None:
            return None
        if state is None:
            db.add(StickerDrop(scope=scope, day=day, attempts=1, last_at=now, last_digest=digest))
        else:
            state.attempts = state.attempts + 1 if state.day == day else 1
            state.day, state.last_at, state.last_digest = day, now, digest
        return data
