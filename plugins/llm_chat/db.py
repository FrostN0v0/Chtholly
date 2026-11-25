"""Composable sessions and serialized read/modify/write transactions."""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager

from entari_plugin_database import get_session
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession


@asynccontextmanager
async def session(session_factory: Callable[[], AsyncSession] | None = None) -> AsyncIterator[AsyncSession]:
    factory = session_factory or get_session
    async with factory() as db:
        yield db


@asynccontextmanager
async def transaction(session_factory: Callable[[], AsyncSession] | None = None) -> AsyncIterator[AsyncSession]:
    async with session(session_factory) as db, db.begin():
        # Serialize SQLite writers before reading the row (including absent rows).
        if db.get_bind().dialect.name == "sqlite":
            await db.execute(text("BEGIN IMMEDIATE"))
        yield db
