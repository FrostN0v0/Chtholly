"""Versioned model-readable projection, separate from administrative observations."""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Literal
from zoneinfo import ZoneInfo

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from ..db import session, transaction

_LOCAL = ZoneInfo("Asia/Shanghai")

_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS llm_knowledge_groups (
        scope TEXT PRIMARY KEY, channel_id TEXT NOT NULL, enabled INTEGER NOT NULL,
        started_at TEXT NOT NULL, updated_at TEXT NOT NULL)""",
    "CREATE INDEX IF NOT EXISTS llm_knowledge_group_channel ON llm_knowledge_groups(channel_id)",
    """CREATE TABLE IF NOT EXISTS llm_knowledge_members (
        scope TEXT NOT NULL, author_id TEXT NOT NULL, stopped INTEGER NOT NULL, since TEXT NOT NULL,
        PRIMARY KEY(scope, author_id))""",
    """CREATE TABLE IF NOT EXISTS llm_knowledge_messages (
        id INTEGER PRIMARY KEY AUTOINCREMENT, scope TEXT NOT NULL, native_id TEXT NOT NULL,
        author_id TEXT NOT NULL, author_name TEXT NOT NULL, day TEXT NOT NULL,
        created_at TEXT NOT NULL, updated_at TEXT NOT NULL, revision INTEGER NOT NULL,
        deleted INTEGER NOT NULL, fingerprint TEXT NOT NULL, body TEXT, terms TEXT NOT NULL,
        vector TEXT, vector_model TEXT, UNIQUE(scope, native_id))""",
    "CREATE INDEX IF NOT EXISTS llm_knowledge_message_day ON llm_knowledge_messages(scope, day, created_at, id)",
    "CREATE INDEX IF NOT EXISTS llm_knowledge_message_author ON llm_knowledge_messages(scope, author_id, created_at)",
    "CREATE INDEX IF NOT EXISTS llm_knowledge_message_time ON llm_knowledge_messages(scope, created_at, id)",
    "CREATE INDEX IF NOT EXISTS llm_knowledge_message_expiry ON llm_knowledge_messages(created_at, id)",
    """CREATE VIRTUAL TABLE IF NOT EXISTS llm_knowledge_fts USING fts5(
        tenant, terms, content='', tokenize='unicode61')""",
    """CREATE TABLE IF NOT EXISTS llm_knowledge_dirty (
        scope TEXT NOT NULL, day TEXT NOT NULL, touched_at TEXT NOT NULL, PRIMARY KEY(scope, day))""",
    "CREATE INDEX IF NOT EXISTS llm_knowledge_dirty_time ON llm_knowledge_dirty(touched_at)",
    """CREATE TABLE IF NOT EXISTS llm_knowledge_entries (
        id INTEGER PRIMARY KEY AUTOINCREMENT, scope TEXT NOT NULL, day TEXT NOT NULL,
        kind TEXT NOT NULL, label TEXT NOT NULL, last_at TEXT NOT NULL, value INTEGER NOT NULL,
        state TEXT NOT NULL, restored INTEGER NOT NULL DEFAULT 0, UNIQUE(scope, day, kind, label))""",
    "CREATE INDEX IF NOT EXISTS llm_knowledge_entry_time ON llm_knowledge_entries(scope, kind, last_at, id)",
    "CREATE INDEX IF NOT EXISTS llm_knowledge_entry_state ON llm_knowledge_entries(state, last_at)",
    """CREATE TABLE IF NOT EXISTS llm_knowledge_entry_sources (
        entry_id INTEGER NOT NULL, message_id INTEGER NOT NULL, PRIMARY KEY(entry_id, message_id))""",
    "CREATE INDEX IF NOT EXISTS llm_knowledge_entry_by_source ON llm_knowledge_entry_sources(message_id, entry_id)",
    """CREATE TABLE IF NOT EXISTS llm_knowledge_personal_sources (
        kind TEXT NOT NULL, record_id INTEGER NOT NULL, message_id INTEGER NOT NULL, revision INTEGER NOT NULL,
        PRIMARY KEY(kind, record_id, message_id, revision))""",
    "CREATE INDEX IF NOT EXISTS llm_knowledge_personal_by_source ON llm_knowledge_personal_sources(message_id)",
    """CREATE TRIGGER IF NOT EXISTS llm_knowledge_entry_removed AFTER DELETE ON llm_knowledge_entries BEGIN
        DELETE FROM llm_knowledge_entry_sources WHERE entry_id = OLD.id;
    END""",
    """CREATE TRIGGER IF NOT EXISTS llm_knowledge_message_added AFTER INSERT ON llm_knowledge_messages
    WHEN NEW.body IS NOT NULL BEGIN
        INSERT INTO llm_knowledge_fts(rowid, tenant, terms) VALUES(NEW.id, 'z' || hex(NEW.scope), NEW.terms);
        INSERT INTO llm_knowledge_dirty VALUES(NEW.scope, NEW.day, NEW.updated_at)
        ON CONFLICT(scope, day) DO UPDATE SET touched_at = max(touched_at, excluded.touched_at);
    END""",
    """CREATE TRIGGER IF NOT EXISTS llm_knowledge_message_changed AFTER UPDATE OF revision ON llm_knowledge_messages BEGIN
        INSERT INTO llm_knowledge_fts(llm_knowledge_fts, rowid, tenant, terms)
        SELECT 'delete', OLD.id, 'z' || hex(OLD.scope), OLD.terms WHERE OLD.body IS NOT NULL;
        INSERT INTO llm_knowledge_fts(rowid, tenant, terms)
        SELECT NEW.id, 'z' || hex(NEW.scope), NEW.terms WHERE NEW.body IS NOT NULL;
        DELETE FROM llm_knowledge_entries WHERE id IN (
            SELECT entry_id FROM llm_knowledge_entry_sources WHERE message_id = OLD.id);
        INSERT INTO llm_knowledge_dirty SELECT NEW.scope, NEW.day, NEW.updated_at
        WHERE OLD.body IS NOT NULL OR NEW.body IS NOT NULL
        ON CONFLICT(scope, day) DO UPDATE SET touched_at = max(touched_at, excluded.touched_at);
    END""",
    """CREATE TRIGGER IF NOT EXISTS llm_knowledge_message_removed AFTER DELETE ON llm_knowledge_messages BEGIN
        INSERT INTO llm_knowledge_fts(llm_knowledge_fts, rowid, tenant, terms)
        SELECT 'delete', OLD.id, 'z' || hex(OLD.scope), OLD.terms WHERE OLD.body IS NOT NULL;
        DELETE FROM llm_knowledge_entries WHERE id IN (
            SELECT entry_id FROM llm_knowledge_entry_sources WHERE message_id = OLD.id);
        INSERT INTO llm_knowledge_dirty SELECT OLD.scope, OLD.day, OLD.updated_at WHERE OLD.body IS NOT NULL
        ON CONFLICT(scope, day) DO UPDATE SET touched_at = max(touched_at, excluded.touched_at);
    END""",
)

def stamp(moment: datetime) -> str:
    return (moment.astimezone(UTC) if moment.tzinfo else moment.replace(tzinfo=UTC)).isoformat(timespec="microseconds")


def local_day(moment: datetime) -> str:
    return (moment if moment.tzinfo else moment.replace(tzinfo=UTC)).astimezone(_LOCAL).date().isoformat()


@dataclass(frozen=True, slots=True)
class GroupScope:
    platform: str
    account_id: str
    channel_id: str

    @property
    def key(self) -> str:
        return json.dumps((self.platform, self.account_id, self.channel_id), ensure_ascii=False, separators=(",", ":"))

@dataclass(frozen=True, slots=True)
class NativeObservation:
    scope: GroupScope
    native_id: str
    author_id: str
    author_name: str
    occurred_at: datetime
    kind: Literal["create", "update", "delete"]
    fingerprint: str = ""
    body: str | None = None


async def schema_exists(db: AsyncSession) -> bool:
    return db.get_bind().dialect.name == "sqlite" and bool(await db.scalar(text(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'llm_knowledge_groups'"
    )))


class KnowledgeStore:
    def __init__(self, session_factory: Any = None) -> None:
        self.session_factory = session_factory
        self._initialized = False
        self._schema_lock = asyncio.Lock()

    async def initialize(self) -> None:
        if self._initialized:
            return
        async with self._schema_lock:
            if self._initialized:
                return
            async with transaction(self.session_factory) as db:
                for statement in _SCHEMA:
                    await db.execute(text(statement))
            self._initialized = True

    async def group_settings(self, scope: GroupScope, author_id: str) -> tuple[bool, bool]:
        async with session(self.session_factory) as db:
            if not self._initialized and not await schema_exists(db):
                return False, False
            enabled, stopped = (await db.execute(text("""
                SELECT (SELECT enabled FROM llm_knowledge_groups WHERE scope = :scope),
                       (SELECT stopped FROM llm_knowledge_members WHERE scope = :scope AND author_id = :author)
            """), {"scope": scope.key, "author": author_id})).one()
        return bool(enabled), bool(stopped)

    async def member_accepts(self, db: AsyncSession, scope: GroupScope, author_id: str, event_at: datetime | None) -> bool:
        if not self._initialized and not await schema_exists(db):
            return True
        policy = (await db.execute(text("""
            SELECT stopped, since FROM llm_knowledge_members WHERE scope = :scope AND author_id = :author
        """), {"scope": scope.key, "author": author_id})).one_or_none()
        return policy is None or (not policy[0] and event_at is not None and stamp(event_at) >= policy[1])

    async def set_group(self, scope: GroupScope, enabled: bool, now: datetime) -> None:
        await self.initialize()
        async with transaction(self.session_factory) as db:
            args = {"scope": scope.key, "channel": scope.channel_id, "enabled": enabled, "now": stamp(now)}
            await db.execute(text("""
                INSERT INTO llm_knowledge_groups VALUES(:scope, :channel, :enabled, :now, :now)
                ON CONFLICT(scope) DO UPDATE SET enabled = excluded.enabled, started_at = excluded.started_at,
                    updated_at = excluded.updated_at WHERE enabled <> excluded.enabled
            """), args)
            if not enabled:
                from .privacy import erase_personal_sources

                await erase_personal_sources(db, scope.key)
                await db.execute(text("DELETE FROM llm_knowledge_messages WHERE scope = :scope"), args)
                await db.execute(text("DELETE FROM llm_knowledge_dirty WHERE scope = :scope"), args)

    async def set_member(self, scope: GroupScope, author_id: str, action: Literal["stop", "resume", "forget"],
                         now: datetime) -> None:
        await self.initialize()
        async with transaction(self.session_factory) as db:
            args = {"scope": scope.key, "author": author_id, "stopped": action != "resume", "now": stamp(now)}
            await db.execute(text("""
                INSERT INTO llm_knowledge_members VALUES(:scope, :author, :stopped, :now)
                ON CONFLICT(scope, author_id) DO UPDATE SET stopped = excluded.stopped, since = excluded.since
                WHERE stopped <> excluded.stopped OR excluded.stopped = 1
            """), args)
            if action != "resume":
                from .privacy import erase_personal_sources

                await erase_personal_sources(db, scope.key, author=author_id)
                await db.execute(text("DELETE FROM llm_knowledge_messages WHERE scope = :scope AND author_id = :author"), args)
                from ..group_stickers.store import StickerSighting, forget_sticker_member

                # Older stores may initialize commands before the sticker tables are created.
                if await db.scalar(text("SELECT 1 FROM sqlite_master WHERE name = :name"),
                                   {"name": StickerSighting.__tablename__}):
                    await forget_sticker_member(db, f"{scope.platform}:{scope.account_id}:{scope.channel_id}", author_id)

    async def observe(self, item: NativeObservation, *, accept_new: bool = True) -> None:
        from .search import index_terms

        at = stamp(item.occurred_at)
        scope = item.scope.key
        async with transaction(self.session_factory) as db:
            if not self._initialized and not await schema_exists(db):
                return
            keys = {"scope": scope, "native": item.native_id, "author": item.author_id}
            if await db.scalar(text("SELECT 1 FROM llm_knowledge_groups WHERE scope = :scope AND enabled = 1"), keys) is None:
                return
            current = (await db.execute(text("""
                SELECT id, author_id, updated_at, deleted, body FROM llm_knowledge_messages
                WHERE scope = :scope AND native_id = :native
            """), keys)).mappings().one_or_none()
            if current is not None and (current["deleted"] or at < current["updated_at"] or item.kind == "create"):
                return
            if current is None and item.kind == "create" and not accept_new:
                return
            if current is None and item.kind == "create":
                allowed = await db.scalar(text("""
                    SELECT max(g.started_at, coalesce(m.since, g.started_at))
                    FROM llm_knowledge_groups g LEFT JOIN llm_knowledge_members m
                    ON m.scope = g.scope AND m.author_id = :author
                    WHERE g.scope = :scope AND coalesce(m.stopped, 0) = 0
                """), keys)
                if allowed is None or at < allowed:
                    return
            body = item.body if accept_new and (
                item.kind == "create" or (item.kind == "update" and current is not None
                                          and current["author_id"] == item.author_id)
            ) else None
            if current is None and item.kind == "create" and body is None:
                return
            args = {**keys, "at": at, "day": local_day(item.occurred_at), "name": item.author_name,
                    "body": body, "terms": index_terms(body) if body else "", "deleted": item.kind == "delete",
                    "fingerprint": item.fingerprint if body else ""}
            if current is None:
                await db.execute(text("""
                    INSERT INTO llm_knowledge_messages
                        (scope, native_id, author_id, author_name, day, created_at, updated_at, revision,
                         deleted, fingerprint, body, terms)
                    VALUES(:scope, :native, :author, :name, :day, :at, :at, 1, :deleted, :fingerprint, :body, :terms)
                """), args)
            else:
                changed = await db.scalar(text("""
                    UPDATE llm_knowledge_messages SET updated_at = :at, revision = revision + 1, deleted = :deleted,
                        fingerprint = :fingerprint, body = :body, terms = :terms, vector = NULL, vector_model = NULL
                    WHERE id = :id AND (updated_at <> :at OR body IS NOT :body OR deleted <> :deleted
                                        OR fingerprint <> :fingerprint)
                    RETURNING id
                """), {**args, "id": current["id"]})
                if changed is not None:
                    from .privacy import erase_personal_sources

                    await erase_personal_sources(db, scope, source_id=changed)
