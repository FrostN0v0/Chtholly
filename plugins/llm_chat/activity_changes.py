"""Durable administrative revisions, committed atomically with their source rows."""

from __future__ import annotations

import json
import base64
from typing import Any
from secrets import token_hex
import binascii
from datetime import datetime
from dataclasses import dataclass

from sqlalchemy import Text, Index, String, or_, and_, func, select, update
from entari_plugin_database import Base, Mapped, get_session, mapped_column

from .models import AgentTurn, ContextSession


@dataclass(frozen=True, slots=True)
class ActivityScope:
    scope_id: int
    scope_ref: str
    session_ref: None = None
    id: None = None


def _admin_error(message: str, **kwargs: Any) -> ValueError:
    from .companion_admin_projection import CompanionAdminError

    return CompanionAdminError(message, **kwargs)


class ActivityChangeState(Base):
    __tablename__ = "chat_activity_change_state"
    id: Mapped[int] = mapped_column(primary_key=True)
    epoch: Mapped[str] = mapped_column(String(40), default=lambda: token_hex(16))
    last_id: Mapped[int] = mapped_column(default=0)
    retained_after: Mapped[int] = mapped_column(default=0)


class ActivityChange(Base):
    __tablename__ = "chat_activity_changes"
    __table_args__ = (
        Index("ix_chat_activity_change_scope_session", "scope_id", "session_id", "id"),
        Index("ix_chat_activity_change_ref", "scope_id", "kind", "ref", "id"),
        {"sqlite_autoincrement": True},
    )
    id: Mapped[int] = mapped_column(primary_key=True)
    scope_id: Mapped[int] = mapped_column(index=True)
    session_id: Mapped[int | None] = mapped_column(default=None)
    kind: Mapped[str] = mapped_column(String(40))
    ref: Mapped[str] = mapped_column(Text)
    deleted: Mapped[bool] = mapped_column(default=False)
    created_at: Mapped[datetime] = mapped_column(default=datetime.utcnow)


async def initialize_activity_changes(db: Any) -> None:
    connection = await db.connection()
    await connection.run_sync(
        lambda sync: Base.metadata.create_all(sync, tables=[ActivityChangeState.__table__, ActivityChange.__table__])
    )
    if await db.get(ActivityChangeState, 1) is None:
        db.add(ActivityChangeState(id=1, epoch=token_hex(16), last_id=0, retained_after=0))
        await db.flush()


async def record_activity_change(
    db: Any, *, scope_id: int, session_id: int | None, kind: str, ref: str, deleted: bool = False
) -> int:
    """Allocate under a durable row lock; never commit the caller's transaction.

    The counter update serializes writers until commit, unlike a sequence whose
    allocation order can differ from commit order. A rolled-back mutation cannot
    advance a reader's watermark past a later committed row.
    """
    if not isinstance(kind, str) or not kind or not isinstance(ref, str) or not ref:
        raise ValueError("Activity changes require a kind and reference")
    if await db.get(ActivityChangeState, 1) is None:
        db.add(ActivityChangeState(id=1, epoch=token_hex(16), last_id=0, retained_after=0))
        await db.flush()
    change_id = int(
        await db.scalar(
            update(ActivityChangeState)
            .where(ActivityChangeState.id == 1)
            .values(last_id=ActivityChangeState.last_id + 1)
            .returning(ActivityChangeState.last_id)
        )
    )
    db.add(ActivityChange(id=change_id, scope_id=scope_id, session_id=session_id, kind=kind, ref=ref, deleted=deleted))
    await db.flush()
    return change_id


async def record_turn_change(db: Any, turn_id: int, *, deleted: bool = False) -> int | None:
    native = (
        await db.execute(
            select(ContextSession.scope_id, AgentTurn.session_id, AgentTurn.turn_ref)
            .select_from(AgentTurn)
            .join(ContextSession, ContextSession.id == AgentTurn.session_id)
            .where(AgentTurn.id == turn_id)
        )
    ).one_or_none()
    if native is None:
        return None
    scope_id, session_id, turn_ref = native
    return await record_activity_change(
        db, scope_id=scope_id, session_id=session_id, kind="turn", ref=turn_ref, deleted=deleted
    )


def _cursor(source: Any, position: int, epoch: str) -> str:
    return (
        base64.urlsafe_b64encode(
            json.dumps(
                {
                    "v": 1,
                    "scope": source.scope_id,
                    "scope_ref": getattr(source, "scope_ref", None),
                    "session": source.session_ref,
                    "after": position,
                    "epoch": epoch,
                },
                separators=(",", ":"),
            ).encode()
        )
        .decode()
        .rstrip("=")
    )


def _decode(after: str, source: Any) -> tuple[int, str]:
    try:
        if not isinstance(after, str) or not 0 < len(after) <= 1024:
            raise ValueError
        value = json.loads(base64.b64decode(after + "=" * (-len(after) % 4), altchars=b"-_", validate=True))
        if (
            not isinstance(value, dict)
            or (value.get("v"), value.get("scope"), value.get("session")) != (1, source.scope_id, source.session_ref)
            or value.get("scope_ref") != getattr(source, "scope_ref", None)
            or type(value.get("after")) is not int
            or not 0 <= value["after"] <= 2**63 - 1
            or not isinstance(value.get("epoch"), str)
        ):
            raise ValueError
        return value["after"], value["epoch"]
    except (ValueError, TypeError, KeyError, binascii.Error, UnicodeError, RecursionError):
        raise _admin_error("Invalid activity change cursor", code="invalid_cursor") from None


async def activity_changes(
    source: Any, *, after: str, limit: int = 100, session_factory: Any = get_session
) -> dict[str, object]:
    if type(limit) is not int or not 1 <= limit <= 500:
        raise _admin_error("Change limit must be between 1 and 500")
    async with session_factory() as db:
        if isinstance(source, ActivityScope):
            from .models import ChatScope

            native = await db.get(ChatScope, source.scope_id)
            if native is None or native.scope_ref != source.scope_ref:
                raise _admin_error("Unknown activity scope", code="scope_not_found", status=404)
        else:
            native = await db.get(ContextSession, source.id)
            if native is None or (native.scope_id, native.session_ref) != (source.scope_id, source.session_ref):
                raise _admin_error("Unknown activity session", code="session_not_found", status=404)
        state = await db.get(ActivityChangeState, 1)
        if state is None:
            raise _admin_error("Activity journal is not ready", code="journal_not_ready", status=503)
        current, epoch = state.last_id, state.epoch
        if not after:
            cursor = _cursor(source, current, epoch)
            return {
                "changes": [],
                "next_cursor": cursor,
                "change_cursor": cursor,
                "has_more_changes": False,
                "reset_required": False,
            }
        position, previous_epoch = _decode(after, source)
        if previous_epoch != epoch or position < state.retained_after or position > current:
            cursor = _cursor(source, current, epoch)
            return {
                "changes": [],
                "next_cursor": cursor,
                "change_cursor": cursor,
                "has_more_changes": False,
                "reset_required": True,
            }
        # Related native-session changes are candidates only. The authenticated
        # activity projection must validate membership before returning any item.
        rows = list(
            (
                await db.scalars(
                    select(ActivityChange)
                    .where(
                        ActivityChange.scope_id == source.scope_id,
                        ActivityChange.id > position,
                        ActivityChange.id <= current,
                    )
                    .order_by(ActivityChange.id)
                    .limit(limit + 1)
                )
            ).all()
        )
        more = len(rows) > limit
        rows = rows[:limit]
        end = rows[-1].id if more and rows else current
        cursor = _cursor(source, end, epoch)
        return {
            "changes": [
                {
                    "id": row.id,
                    "kind": row.kind,
                    "ref": row.ref,
                    "session_id": row.session_id,
                    "deleted": row.deleted,
                    "revision": row.id,
                }
                for row in rows
            ],
            "next_cursor": cursor,
            "change_cursor": cursor,
            "has_more_changes": more,
            "reset_required": False,
        }


async def activity_revisions(
    source: Any, *, refs: dict[str, list[str]], session_factory: Any = get_session
) -> dict[tuple[str, str], int]:
    clauses = [
        and_(ActivityChange.kind == kind, ActivityChange.ref.in_(values)) for kind, values in refs.items() if values
    ]
    if not clauses:
        return {}
    async with session_factory() as db:
        rows = (
            await db.execute(
                select(ActivityChange.kind, ActivityChange.ref, func.max(ActivityChange.id))
                .where(ActivityChange.scope_id == source.scope_id, or_(*clauses))
                .group_by(ActivityChange.kind, ActivityChange.ref)
            )
        ).all()
        return {(kind, ref): revision for kind, ref, revision in rows}
