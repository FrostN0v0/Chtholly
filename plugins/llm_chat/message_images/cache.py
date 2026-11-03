"""Bounded, disposable exact-byte cache. Callers retain all source authorization."""

from __future__ import annotations

from typing import Protocol, TypeAlias
import asyncio
from pathlib import Path
from weakref import WeakValueDictionary
from datetime import UTC, datetime, timedelta
from contextlib import AbstractAsyncContextManager
from collections import Counter
from dataclasses import dataclass
from collections.abc import Callable

from sqlalchemy import delete, select
from entari_plugin_database import get_session
from sqlalchemy.ext.asyncio import AsyncSession

from .models import MessageImageCacheEntry as Entry
from .source import MessageImageSource
from .filesystem import cache_root, reconcile_blobs
from ..image_resources.blobs import blob_path, read_blob, write_blob, describe_bytes

SessionFactory: TypeAlias = Callable[[], AbstractAsyncContextManager[AsyncSession]]
CacheKey: TypeAlias = tuple[int, str, int, int]
_LOCKS: WeakValueDictionary[Path, asyncio.Lock] = WeakValueDictionary()


class BlobWriter(Protocol):
    def __call__(self, data: bytes, digest: str, *, root: Path) -> None: ...


class MessageImageCacheError(RuntimeError):
    """Static cache failure without storage paths, identifiers, or protocol data."""


@dataclass(frozen=True, slots=True)
class MessageImageCacheLimits:
    ttl: timedelta = timedelta(days=7)
    scope_bytes: int = 64 * 1024 * 1024
    scope_entries: int = 512
    global_bytes: int = 256 * 1024 * 1024
    global_entries: int = 4096

    def __post_init__(self) -> None:
        if (
            self.ttl <= timedelta(0)
            or min(self.scope_bytes, self.scope_entries, self.global_bytes, self.global_entries) < 0
        ):
            raise ValueError("Invalid message image cache limits")


@dataclass(frozen=True, slots=True)
class _Record:
    key: CacheKey
    digest: str
    byte_count: int
    expires_at: datetime


def _key(source: MessageImageSource) -> CacheKey:
    return source.scope_id, source.message_ref, source.revision, source.index


def _lock(root: Path) -> asyncio.Lock:
    lock = _LOCKS.get(root)
    if lock is None:
        lock = _LOCKS[root] = asyncio.Lock()
    return lock


def _trim(rows: list[_Record], limits: MessageImageCacheLimits, now: datetime) -> list[_Record]:
    retained = [row for row in rows if row.expires_at > now and row.byte_count > 0]
    counts = Counter(row.key[0] for row in retained)
    sizes: Counter[int] = Counter()
    refs = Counter(row.digest for row in retained)
    blob_sizes = {row.digest: row.byte_count for row in retained}
    for row in retained:
        sizes[row.key[0]] += row.byte_count
    global_size = sum(blob_sizes.values())
    result = []
    total = len(retained)
    for row in retained:
        scope = row.key[0]
        if (
            counts[scope] > limits.scope_entries
            or sizes[scope] > limits.scope_bytes
            or total > limits.global_entries
            or global_size > limits.global_bytes
        ):
            counts[scope] -= 1
            sizes[scope] -= row.byte_count
            total -= 1
            refs[row.digest] -= 1
            if refs[row.digest] == 0:
                global_size -= blob_sizes[row.digest]
        else:
            result.append(row)
    return result


class MessageImageCache:
    def __init__(
        self,
        *,
        session_factory: SessionFactory | None = None,
        root: Path | None = None,
        limits: MessageImageCacheLimits | None = None,
        clock: Callable[[], datetime] | None = None,
        blob_writer: BlobWriter | None = None,
    ) -> None:
        self._factory = session_factory or get_session
        self._root = root
        self._limits = limits or MessageImageCacheLimits()
        self._clock = clock or datetime.utcnow
        self._write_blob = blob_writer or write_blob
        self._initialized = False

    def _now(self) -> datetime:
        value = self._clock()
        return value.astimezone(UTC).replace(tzinfo=None) if value.tzinfo else value

    async def _create_tables(self) -> None:
        if not self._initialized:
            async with self._factory() as db:
                connection = await db.connection()
                await connection.run_sync(lambda conn: Entry.metadata.create_all(conn, tables=[Entry.__table__]))
                await db.commit()
            self._initialized = True

    async def _records(self) -> list[_Record]:
        async with self._factory() as db:
            rows = await db.execute(
                select(
                    Entry.scope_id,
                    Entry.message_ref,
                    Entry.source_revision,
                    Entry.image_index,
                    Entry.digest,
                    Entry.byte_count,
                    Entry.expires_at,
                ).order_by(
                    Entry.last_access_at,
                    Entry.created_at,
                    Entry.scope_id,
                    Entry.message_ref,
                    Entry.source_revision,
                    Entry.image_index,
                )
            )
            return [
                _Record(
                    (row.scope_id, row.message_ref, row.source_revision, row.image_index),
                    row.digest,
                    row.byte_count,
                    row.expires_at,
                )
                for row in rows
            ]

    async def _retain(self, rows: list[_Record], kept: list[_Record]) -> None:
        retained = {row.key for row in kept}
        removed = [row for row in rows if row.key not in retained]
        if removed:
            async with self._factory() as db:
                for row in removed:
                    await db.execute(
                        delete(Entry).where(
                            Entry.scope_id == row.key[0],
                            Entry.message_ref == row.key[1],
                            Entry.source_revision == row.key[2],
                            Entry.image_index == row.key[3],
                        )
                    )
                await db.commit()

    async def _maintain(self, root: Path) -> tuple[list[_Record], int]:
        rows = await self._records()
        kept = _trim(rows, self._limits, self._now())
        await self._retain(rows, kept)
        return kept, reconcile_blobs(root, {row.digest for row in kept})

    async def _recover(self, root: Path) -> None:
        try:
            rows = await self._records()
            reconcile_blobs(root, {row.digest for row in rows})
        except Exception:
            # A subsequent mutation must account for every retained file before writing.
            pass

    async def initialize(self) -> None:
        """Create only cache tables, expire metadata, and reconcile leftover files."""
        try:
            root = cache_root(self._root)
            async with _lock(root):
                await self._create_tables()
                await self._maintain(root)
        except Exception:
            raise MessageImageCacheError("Message image cache is unavailable") from None

    async def get(self, source: MessageImageSource) -> tuple[bytes, str] | None:
        try:
            root = cache_root(self._root)
            async with _lock(root):
                await self._create_tables()
                await self._maintain(root)
                async with self._factory() as db:
                    row = await db.get(Entry, _key(source))
                    if row is None:
                        return None
                    try:
                        data = read_blob(row.digest, row.mime, row.byte_count, root=root)
                    except (OSError, ValueError):
                        await db.execute(delete(Entry).where(Entry.digest == row.digest))
                        await db.commit()
                        await self._recover(root)
                        return None
                    mime = row.mime
                    row.last_access_at = self._now()
                    await db.commit()
                    return data, mime
        except Exception:
            raise MessageImageCacheError("Message image cache is unavailable") from None

    async def put(self, source: MessageImageSource, data: bytes) -> bool:
        """Return False on cache inability; already validated response bytes stay usable."""
        root = None
        try:
            digest, mime = describe_bytes(data)
            if source.index < 0 or source.index >= source.image_count:
                return False
            if len(data) > min(self._limits.scope_bytes, self._limits.global_bytes):
                return False
            root = cache_root(self._root)
            async with _lock(root):
                try:
                    await self._create_tables()
                    rows, disk_bytes = await self._maintain(root)
                    now = self._now()
                    candidate = _Record(_key(source), digest, len(data), now + self._limits.ttl)
                    proposed = [row for row in rows if row.key != candidate.key] + [candidate]
                    kept = _trim(proposed, self._limits, now)
                    if candidate not in kept:
                        return False
                    # Commit evictions before unlinking or writing; rollback cannot break old references.
                    await self._retain(rows, [row for row in kept if row.key != candidate.key])
                    disk_bytes = reconcile_blobs(root, {row.digest for row in kept if row.key != candidate.key})
                    path = blob_path(digest, root=root)
                    required = 0 if path.exists() else len(data)
                    if disk_bytes + required > self._limits.global_bytes:
                        return False
                    self._write_blob(data, digest, root=root)
                    async with self._factory() as db:
                        db.add(
                            Entry(
                                scope_id=source.scope_id,
                                message_ref=source.message_ref,
                                source_revision=source.revision,
                                image_index=source.index,
                                digest=digest,
                                mime=mime,
                                byte_count=len(data),
                                created_at=now,
                                expires_at=now + self._limits.ttl,
                                last_access_at=now,
                            )
                        )
                        await db.commit()
                    return True
                except asyncio.CancelledError:
                    await self._recover(root)
                    raise
                except Exception:
                    await self._recover(root)
                    return False
        except Exception:
            return False

    async def invalidate(self, source: MessageImageSource) -> None:
        """Drop all image indices for precisely this scope/message/source revision."""
        await self.invalidate_message(source.scope_id, source.message_ref, source.revision)

    async def invalidate_message(self, scope_id: int, message_ref: str, revision: int) -> None:
        """Purge a stale version even when its source can no longer be authorized."""
        try:
            root = cache_root(self._root)
            async with _lock(root):
                await self._create_tables()
                async with self._factory() as db:
                    await db.execute(
                        delete(Entry).where(
                            Entry.scope_id == scope_id,
                            Entry.message_ref == message_ref,
                            Entry.source_revision == revision,
                        )
                    )
                    await db.commit()
                await self._maintain(root)
        except Exception:
            raise MessageImageCacheError("Message image cache is unavailable") from None
