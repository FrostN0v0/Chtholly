"""SQLite-specific transaction and contention handling for factual memory."""

import sqlite3

from sqlalchemy import text
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncSession


async def begin_sqlite_write(db: AsyncSession) -> None:
    if db.get_bind().dialect.name == "sqlite":
        # Acquire the writer slot before reading inputs to the transaction. An
        # existing read snapshot cannot always be upgraded, even with a timeout.
        await db.execute(text("BEGIN IMMEDIATE"))


async def commit_memory_write(db: AsyncSession) -> None:
    try:
        await db.commit()
    except BaseException:
        # SQLite leaves the physical transaction open after a busy COMMIT,
        # while SQLAlchemy has already deactivated its root transaction.
        # Roll back explicitly before close so the connection is reset before
        # reuse; otherwise a retried CAS can see its own uncommitted changes.
        await db.rollback()
        raise


def is_sqlite_busy(exc: BaseException) -> bool:
    if not isinstance(exc, OperationalError) or not isinstance(exc.orig, sqlite3.OperationalError):
        return False
    code = getattr(exc.orig, "sqlite_errorcode", None)
    # Extended codes such as SQLITE_BUSY_SNAPSHOT retain the low-byte base code.
    return isinstance(code, int) and code & 0xFF in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED)
