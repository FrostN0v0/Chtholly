"""Bounded, read-only union of an ordinary conversation's validated activity."""

from __future__ import annotations

import json
from types import SimpleNamespace
import base64
from typing import Any
import binascii
from datetime import UTC, datetime

from sqlalchemy import String, or_, and_, cast, func, select, literal, union_all, literal_column
from sqlalchemy.orm import defer

from .models import AgentTurn, ChatScope, AgentEvent, ReminderTask, ContextSession, ReminderOccurrence
from .questions import store as question_store
from .activity_changes import activity_changes, activity_revisions
from .legacy_companion_models import CompanionReview, CompanionContact, ContactReview
from .conversation_journal import store as journal_store
from .reminder_admin_queries import _project, _source_rows
from .reminder_admin_inspection import _occurrence_projection
from .companion_admin_projection import CompanionAdminError, utc
from .session_activity_companion import CompanionActivity
from .session_review_records import archive_tables

_SCAN_LIMIT = 100
_SNAPSHOT_MODELS = (AgentTurn, AgentEvent, ReminderTask, ReminderOccurrence, CompanionReview, CompanionContact, ContactReview)


def _row_id(model: Any) -> Any:
    if model in (CompanionReview, CompanionContact, ContactReview):
        return literal_column(f"{model.__tablename__}.rowid")
    return model.id


def _cursor(source: ContextSession, maxima: list[int], position: tuple[datetime, str], change_cursor: str) -> str:
    payload = {
        "v": 3,
        "session": source.session_ref,
        "scope": source.scope_id,
        "max": maxima,
        "at": utc(position[0]),
        "key": position[1],
        "changes": change_cursor,
    }
    return base64.urlsafe_b64encode(json.dumps(payload, separators=(",", ":")).encode()).decode().rstrip("=")


def _decode(cursor: str, source: ContextSession) -> tuple[list[int], tuple[datetime, str], str]:
    try:
        if not isinstance(cursor, str) or not 0 < len(cursor) <= 1500:
            raise ValueError
        value = json.loads(
            base64.b64decode(cursor.encode("ascii") + b"=" * (-len(cursor) % 4), altchars=b"-_", validate=True)
        )
        if not isinstance(value, dict) or (value.get("v"), value.get("session"), value.get("scope")) != (
            3,
            source.session_ref,
            source.scope_id,
        ):
            raise ValueError
        maxima, at, key = value["max"], value["at"], value["key"]
        if (
            not isinstance(maxima, list)
            or len(maxima) != len(_SNAPSHOT_MODELS) + 2
            or any(type(item) is not int or not 0 <= item <= 2**63 - 1 for item in maxima)
        ):
            raise ValueError
        if not isinstance(at, str) or not isinstance(key, str) or not 1 <= len(key) <= 500:
            raise ValueError
        moment = datetime.fromisoformat(at)
        if moment.tzinfo is None:
            raise ValueError
        if not isinstance(value.get("changes"), str):
            raise ValueError
        return maxima, (moment.astimezone(UTC).replace(tzinfo=None), key), value["changes"]
    except (ValueError, TypeError, KeyError, binascii.Error, UnicodeError, RecursionError, OverflowError):
        raise CompanionAdminError("Invalid activity cursor", code="invalid_cursor") from None


def _candidate_queries(
    source: ContextSession, maxima: list[int], refs: dict[str, list[str]] | None = None,
    related: list[int] | None = None,
) -> Any:
    turn_max, _, task_max, occurrence_max, review_max, contact_max = maxima[:6]

    def columns(kind: str, ref: Any, stamp: Any, key: Any) -> tuple[Any, ...]:
        return literal(kind).label("kind"), cast(ref, String).label("ref"), stamp.label("at"), key.label("key")

    direct = select(
        *columns("direct", AgentTurn.id, AgentTurn.created_at, literal("turn:") + AgentTurn.turn_ref)
    ).where(AgentTurn.session_id == source.id, AgentTurn.id <= turn_max)
    reviews = select(
        *columns(
            "review",
            CompanionReview.lease_token,
            CompanionReview.started_at,
            literal("review:") + CompanionReview.lease_token,
        )
    ).where(CompanionReview.scope_id == source.scope_id, _row_id(CompanionReview) <= review_max)
    current_reviews = select(*columns(
        "review", ContactReview.lease_token, ContactReview.started_at,
        literal("review:") + ContactReview.lease_token,
    )).where(ContactReview.scope_id == source.scope_id, _row_id(ContactReview) <= maxima[6])
    contacts = (
        select(
            *columns(
                "contact", CompanionContact.attempt_ref, AgentTurn.created_at, literal("turn:") + AgentTurn.turn_ref
            )
        )
        .select_from(CompanionContact)
        .join(AgentTurn, AgentTurn.id == CompanionContact.turn_id)
        .join(ContextSession, ContextSession.id == AgentTurn.session_id)
        .where(
            CompanionContact.scope_id == source.scope_id,
            _row_id(CompanionContact) <= contact_max,
            AgentTurn.id <= turn_max,
            ContextSession.scope_id == source.scope_id,
            ContextSession.purpose == "companion",
            AgentTurn.trigger_kind == "autonomous",
        )
    )
    tasks = _source_rows().where(ContextSession.id == source.id, ReminderTask.id <= task_max)
    reminders = tasks.with_only_columns(
        *columns("reminder", ReminderTask.id, ReminderTask.created_at, literal("reminder:") + ReminderTask.task_ref),
        maintain_column_froms=True,
    )
    occurrences = (
        tasks.join(ReminderOccurrence, ReminderOccurrence.task_ref == ReminderTask.task_ref)
        .where(ReminderOccurrence.id <= occurrence_max)
        .with_only_columns(
            *columns(
                "occurrence",
                ReminderOccurrence.id,
                func.coalesce(ReminderOccurrence.started_at, ReminderOccurrence.scheduled_at),
                literal("occurrence:")
                + ReminderTask.task_ref
                + literal(":")
                + cast(ReminderOccurrence.sequence, String),
            ),
            maintain_column_froms=True,
        )
    )
    if refs is None:
        return union_all(direct, *(query for maximum, query in (
            (review_max, reviews), (maxima[6], current_reviews), (contact_max, contacts),
        ) if maximum), reminders, occurrences).subquery()
    queries = []
    if refs.get("turn"):
        queries.append(direct.where(AgentTurn.turn_ref.in_(refs["turn"])))
        if contact_max:
            queries.append(contacts.where(AgentTurn.turn_ref.in_(refs["turn"])))
    if refs.get("review"):
        if review_max:
            queries.append(reviews.where(CompanionReview.lease_token.in_(refs["review"])))
        if maxima[6]:
            queries.append(current_reviews.where(ContactReview.lease_token.in_(refs["review"])))
    if refs.get("reminder"):
        queries.append(reminders.where(ReminderTask.task_ref.in_(refs["reminder"])))
    occurrence_refs = [*refs.get("reminder_occurrence", []), *refs.get("occurrence", [])]
    if occurrence_refs or related:
        occurrence_ref = ReminderTask.task_ref + literal(":") + cast(ReminderOccurrence.sequence, String)
        queries.append(occurrences.where(or_(
            occurrence_ref.in_(occurrence_refs), ReminderOccurrence.id.in_(related or []),
        )))
    return union_all(*queries).subquery() if queries else direct.where(False).subquery()


def _destination(
    task: ReminderTask, source_scope: ChatScope, native_scope: ChatScope | None = None
) -> dict[str, object]:
    same = (
        native_scope.id == source_scope.id
        if native_scope is not None
        else (task.delivery_target_type == "channel" and task.delivery_channel_id == source_scope.channel_id)
    )
    return {
        "type": task.delivery_target_type if task.delivery_target_type in {"channel", "dm"} else "unknown",
        "scope_ref": native_scope.scope_ref if native_scope is not None else source_scope.scope_ref if same else None,
        "platform": task.platform,
        "account_id": task.account_id,
        "channel_id": native_scope.channel_id
        if native_scope is not None
        else (task.delivery_channel_id if task.delivery_target_type == "channel" else None),
        "platform_user_id": task.delivery_user_id if task.delivery_target_type == "dm" else None,
        "is_source_scope": same,
    }


async def conversation_activity(
    source: ContextSession, *, limit: int = 50, cursor: str = "", after: str = "", session_factory: Any
) -> dict[str, object]:
    if source.purpose != "chat" or source.reminder_task_ref:
        raise CompanionAdminError("Activity requires an ordinary conversation", code="invalid_activity_session")
    if type(limit) is not int or not 1 <= limit <= 100:
        raise CompanionAdminError("Activity limit must be between 1 and 100")
    if cursor and after:
        raise CompanionAdminError("Older and change cursors cannot be combined", code="invalid_cursor")
    # Capture the change watermark first: concurrent mutations remain visible to polling.
    changes = await activity_changes(source, after=after, limit=limit, session_factory=session_factory)
    change_cursor = changes["change_cursor"]
    coverage = await journal_store.message_coverage(source, session_factory=session_factory)
    if changes["reset_required"]:
        return {
            "items": [],
            "next_cursor": None,
            "change_cursor": change_cursor,
            "removed_keys": [],
            "has_more_changes": False,
            "reset_required": True,
            "coverage": coverage,
            "_turns": {},
        }
    refs: dict[str, list[str]] | None = None
    removed: list[str] = []
    reset = False
    if after:
        refs = {}
        for change in changes["changes"]:
            kind, ref = change["kind"], change["ref"]
            refs.setdefault(kind, []).append(ref)
            if change["deleted"]:
                if change.get("session_id") == source.id:
                    prefix = "occurrence" if kind == "reminder_occurrence" else kind
                    removed.append(f"{prefix}:{ref}")
                    if kind not in {"message", "question"}:
                        # Deleted ownership rows can invalidate related native cards too.
                        reset = True
                else:
                    # A removed scope-global association cannot be reconstructed safely.
                    reset = True
    async with session_factory() as db:
        scope = await db.get(ChatScope, source.scope_id)
        if scope is None:
            raise CompanionAdminError("Unknown scope", code="scope_not_found", status=404)
        if after and not changes["changes"] and not changes["reset_required"]:
            return {
                "items": [],
                "next_cursor": None,
                "change_cursor": change_cursor,
                "removed_keys": [],
                "has_more_changes": False,
                "reset_required": False,
                "coverage": coverage,
                "_turns": {},
            }
        tables = await archive_tables(db)
        if cursor:
            maxima, position, change_cursor = _decode(cursor, source)
            retained = await activity_changes(source, after=change_cursor, limit=1, session_factory=session_factory)
            if retained["reset_required"]:
                return {
                    "items": [],
                    "next_cursor": None,
                    "change_cursor": retained["change_cursor"],
                    "removed_keys": [],
                    "has_more_changes": False,
                    "reset_required": True,
                    "coverage": coverage,
                    "_turns": {},
                }
            for index in range(4, 7):
                if _SNAPSHOT_MODELS[index].__tablename__ not in tables:
                    maxima[index] = 0
        else:
            maxima = list(
                (
                    await db.execute(
                        select(
                            *(
                                select(func.coalesce(func.max(_row_id(model)), 0)).select_from(model).scalar_subquery()
                                if index < 4 or model.__tablename__ in tables else literal(0)
                                for index, model in enumerate(_SNAPSHOT_MODELS)
                            )
                        )
                    )
                ).one()
            )
            maxima += [
                await journal_store.message_max_id(source, session_factory=session_factory),
                await question_store.question_max_id(source, session_factory=session_factory),
            ]
            position = None
        if refs is not None:
            if refs.get("review") and maxima[6]:
                aliases = (await db.execute(select(ContactReview.lease_token).where(
                    ContactReview.scope_id == source.scope_id,
                    ContactReview.committed_ref.in_(refs["review"]),
                ))).scalars().all()
                refs["review"].extend(aliases)
            related = []
            if refs.get("turn") or refs.get("reminder"):
                related = list(
                    (
                        await db.scalars(
                            select(ReminderOccurrence.id)
                            .where(
                                or_(
                                    ReminderOccurrence.turn_ref.in_(refs.get("turn", [])),
                                    ReminderOccurrence.task_ref.in_(refs.get("reminder", [])),
                                )
                            )
                            .limit(_SCAN_LIMIT + 1)
                        )
                    ).all()
                )
                if len(related) > _SCAN_LIMIT:
                    reset = True
        candidates = _candidate_queries(source, maxima, refs, related[:_SCAN_LIMIT] if refs is not None else None)
        statement = select(candidates)
        if position is not None:
            stamp, key = position
            statement = statement.where(
                or_(candidates.c.at < stamp, and_(candidates.c.at == stamp, candidates.c.key < key))
            )
        native_rows = (
            await db.execute(statement.order_by(candidates.c.at.desc(), candidates.c.key.desc()).limit(_SCAN_LIMIT + 1))
        ).all()
        extra: list[dict[str, object]] = []
        for kind, reader, maximum in (
            ("message", journal_store.message_candidates, maxima[7]),
            ("question", question_store.question_candidates, maxima[8]),
        ):
            if refs is not None and not refs.get(kind):
                continue
            extra.extend(
                await reader(
                    source,
                    before=position,
                    limit=_SCAN_LIMIT + 1,
                    refs=refs.get(kind) if refs is not None else None,
                    max_id=None if after else maximum,
                    session_factory=session_factory,
                )
            )
        rows = [
            SimpleNamespace(kind=item.kind, ref=item.ref, at=item.at, key=item.key, item=None) for item in native_rows
        ]
        for item in extra:
            stamp = datetime.fromisoformat(item["created_at"]).replace(tzinfo=None)
            rows.append(
                SimpleNamespace(
                    kind=item["kind"], ref=item["key"].split(":", 1)[1], at=stamp, key=item["key"], item=item
                )
            )
        rows.sort(key=lambda item: (item.at, item.key), reverse=True)
        rows = rows[: _SCAN_LIMIT + 1]
        batch = rows[:_SCAN_LIMIT]
        direct_ids = [int(item.ref) for item in batch if item.kind == "direct"]
        direct = (
            {
                turn.id: turn
                for turn in (
                    await db.scalars(
                        select(AgentTurn).options(defer(AgentTurn.final_text)).where(AgentTurn.id.in_(direct_ids))
                    )
                ).all()
            }
            if direct_ids
            else {}
        )
        occurrence_ids = [int(item.ref) for item in batch if item.kind == "occurrence"]
        occurrences = (
            {
                item.id: item
                for item in (
                    await db.scalars(select(ReminderOccurrence).where(ReminderOccurrence.id.in_(occurrence_ids)))
                ).all()
            }
            if occurrence_ids
            else {}
        )
        task_ids = [int(item.ref) for item in batch if item.kind == "reminder"]
        task_refs = {item.task_ref for item in occurrences.values()}
        owned = (
            (
                await db.execute(
                    _source_rows()
                    .options(defer(AgentTurn.final_text))
                    .where(
                        ContextSession.id == source.id,
                        or_(ReminderTask.id.in_(task_ids), ReminderTask.task_ref.in_(task_refs)),
                    )
                )
            ).all()
            if task_ids or task_refs
            else []
        )
        tasks = {task.id: (task, creation_turn) for task, _, creation_turn, _ in owned}
        tasks_by_ref = {task.task_ref: (task, creation_turn) for task, creation_turn in tasks.values()}
        turn_refs = {item.turn_ref for item in occurrences.values() if item.turn_ref}
        native_occurrences = {}
        duplicate_counts = {}
        if turn_refs:
            native_occurrences = {
                turn.turn_ref: (turn, session, native_scope)
                for turn, session, native_scope in (
                    await db.execute(
                        select(AgentTurn, ContextSession, ChatScope)
                        .options(defer(AgentTurn.final_text))
                        .join(ContextSession, ContextSession.id == AgentTurn.session_id)
                        .join(ChatScope, ChatScope.id == ContextSession.scope_id)
                        .where(
                            AgentTurn.turn_ref.in_(turn_refs),
                            AgentTurn.id <= maxima[0],
                            AgentTurn.trigger_kind == "scheduled",
                            ContextSession.purpose == "reminder",
                        )
                    )
                ).all()
            }
            duplicate_counts = dict(
                (
                    await db.execute(
                        select(ReminderOccurrence.turn_ref, func.count())
                        .where(ReminderOccurrence.turn_ref.in_(turn_refs), ReminderOccurrence.id <= maxima[3])
                        .group_by(ReminderOccurrence.turn_ref)
                    )
                ).all()
            )
        companion = CompanionActivity(db, source, tables=tables, event_max=maxima[1], turn_max=maxima[0])
        reviews = [item.ref for item in batch if item.kind == "review"]
        contacts = [item.ref for item in batch if item.kind == "contact"]
        if reviews or contacts:
            await companion.prefetch(reviews, contacts)
        items: list[dict[str, object]] = []
        turns: dict[int, tuple[AgentTurn, ContextSession]] = {}
        processed = 0
        for candidate in batch:
            processed += 1
            base = {"created_at": utc(candidate.at), "scope_ref": scope.scope_ref, "session_ref": source.session_ref}
            item = candidate.item
            if candidate.kind == "direct":
                turn = direct.get(int(candidate.ref))
                if turn is not None:
                    turns[turn.id] = (turn, source)
                    item = {
                        **base,
                        "kind": "turn",
                        "key": f"turn:{turn.turn_ref}",
                        "relation": "direct",
                        "native_session_ref": source.session_ref,
                        "_turn_id": turn.id,
                    }
            elif candidate.kind == "review":
                review = await companion.review(candidate.ref)
                if review is not None:
                    item = {**base, "kind": "review", "key": f"review:{candidate.ref}", "review": review}
            elif candidate.kind == "contact":
                native = await companion.contact(candidate.ref)
                if native is not None:
                    turn, session = native
                    turns[turn.id] = native
                    destination = {
                        "type": "channel",
                        "scope_ref": scope.scope_ref,
                        "platform": scope.platform,
                        "account_id": scope.account_id,
                        "channel_id": scope.channel_id,
                        "platform_user_id": None,
                        "is_source_scope": True,
                    }
                    item = {
                        **base,
                        "kind": "turn",
                        "key": f"turn:{turn.turn_ref}",
                        "relation": "contact",
                        "native_session_ref": session.session_ref,
                        "destination": destination,
                        "_turn_id": turn.id,
                    }
            elif candidate.kind in {"reminder", "occurrence"}:
                occurrence = occurrences.get(int(candidate.ref)) if candidate.kind == "occurrence" else None
                task_pair = tasks_by_ref.get(occurrence.task_ref) if occurrence else tasks.get(int(candidate.ref))
                if task_pair is not None:
                    task, creation_turn = task_pair
                    reminder = {
                        **_project(task, None, scope.scope_ref),
                        "source_turn_ref": creation_turn.turn_ref,
                        "destination": _destination(task, scope),
                    }
                    if occurrence is None:
                        item = {**base, "kind": "reminder", "key": f"reminder:{task.task_ref}", "reminder": reminder}
                    else:
                        native = native_occurrences.get(occurrence.turn_ref)
                        if native is not None:
                            turn, session, target_scope = native
                            valid = (
                                turn.user_id == task.unified_user_id
                                and session.reminder_task_ref == task.task_ref
                                and target_scope.platform == task.platform
                                and target_scope.account_id == task.account_id
                                and duplicate_counts.get(occurrence.turn_ref) == 1
                            )
                            if task.delivery_target_type == "channel":
                                valid = valid and target_scope.channel_id == task.delivery_channel_id
                            elif task.delivery_target_type == "dm":
                                valid = (
                                    valid
                                    and bool(task.platform_user_id)
                                    and task.delivery_user_id == task.platform_user_id
                                )
                            else:
                                valid = False
                            if not valid:
                                native = None
                        projection = _occurrence_projection(occurrence, native[0].turn_ref if native else None)
                        if native is None:
                            item = {
                                **base,
                                "kind": "reminder_occurrence",
                                "key": candidate.key,
                                "reminder": reminder,
                                "occurrence": projection,
                                "destination": reminder["destination"],
                                "recording_status": "invalid" if occurrence.turn_ref else "missing",
                            }
                        else:
                            turn, session, target_scope = native
                            turns[turn.id] = (turn, session)
                            destination = _destination(task, scope, target_scope)
                            reminder["destination"] = destination
                            item = {
                                **base,
                                "kind": "turn",
                                "key": f"turn:{turn.turn_ref}",
                                "relation": "reminder",
                                "native_session_ref": session.session_ref,
                                "reminder": reminder,
                                "occurrence": projection,
                                "destination": destination,
                                "_turn_id": turn.id,
                            }
                            if after:
                                removed.append(candidate.key)
            if item is not None and item["key"] not in {existing["key"] for existing in items}:
                item.pop("_id", None)
                items.append(item)
            if not after and len(items) == limit:
                break
        revision_refs: dict[str, list[str]] = {}
        dependencies: dict[str, list[tuple[str, str]]] = {}
        for item in items:
            kind, ref = item["key"].split(":", 1)
            keys = [("reminder_occurrence" if kind == "occurrence" else kind, ref)]
            review = item.get("review")
            if isinstance(review, dict) and review.get("committed_ref"):
                keys.append(("review", review["committed_ref"]))
            reminder = item.get("reminder")
            occurrence = item.get("occurrence")
            if isinstance(reminder, dict):
                task_ref = reminder["task_ref"]
                keys.append(("reminder", task_ref))
                if isinstance(occurrence, dict):
                    keys.append(("reminder_occurrence", f"{task_ref}:{occurrence['sequence']}"))
            dependencies[item["key"]] = keys
            for revision_kind, revision_ref in keys:
                revision_refs.setdefault(revision_kind, []).append(revision_ref)
        revisions = await activity_revisions(source, refs=revision_refs, session_factory=session_factory)
        for item in items:
            item["revision"] = max(
                item.get("revision", 0), *(revisions.get(key, 0) for key in dependencies[item["key"]])
            )
        next_cursor = None
        if not after and processed and processed < len(rows):
            boundary = rows[processed - 1]
            next_cursor = _cursor(source, maxima, (boundary.at, boundary.key), change_cursor)
        if after and len(rows) > _SCAN_LIMIT:
            reset = True
        return {
            "items": list(reversed(items)),
            "next_cursor": next_cursor,
            "change_cursor": change_cursor,
            "removed_keys": removed,
            "has_more_changes": changes["has_more_changes"],
            "reset_required": reset,
            "coverage": coverage,
            "_turns": turns,
        }
