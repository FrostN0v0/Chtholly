"""Real SQLite/filesystem regressions for the disposable message image cache."""

from __future__ import annotations

import zlib
import struct
import asyncio
from hashlib import sha256
from pathlib import Path
from datetime import datetime, timedelta
from dataclasses import replace

import pytest
from sqlalchemy import func, select, inspect
from sqlalchemy.exc import SQLAlchemyError
from arclet.entari.config import EntariConfig
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

if not hasattr(EntariConfig, "instance"):
    EntariConfig.instance = EntariConfig.load(Path(__file__).resolve().parents[1] / "entari.full.example.yml")

from plugins.llm_chat.message_images.cache import (
    MessageImageCache,
    MessageImageCacheError,
    MessageImageCacheLimits,
)
from plugins.llm_chat.message_images.models import MessageImageCacheEntry
from plugins.llm_chat.message_images.source import MessageImageSource


def pixel(red: int, green: int, blue: int) -> bytes:
    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))

    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0))
        + chunk(b"IDAT", zlib.compress(bytes((0, red, green, blue))))
        + chunk(b"IEND", b"")
    )


RED, BLUE, GREEN = pixel(255, 0, 0), pixel(0, 0, 255), pixel(0, 255, 0)


def source(message: str = "message_one", **changes) -> MessageImageSource:
    original = MessageImageSource(
        scope_id=1,
        message_ref=message,
        revision=1,
        index=0,
        platform="test",
        account_id="bot",
        channel_id="room",
        native_message_id="native_one",
        speaker_id="speaker",
        direction="incoming",
        fingerprint="original",
        image_count=3,
        reply_to_native_id="",
    )
    return replace(original, **changes)


class Clock:
    def __init__(self) -> None:
        self.now = datetime(2026, 11, 3, 12)

    def __call__(self) -> datetime:
        return self.now

    def advance(self, **kwargs) -> None:
        self.now += timedelta(**kwargs)


@pytest.fixture
async def storage(tmp_path: Path):
    database = tmp_path / "cache.sqlite"
    engine = create_async_engine(f"sqlite+aiosqlite:///{database}")
    factory = async_sessionmaker(engine, expire_on_commit=False)
    root = tmp_path / "message-images"
    clock = Clock()

    def cache(**kwargs) -> MessageImageCache:
        return MessageImageCache(session_factory=factory, root=root, clock=clock, **kwargs)

    class Storage:
        async def count(self) -> int:
            async with factory() as db:
                return await db.scalar(select(func.count()).select_from(MessageImageCacheEntry))

        def files(self) -> list[Path]:
            return sorted(root.iterdir()) if root.exists() else []

    result = Storage()
    result.database, result.engine, result.factory = database, engine, factory
    result.root, result.clock, result.cache = root, clock, cache
    try:
        yield result
    finally:
        await engine.dispose()


async def test_initialization_creates_only_cache_table_and_first_put_is_ready(storage):
    cache = storage.cache()
    assert await cache.put(source(), RED)
    async with storage.engine.connect() as connection:
        names = await connection.run_sync(lambda conn: inspect(conn).get_table_names())
    assert names == ["chat_message_image_cache"]
    await cache.initialize()
    assert await cache.get(source()) == (RED, "image/png")


async def test_original_bytes_and_metadata_survive_engine_restart(storage):
    cache = storage.cache()
    original_time = storage.clock.now
    assert await cache.put(source(), RED)
    storage.clock.advance(hours=1)
    assert await cache.get(source()) == (RED, "image/png")
    async with storage.factory() as db:
        row = await db.get(MessageImageCacheEntry, (1, "message_one", 1, 0))
        assert row.digest == sha256(RED).hexdigest()
        assert row.mime == "image/png"
        assert row.byte_count == len(RED)
        assert row.created_at == original_time
        assert row.expires_at == original_time + timedelta(days=7)
        assert row.last_access_at == storage.clock.now
    await storage.engine.dispose()
    restarted_engine = create_async_engine(f"sqlite+aiosqlite:///{storage.database}")
    restarted_factory = async_sessionmaker(restarted_engine, expire_on_commit=True)
    try:
        restarted = MessageImageCache(
            session_factory=restarted_factory,
            root=storage.root,
            clock=storage.clock,
        )
        await restarted.initialize()
        assert await restarted.get(source()) == (RED, "image/png")
    finally:
        await restarted_engine.dispose()


@pytest.mark.parametrize(
    "changes",
    [
        {"scope_id": 2},
        {"revision": 2},
        {"index": 1},
        {"message_ref": "message_other"},
    ],
)
async def test_scope_message_revision_and_index_are_distinct_keys(storage, changes):
    cache = storage.cache()
    first = source()
    second = replace(first, **changes)
    assert await cache.put(first, RED)
    assert await cache.get(second) is None
    assert await cache.put(second, BLUE)
    assert await cache.get(first) == (RED, "image/png")
    assert await cache.get(second) == (BLUE, "image/png")
    assert await storage.count() == 2


async def test_ttl_is_absolute_and_expiry_removes_last_blob(storage):
    cache = storage.cache()
    assert await cache.put(source(), RED)
    storage.clock.advance(days=6)
    assert await cache.get(source()) == (RED, "image/png")
    storage.clock.advance(days=1)
    assert await cache.get(source()) is None
    assert await storage.count() == 0
    assert storage.files() == []


async def test_scope_entry_cap_evicts_lru_not_most_recently_read(storage):
    cache = storage.cache(limits=MessageImageCacheLimits(scope_entries=2))
    one, two, three = (source(f"message_{number}") for number in range(3))
    assert await cache.put(one, RED)
    storage.clock.advance(seconds=1)
    assert await cache.put(two, BLUE)
    storage.clock.advance(seconds=1)
    assert await cache.get(one) == (RED, "image/png")
    storage.clock.advance(seconds=1)
    assert await cache.put(three, GREEN)
    assert await cache.get(two) is None
    assert await cache.get(one) == (RED, "image/png")
    assert await cache.get(three) == (GREEN, "image/png")
    assert await storage.count() == 2


async def test_global_entry_cap_applies_across_scopes_and_counts_dedup_entries(storage):
    cache = storage.cache(limits=MessageImageCacheLimits(scope_entries=3, global_entries=3))
    one, two = source("message_one"), source("message_two")
    three, four = source("message_three", scope_id=2), source("message_four", scope_id=2)
    for item in (one, two, three):
        assert await cache.put(item, RED)
        storage.clock.advance(seconds=1)
    assert await cache.get(one) == (RED, "image/png")
    storage.clock.advance(seconds=1)
    assert await cache.put(four, RED)
    assert await cache.get(two) is None
    assert await cache.get(one) == (RED, "image/png")
    assert await cache.get(three) == (RED, "image/png")
    assert await cache.get(four) == (RED, "image/png")
    assert await storage.count() == 3
    assert len(storage.files()) == 1


async def test_scope_byte_cap_does_not_evict_another_scope(storage):
    cap = len(RED) + len(BLUE) - 1
    cache = storage.cache(limits=MessageImageCacheLimits(scope_bytes=cap))
    other = source("message_other", scope_id=2)
    assert await cache.put(other, GREEN)
    storage.clock.advance(seconds=1)
    assert await cache.put(source("message_one"), RED)
    storage.clock.advance(seconds=1)
    assert await cache.put(source("message_two"), BLUE)
    assert await cache.get(source("message_one")) is None
    assert await cache.get(source("message_two")) == (BLUE, "image/png")
    assert await cache.get(other) == (GREEN, "image/png")


async def test_global_byte_cap_evicts_oldest_and_reclaims_disk(storage):
    cap = max(len(RED) + len(BLUE), len(BLUE) + len(GREEN))
    cache = storage.cache(limits=MessageImageCacheLimits(global_bytes=cap))
    for number, data in enumerate((RED, BLUE, GREEN)):
        assert await cache.put(source(f"message_{number}", scope_id=number + 1), data)
        storage.clock.advance(seconds=1)
    assert await cache.get(source("message_0", scope_id=1)) is None
    assert await cache.get(source("message_1", scope_id=2)) == (BLUE, "image/png")
    assert await cache.get(source("message_2", scope_id=3)) == (GREEN, "image/png")
    assert sum(path.stat().st_size for path in storage.files()) <= cap
    assert await storage.count() == 2


async def test_dedup_shares_bytes_but_invalidation_is_revision_and_scope_bound(storage):
    cache = storage.cache(limits=MessageImageCacheLimits(global_bytes=len(RED)))
    sources = [source(), source(index=1), source(revision=2), source(scope_id=2)]
    for item in sources:
        assert await cache.put(item, RED)
    assert await storage.count() == 4
    assert len(storage.files()) == 1
    await cache.invalidate_message(1, "message_one", 1)
    assert await cache.get(sources[0]) is None
    assert await cache.get(sources[1]) is None
    assert await cache.get(sources[2]) == (RED, "image/png")
    assert await cache.get(sources[3]) == (RED, "image/png")
    assert len(storage.files()) == 1
    await cache.invalidate(sources[2])
    assert len(storage.files()) == 1
    await cache.invalidate(sources[3])
    assert await storage.count() == 0
    assert storage.files() == []


async def test_scope_byte_budget_charges_each_entry_even_when_deduplicated(storage):
    cache = storage.cache(limits=MessageImageCacheLimits(scope_bytes=len(RED)))
    assert await cache.put(source("message_old"), RED)
    storage.clock.advance(seconds=1)
    assert await cache.put(source("message_new"), RED)
    assert await cache.get(source("message_old")) is None
    assert await cache.get(source("message_new")) == (RED, "image/png")
    assert await storage.count() == 1
    assert len(storage.files()) == 1


async def test_oversize_invalid_and_out_of_range_puts_do_not_create_metadata(storage):
    cache = storage.cache(limits=MessageImageCacheLimits(scope_bytes=len(RED) - 1))
    assert not await cache.put(source(), RED)
    assert not await cache.put(source(), b"not an image")
    assert not await cache.put(source(index=-1), BLUE)
    assert not await cache.put(source(index=3), BLUE)
    await cache.initialize()
    assert await storage.count() == 0
    assert storage.files() == []


async def test_failed_blob_write_rolls_back_metadata_and_cleans_partial_file(storage):
    def interrupted(data: bytes, digest: str, *, root: Path) -> None:
        (root / f".{digest}.interrupted.tmp").write_bytes(data[:12])
        raise OSError("https://private.invalid/token?secret=value")

    cache = storage.cache(blob_writer=interrupted)
    assert not await cache.put(source(), RED)
    assert await storage.count() == 0
    assert storage.files() == []
    assert await storage.cache().get(source()) is None


@pytest.mark.parametrize("incoming", [RED, BLUE])
async def test_failed_insert_preserves_existing_references_and_cleans_new_blob(storage, incoming):
    good = storage.cache()
    assert await good.put(source(), RED)

    class FailedInsertSession(AsyncSession):
        async def commit(self) -> None:
            if any(isinstance(row, MessageImageCacheEntry) for row in self.new):
                raise SQLAlchemyError("private database path and credentials")
            await super().commit()

    factory = async_sessionmaker(storage.engine, class_=FailedInsertSession, expire_on_commit=False)
    failing = MessageImageCache(session_factory=factory, root=storage.root, clock=storage.clock)
    assert not await failing.put(source("message_failed"), incoming)
    assert await good.get(source("message_failed")) is None
    assert await good.get(source()) == (RED, "image/png")
    assert await storage.count() == 1
    assert [path.name for path in storage.files()] == [sha256(RED).hexdigest()]


async def test_failed_eviction_transaction_keeps_previous_metadata_and_blob(storage):
    good = storage.cache()
    assert await good.put(source(), RED)

    class FailedDeleteSession(AsyncSession):
        reject_commit = False

        async def execute(self, statement, *args, **kwargs):
            result = await super().execute(statement, *args, **kwargs)
            if getattr(statement, "is_delete", False):
                self.reject_commit = True
            return result

        async def commit(self) -> None:
            if self.reject_commit:
                raise SQLAlchemyError("private database path")
            await super().commit()

    factory = async_sessionmaker(storage.engine, class_=FailedDeleteSession, expire_on_commit=False)
    failing = MessageImageCache(
        session_factory=factory,
        root=storage.root,
        clock=storage.clock,
        limits=MessageImageCacheLimits(scope_entries=1),
    )
    assert not await failing.put(source("message_failed"), BLUE)
    assert await good.get(source()) == (RED, "image/png")
    assert await good.get(source("message_failed")) is None
    assert await storage.count() == 1
    assert [path.name for path in storage.files()] == [sha256(RED).hexdigest()]


async def test_cancelled_insert_propagates_and_reclaims_unreferenced_file(storage):
    class CancelledInsertSession(AsyncSession):
        async def commit(self) -> None:
            if any(isinstance(row, MessageImageCacheEntry) for row in self.new):
                raise asyncio.CancelledError
            await super().commit()

    factory = async_sessionmaker(storage.engine, class_=CancelledInsertSession, expire_on_commit=False)
    cache = MessageImageCache(session_factory=factory, root=storage.root, clock=storage.clock)
    with pytest.raises(asyncio.CancelledError):
        await cache.put(source(), RED)
    assert await storage.count() == 0
    assert storage.files() == []


async def test_restart_reclaims_orphan_and_abandoned_atomic_write(storage):
    cache = storage.cache()
    assert await cache.put(source(), RED)
    orphan = storage.root / sha256(BLUE).hexdigest()
    orphan.write_bytes(BLUE)
    (storage.root / ".interrupted.tmp").write_bytes(GREEN[:12])
    restarted = storage.cache()
    await restarted.initialize()
    assert await restarted.get(source()) == (RED, "image/png")
    assert [path.name for path in storage.files()] == [sha256(RED).hexdigest()]
    storage.clock.advance(days=7)
    await storage.cache().initialize()
    assert await storage.count() == 0
    assert storage.files() == []


async def test_corrupt_blob_invalidates_every_reference_without_returning_wrong_bytes(storage):
    cache = storage.cache()
    assert await cache.put(source(), RED)
    assert await cache.put(source(scope_id=2), RED)
    storage.files()[0].write_bytes(BLUE)
    assert await cache.get(source()) is None
    assert await cache.get(source(scope_id=2)) is None
    assert await storage.count() == 0
    assert storage.files() == []


async def test_undeletable_orphan_counts_against_physical_cap(storage, monkeypatch):
    storage.root.mkdir()
    leftover = storage.root / "leftover"
    leftover.write_bytes(b"x" * len(RED))
    original_unlink = Path.unlink

    def blocked(path: Path, *args, **kwargs):
        if path == leftover:
            raise PermissionError("private storage path")
        return original_unlink(path, *args, **kwargs)

    cache = storage.cache(limits=MessageImageCacheLimits(global_bytes=len(RED)))
    with monkeypatch.context() as patch:
        patch.setattr(Path, "unlink", blocked)
        for number in range(4):
            assert not await cache.put(source(f"message_{number}"), RED)
        assert await storage.count() == 0
        assert storage.files() == [leftover]
        assert leftover.stat().st_size == len(RED)
    await cache.initialize()
    assert storage.files() == []
    assert await cache.put(source(), RED)


async def test_failed_writes_cannot_accumulate_undeletable_temporaries(storage, monkeypatch):
    original_unlink = Path.unlink
    writes = 0

    def interrupted(data: bytes, digest: str, *, root: Path) -> None:
        nonlocal writes
        writes += 1
        (root / f".{digest}.{writes}.tmp").write_bytes(data)
        raise OSError("private storage error")

    def blocked(path: Path, *args, **kwargs):
        if path.parent == storage.root:
            raise PermissionError("private storage path")
        return original_unlink(path, *args, **kwargs)

    cache = storage.cache(
        limits=MessageImageCacheLimits(global_bytes=len(RED)),
        blob_writer=interrupted,
    )
    with monkeypatch.context() as patch:
        patch.setattr(Path, "unlink", blocked)
        for number in range(4):
            assert not await cache.put(source(f"message_{number}"), RED)
        assert writes == 1
        assert await storage.count() == 0
        assert sum(path.stat().st_size for path in storage.files()) == len(RED)
    await cache.initialize()
    assert storage.files() == []


async def test_unexpected_nested_storage_fails_safely_instead_of_hiding_disk_usage(storage):
    storage.root.mkdir()
    nested = storage.root / "unexpected"
    nested.mkdir()
    (nested / "large").write_bytes(b"private data")
    cache = storage.cache()
    assert not await cache.put(source(), RED)
    with pytest.raises(MessageImageCacheError, match="^Message image cache is unavailable$"):
        await cache.get(source())
    assert await storage.count() == 0
    assert (nested / "large").read_bytes() == b"private data"


def test_constructor_does_not_create_storage_or_acquire_sessions(tmp_path):
    root = tmp_path / "not-created"

    def forbidden_factory():
        raise AssertionError("Constructor must not acquire a session")

    MessageImageCache(session_factory=forbidden_factory, root=root)
    assert not root.exists()


async def test_same_key_replacement_reclaims_previous_unreferenced_blob(storage):
    cache = storage.cache()
    assert await cache.put(source(), RED)
    storage.clock.advance(seconds=1)
    assert await cache.put(source(), BLUE)
    assert await cache.get(source()) == (BLUE, "image/png")
    assert await storage.count() == 1
    assert [path.name for path in storage.files()] == [sha256(BLUE).hexdigest()]


async def test_missing_blob_becomes_a_cache_miss_and_removes_metadata(storage):
    cache = storage.cache()
    assert await cache.put(source(), RED)
    storage.files()[0].unlink()
    assert await cache.get(source()) is None
    assert await storage.count() == 0


async def test_separate_instances_serialize_admission_against_shared_caps(storage):
    limits = MessageImageCacheLimits(scope_entries=3, global_entries=3)
    caches = [storage.cache(limits=limits) for _ in range(12)]
    accepted = await asyncio.gather(
        *(cache.put(source(f"message_{number}"), RED) for number, cache in enumerate(caches))
    )
    assert all(accepted)
    assert await storage.count() == 3
    assert len(storage.files()) == 1


async def test_unavailable_recovery_database_cannot_accumulate_orphans(storage):
    from contextlib import asynccontextmanager

    available = True

    class InterruptedInsertSession(AsyncSession):
        async def commit(self) -> None:
            nonlocal available
            if any(isinstance(row, MessageImageCacheEntry) for row in self.new):
                available = False
                raise SQLAlchemyError("private database path")
            await super().commit()

    sessions = async_sessionmaker(storage.engine, class_=InterruptedInsertSession, expire_on_commit=False)

    @asynccontextmanager
    async def factory():
        if not available:
            raise SQLAlchemyError("private database connection")
        async with sessions() as db:
            yield db

    cache = MessageImageCache(
        session_factory=factory,
        root=storage.root,
        clock=storage.clock,
        limits=MessageImageCacheLimits(global_bytes=len(RED)),
    )
    for number in range(4):
        assert not await cache.put(source(f"message_{number}"), RED)
    assert await storage.count() == 0
    assert sum(path.stat().st_size for path in storage.files()) == len(RED)
    available = True
    await storage.cache().initialize()
    assert storage.files() == []


async def test_database_failures_have_static_safe_messages(storage):
    from contextlib import asynccontextmanager

    @asynccontextmanager
    async def unavailable():
        raise SQLAlchemyError("https://private.invalid/token?secret=value")
        yield

    cache = MessageImageCache(session_factory=unavailable, root=storage.root)
    for operation in (
        cache.initialize,
        lambda: cache.get(source()),
        lambda: cache.invalidate_message(1, "message_one", 1),
    ):
        with pytest.raises(MessageImageCacheError) as caught:
            await operation()
        assert str(caught.value) == "Message image cache is unavailable"
    assert not await cache.put(source(), RED)


async def test_commit_error_after_success_does_not_remove_referenced_blob(storage):
    class AmbiguousInsertSession(AsyncSession):
        async def commit(self) -> None:
            inserting = any(isinstance(row, MessageImageCacheEntry) for row in self.new)
            await super().commit()
            if inserting:
                raise SQLAlchemyError("connection failed after committed insert")

    factory = async_sessionmaker(storage.engine, class_=AmbiguousInsertSession, expire_on_commit=False)
    cache = MessageImageCache(session_factory=factory, root=storage.root, clock=storage.clock)
    assert not await cache.put(source(), RED)
    assert await storage.cache().get(source()) == (RED, "image/png")
    assert await storage.count() == 1
    assert [path.name for path in storage.files()] == [sha256(RED).hexdigest()]
