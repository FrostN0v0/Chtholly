"""Atomic scope activity across internal context-session boundaries."""

from __future__ import annotations

import json
import base64
from typing import Any
import binascii
from datetime import UTC, datetime

from sqlalchemy import or_, and_, func, select

from .models import AgentTurn, AgentEvent, ContextSession
from .activity_changes import ActivityScope, activity_changes
from .conversation_journal import store as journal_store
from .session_activity_queries import candidates
from .companion_admin_projection import CompanionAdminError, utc
from .conversation_journal.models import JournalMessage
from .session_activity_projection import project_legacy, project_invocations

_SCAN_LIMIT = 100


def _cursor(source: ActivityScope, maxima: tuple[int, int], position: tuple[datetime, str], changes: str) -> str:
    value = {
        "v": 3,
        "scope": source.scope_ref,
        "max": maxima,
        "at": utc(position[0]),
        "key": position[1],
        "changes": changes,
    }
    return base64.urlsafe_b64encode(json.dumps(value, separators=(",", ":")).encode()).decode().rstrip("=")


def _decode(cursor: str, source: ActivityScope) -> tuple[tuple[int, int], tuple[datetime, str], str]:
    try:
        if not isinstance(cursor, str) or not 0 < len(cursor) <= 1500:
            raise ValueError
        value = json.loads(
            base64.b64decode(cursor.encode("ascii") + b"=" * (-len(cursor) % 4), altchars=b"-_", validate=True)
        )
        if not isinstance(value, dict) or (value.get("v"), value.get("scope")) != (3, source.scope_ref):
            raise ValueError
        maxima, key, changes = value["max"], value["key"], value["changes"]
        if (
            not isinstance(maxima, list)
            or len(maxima) != 2
            or any(type(item) is not int or not 0 <= item <= 2**63 - 1 for item in maxima)
            or not isinstance(key, str)
            or not 1 <= len(key) <= 500
            or not isinstance(changes, str)
        ):
            raise ValueError
        moment = datetime.fromisoformat(value["at"])
        if moment.tzinfo is None:
            raise ValueError
        return tuple(maxima), (moment.astimezone(UTC).replace(tzinfo=None), key), changes
    except (ValueError, TypeError, KeyError, binascii.Error, UnicodeError, RecursionError, OverflowError):
        raise CompanionAdminError("Invalid activity cursor", code="invalid_cursor") from None


async def scope_activity(
    source: ActivityScope, *, limit: int = 50, cursor: str = "", after: str = "", session_factory: Any
) -> dict[str, object]:
    if type(limit) is not int or not 1 <= limit <= 100:
        raise CompanionAdminError("Activity limit must be between 1 and 100")
    if cursor and after:
        raise CompanionAdminError("Older and change cursors cannot be combined", code="invalid_cursor")
    changes = await activity_changes(source, after=after, limit=limit, session_factory=session_factory)
    change_cursor = changes["change_cursor"]
    coverage = await journal_store.message_coverage(source, session_factory=session_factory)
    result: dict[str, object] = {
        "items": [],
        "next_cursor": None,
        "change_cursor": change_cursor,
        "removed_keys": [],
        "has_more_changes": changes["has_more_changes"],
        "reset_required": changes["reset_required"],
        "coverage": coverage,
    }
    if changes["reset_required"]:
        return result
    position = None
    maxima = None
    if cursor:
        maxima, position, change_cursor = _decode(cursor, source)
        retained = await activity_changes(source, after=change_cursor, limit=1, session_factory=session_factory)
        if retained["reset_required"]:
            result.update(change_cursor=retained["change_cursor"], reset_required=True)
            return result
        result["change_cursor"] = change_cursor
    changed_turns: set[str] = set()
    changed_messages: set[str] = set()
    removed: set[str] = set()
    if after:
        for change in changes["changes"]:
            if change["kind"] == "message":
                changed_messages.add(change["ref"])
                if change["deleted"]:
                    removed.add("message:" + change["ref"])
            elif change["kind"] == "turn":
                changed_turns.add(change["ref"])
                if change["deleted"]:
                    # The ownership row no longer exists, so a fresh bounded window
                    # is the only safe replacement for its former atomic children.
                    result["reset_required"] = True
            elif change["kind"] == "activity_item" and change["deleted"]:
                removed.add(change["ref"])
        if result["reset_required"]:
            return result
    async with session_factory() as db:
        if not after and maxima is None:
            maxima = (
                int(await db.scalar(select(func.max(AgentEvent.id))) or 0),
                int(await db.scalar(select(func.max(JournalMessage.id))) or 0),
            )
        union = candidates(source.scope_id, maxima)
        statement = select(union)
        if position is not None:
            stamp, key = position
            statement = statement.where(or_(union.c.at < stamp, and_(union.c.at == stamp, union.c.key < key)))
        if after:
            statement = statement.where(
                or_(
                    union.c.turn_ref.in_(changed_turns),
                    and_(union.c.kind == "message", union.c.ref.in_(changed_messages)),
                )
            )
        maximum = _SCAN_LIMIT
        rows = (await db.execute(statement.order_by(union.c.at.desc(), union.c.key.desc()).limit(maximum + 1))).all()
        if after and len(rows) > maximum:
            result["reset_required"] = True
            return result
        page_rows = rows[:maximum]
        items = await project_invocations(db, source, [int(row.ref) for row in page_rows if row.kind == "invocation"])
        items += await project_legacy(db, source, [row.ref for row in page_rows if row.kind == "legacy"])
        message_refs = [row.ref for row in page_rows if row.kind == "message"]
        if message_refs:
            items += await journal_store.message_candidates(
                source, refs=message_refs, limit=maximum, session_factory=session_factory
            )
        by_key = {item["key"]: item for item in items}
        selected = []
        processed = 0
        for row in page_rows:
            processed += 1
            if row.key in by_key:
                selected.append(by_key[row.key])
                if not after and len(selected) == limit:
                    break
        items = selected
        visible = {item["key"] for item in items}
        if after and changed_turns:
            # An exact native receipt can replace a previously visible legacy
            # row. Return its tombstone even though the event itself still exists.
            event_refs = list(
                (
                    await db.scalars(
                        select(AgentEvent.event_ref)
                        .join(AgentTurn, AgentTurn.id == AgentEvent.turn_id)
                        .join(ContextSession, ContextSession.id == AgentTurn.session_id)
                        .where(
                            ContextSession.scope_id == source.scope_id,
                            AgentTurn.turn_ref.in_(changed_turns),
                            AgentEvent.event_type.in_(
                                ("user_input", "assistant_output", "message_delivery", "tool_result")
                            ),
                        )
                        .limit(_SCAN_LIMIT + 1)
                    )
                ).all()
            )
            if len(event_refs) > _SCAN_LIMIT:
                result["reset_required"] = True
                return result
            removed.update("message:legacy_" + ref for ref in event_refs if "message:legacy_" + ref not in visible)
        result["items"] = list(reversed(items))
        result["removed_keys"] = sorted(removed - visible)
        if not after and processed and processed < len(rows):
            last = page_rows[processed - 1]
            result["next_cursor"] = _cursor(source, maxima, (last.at, last.key), change_cursor)
        return result
