"""Historical ownership checks for companion entries in an ordinary conversation."""

from __future__ import annotations

from typing import Any
from datetime import datetime
from collections.abc import Mapping

from sqlalchemy import case, func, select, tuple_
from sqlalchemy.orm import defer

from .models import AgentTurn, AgentEvent, ContextSession, SessionPersonaSnapshot
from .agent_events import load_event_payload
from .legacy_companion_models import CompanionMember, CompanionContact
from .companion_admin_queries import _native_link, _evidence_links
from .companion_admin_projection import utc, json_object
from .session_review_records import ReviewRecord, archive_tables, review_records, review_record


def _recorded_pairs(state: object, proposal: object) -> set[tuple[str, int]]:
    """Read all recorded evidence, rather than truncating a history association."""
    pairs: set[tuple[str, int]] = set()

    def collect(value: object, field: str = "evidence_turn_ids") -> None:
        if not isinstance(value, Mapping) or not isinstance(value.get("member_ref"), str):
            return
        ids = value.get(field)
        if isinstance(ids, list):
            pairs.update((value["member_ref"], item) for item in ids if type(item) is int and 0 < item <= 2**63 - 1)

    if isinstance(state, Mapping) and isinstance(state.get("members"), list):
        for member in state["members"]:
            collect(member, "known_evidence_turn_ids")
            if not isinstance(member, Mapping):
                continue
            if isinstance(member.get("attention"), list):
                for attention in member["attention"]:
                    collect(attention)
            if isinstance(member.get("episodes"), list):
                for episode in member["episodes"]:
                    if isinstance(episode, Mapping):
                        collect({"member_ref": member.get("member_ref"), "evidence_turn_ids": [episode.get("turn_id")]})
    if isinstance(proposal, Mapping):
        collect(proposal.get("contact"))
        if isinstance(proposal.get("attention"), list):
            for attention in proposal["attention"]:
                collect(attention)
    return pairs


class CompanionActivity:
    def __init__(self, db: Any, source: ContextSession, *, tables: frozenset[str], event_max: int, turn_max: int):
        self.db, self.source = db, source
        self.tables = tables
        self.event_max, self.turn_max = event_max, turn_max
        self.reviews: dict[str, dict[str, object] | None] = {}
        self.rows: dict[str, ReviewRecord] = {}
        self.contacts: dict[str, CompanionContact] = {}
        self.native_reviews: dict[str, tuple[AgentTurn, ContextSession]] = {}
        self.native_contacts: dict[str, tuple[AgentTurn, ContextSession]] = {}
        self.personas: dict[int, object] = {}
        self.starts: dict[int, list[dict[str, object]]] = {}
        self.payloads: dict[tuple[int, str, str | None], dict[str, object] | None] = {}
        self.members: dict[tuple[int, str, str], CompanionMember] = {}
        self.contact_counts: dict[int, int] = {}
        self.loaded_reviews: set[str] = set()
        self.loaded_contacts: set[str] = set()
        self.legacy_links: dict[str, bool] = {}

    async def prefetch(self, review_refs: list[str], contact_refs: list[str]) -> None:
        missing_contacts = set(contact_refs) - self.loaded_contacts
        self.loaded_contacts.update(missing_contacts)
        if missing_contacts and CompanionContact.__tablename__ in self.tables:
            contacts = list(
                (
                    await self.db.scalars(
                        select(CompanionContact).where(
                            CompanionContact.attempt_ref.in_(missing_contacts),
                            CompanionContact.scope_id == self.source.scope_id,
                        )
                    )
                ).all()
            )
            self.contacts.update((row.attempt_ref, row) for row in contacts)
            review_refs = [*review_refs, *(row.origin_review_token for row in contacts)]
            ids = {row.turn_id for row in contacts if row.turn_id is not None}
            if ids:
                native = (
                    await self.db.execute(
                        select(AgentTurn, ContextSession)
                        .options(defer(AgentTurn.final_text))
                        .join(ContextSession, ContextSession.id == AgentTurn.session_id)
                        .where(
                            AgentTurn.id.in_(ids),
                            ContextSession.scope_id == self.source.scope_id,
                            ContextSession.purpose == "companion",
                            AgentTurn.trigger_kind == "autonomous",
                        )
                    )
                ).all()
                by_id = {turn.id: (turn, session) for turn, session in native}
                for contact in contacts:
                    pair = by_id.get(contact.turn_id)
                    if pair is not None and pair[0].user_id == contact.user_id:
                        self.native_contacts[contact.attempt_ref] = pair
                self.contact_counts.update(
                    (
                        await self.db.execute(
                            select(CompanionContact.turn_id, func.count())
                            .where(CompanionContact.turn_id.in_(ids))
                            .group_by(CompanionContact.turn_id)
                        )
                    ).all()
                )
            member_keys = [(row.scope_id, row.persona_key, row.member_ref) for row in contacts]
            if member_keys and CompanionMember.__tablename__ in self.tables:
                members = (
                    await self.db.scalars(
                        select(CompanionMember).where(
                            tuple_(
                                CompanionMember.scope_id, CompanionMember.persona_key, CompanionMember.member_ref
                            ).in_(member_keys)
                        )
                    )
                ).all()
                self.members.update(((row.scope_id, row.persona_key, row.member_ref), row) for row in members)
        missing_reviews = set(review_refs) - self.loaded_reviews
        self.loaded_reviews.update(missing_reviews)
        candidates = review_records(self.tables) if missing_reviews else None
        if candidates is not None:
            reviews = [review_record(row) for row in (await self.db.execute(select(candidates).where(
                (candidates.c.lease_token.in_(missing_reviews) | candidates.c.committed_ref.in_(missing_reviews)),
                candidates.c.scope_id == self.source.scope_id,
            ))).all()]
            self.rows.update((row.lease_token, row) for row in reviews)
            self.rows.update((row.committed_ref, row) for row in reviews if row.committed_ref)
            lease = func.json_extract(
                case((func.json_valid(AgentEvent.payload_json) == 1, AgentEvent.payload_json), else_="{}"),
                "$.lease_token",
            )
            ranked = (
                select(
                    AgentEvent.id.label("id"),
                    lease.label("lease"),
                    func.row_number().over(partition_by=lease, order_by=AgentEvent.id).label("rank"),
                    func.count().over(partition_by=lease).label("count"),
                )
                .join(AgentTurn, AgentTurn.id == AgentEvent.turn_id)
                .join(ContextSession, ContextSession.id == AgentTurn.session_id)
                .where(
                    lease.in_([row.lease_token for row in reviews]),
                    AgentEvent.event_type == "companion_reflection",
                    AgentEvent.status == "started",
                    AgentEvent.model_visible.is_(False),
                    ContextSession.scope_id == self.source.scope_id,
                    ContextSession.purpose == "companion_reflection",
                    AgentTurn.trigger_kind == "reflection",
                )
                .subquery()
            )
            rows = (
                await self.db.execute(
                    select(ranked.c.lease, ranked.c.count, AgentTurn, ContextSession)
                    .select_from(ranked)
                    .options(defer(AgentTurn.final_text))
                    .join(AgentEvent, AgentEvent.id == ranked.c.id)
                    .join(AgentTurn, AgentTurn.id == AgentEvent.turn_id)
                    .join(ContextSession, ContextSession.id == AgentTurn.session_id)
                    .where(ranked.c.rank == 1)
                )
            ).all()
            self.native_reviews.update((ref, (turn, session)) for ref, count, turn, session in rows if count == 1)
            for review in reviews:
                if review.committed_ref and review.lease_token in self.native_reviews:
                    self.native_reviews[review.committed_ref] = self.native_reviews[review.lease_token]
        natives = [*self.native_reviews.values(), *self.native_contacts.values()]
        sessions = {self.source.id, *(session.id for _, session in natives)}
        missing_sessions = sessions - self.personas.keys()
        if missing_sessions:
            self.personas.update((key, None) for key in missing_sessions)
            rows = (
                await self.db.execute(
                    select(
                        SessionPersonaSnapshot.session_id,
                        func.json_extract(
                            case(
                                (
                                    func.json_valid(SessionPersonaSnapshot.snapshot_json) == 1,
                                    SessionPersonaSnapshot.snapshot_json,
                                ),
                                else_="{}",
                            ),
                            "$.key",
                        ),
                    ).where(SessionPersonaSnapshot.session_id.in_(missing_sessions))
                )
            ).all()
            self.personas.update((session_id, (key,)) for session_id, key in rows)
        turn_ids = {turn.id for turn, _ in natives} - self.starts.keys()
        if not turn_ids:
            return
        self.starts.update((turn_id, []) for turn_id in turn_ids)
        payload = case((func.json_valid(AgentEvent.payload_json) == 1, AgentEvent.payload_json), else_="{}")
        start_rank = (
            select(
                AgentEvent.id,
                func.row_number().over(partition_by=AgentEvent.turn_id, order_by=AgentEvent.sequence).label("rank"),
            )
            .where(
                AgentEvent.turn_id.in_(turn_ids),
                AgentEvent.event_type == "companion_reflection",
                AgentEvent.status == "started",
                AgentEvent.model_visible.is_(False),
                AgentEvent.id <= self.event_max,
            )
            .subquery()
        )
        start_rows = (
            await self.db.execute(
                select(
                    AgentEvent.turn_id,
                    func.json_extract(payload, "$.lease_token"),
                    func.json_type(payload, "$.source_session_ref"),
                    func.json_extract(payload, "$.source_session_ref"),
                )
                .join(start_rank, start_rank.c.id == AgentEvent.id)
                .where(start_rank.c.rank <= 2)
            )
        ).all()
        for turn_id, lease_token, source_type, source_ref in start_rows:
            value = {"lease_token": lease_token}
            if source_type is not None:
                value["source_session_ref"] = source_ref
            self.starts[turn_id].append(value)
        for turn_id in turn_ids:
            for kind, status in (
                ("companion_state", None),
                ("companion_reflection", "succeeded"),
                ("context_snapshot", None),
            ):
                self.payloads[(turn_id, kind, status)] = None
        latest = (
            select(
                AgentEvent.id,
                func.row_number()
                .over(partition_by=(AgentEvent.turn_id, AgentEvent.event_type), order_by=AgentEvent.sequence.desc())
                .label("rank"),
            )
            .where(
                AgentEvent.turn_id.in_(turn_ids),
                AgentEvent.event_type.in_(("companion_state", "companion_reflection", "context_snapshot")),
                (AgentEvent.event_type != "companion_reflection") | (AgentEvent.status == "succeeded"),
                AgentEvent.model_visible.is_(False),
                AgentEvent.id <= self.event_max,
            )
            .subquery()
        )
        rows = (
            await self.db.execute(
                select(
                    AgentEvent.turn_id,
                    AgentEvent.event_type,
                    AgentEvent.status,
                    case(
                        (
                            AgentEvent.event_type == "context_snapshot",
                            func.json_extract(payload, "$.selection.ordinary_chat"),
                        ),
                        else_=AgentEvent.payload_json,
                    ),
                )
                .join(latest, latest.c.id == AgentEvent.id)
                .where(latest.c.rank == 1)
                .order_by(AgentEvent.sequence)
            )
        ).all()
        for turn_id, kind, status, raw in rows:
            value = json_object(raw)
            if kind == "context_snapshot":
                value = {"selection": {"ordinary_chat": value}}
            self.payloads[(turn_id, kind, status)] = value
            self.payloads[(turn_id, kind, None)] = value

    def persona_matches(self, session: ContextSession, persona_key: str) -> bool:
        stored = self.personas.get(session.id)
        return stored is None or stored == (persona_key,)

    async def _prepare_legacy(self) -> None:
        grouped: dict[str, list[tuple[ReviewRecord, set[tuple[str, int]]]]] = {}
        for ref, row in self.rows.items():
            if ref in self.legacy_links:
                continue
            self.legacy_links[ref] = False
            native = self.native_reviews.get(ref)
            starts = self.starts.get(native[0].id, []) if native else []
            if not row.legacy or native is None or len(starts) != 1 or "source_session_ref" in starts[0]:
                continue
            state = await self._private_payload(native[0].id, "companion_state")
            proposal = await self._private_payload(native[0].id, "companion_reflection", status="succeeded")
            pairs = _recorded_pairs(state, proposal.get("proposal") if proposal else None)
            pairs.update(_recorded_pairs(None, {"contact": json_object(row.contact_proposal_json)}))
            pairs = {pair for pair in pairs if pair[1] <= self.turn_max}
            if pairs:
                grouped.setdefault(row.persona_key, []).append((row, pairs))
        for reviews in grouped.values():
            latest = max((row for row, _ in reviews), key=lambda row: row.started_at)
            pairs = sorted(set().union(*(pairs for _, pairs in reviews)))
            links = {}
            for offset in range(0, len(pairs), 100):
                batch = await _evidence_links(
                    self.db,
                    latest,
                    set(pairs[offset : offset + 100]),
                    tables=self.tables,
                    source_session_id=self.source.id,
                    include_finished_at=True,
                )
                links.update(((link["member_ref"], link["turn_id"]), link["_finished_at"]) for link in batch)
            for row, requested in reviews:
                self.legacy_links[row.lease_token] = any(
                    pair in links and links[pair] <= row.started_at for pair in requested
                )

    async def review(self, review_ref: str) -> dict[str, object] | None:
        if review_ref in self.reviews:
            return self.reviews[review_ref]
        self.reviews[review_ref] = None
        await self.prefetch([review_ref], [])
        row = self.rows.get(review_ref)
        if row is None or not self.persona_matches(self.source, row.persona_key):
            return None
        native = self.native_reviews.get(review_ref)
        if native is None:
            # There is no saved source column on legacy review rows. Never infer one.
            return None
        turn, session = native
        if session.reminder_task_ref or turn.id > self.turn_max or not self.persona_matches(session, row.persona_key):
            return None
        starts = self.starts.get(turn.id, [])
        if len(starts) != 1:
            return None
        start = starts[0]
        if start.get("lease_token") != row.lease_token:
            return None
        if "source_session_ref" in start:
            if start.get("source_session_ref") != self.source.session_ref or self.source.created_at > row.started_at:
                return None
        else:
            # Native member ownership is shared across the bounded review page.
            await self._prepare_legacy()
            if not self.legacy_links.get(review_ref, False):
                return None
        result: dict[str, object] = {
            "review_ref": row.lease_token,
            "persona_key": row.persona_key,
            "status": row.status,
            "reason": row.reason[:1000],
            "started_at": utc(row.started_at),
            "finished_at": utc(row.finished_at),
            "committed": bool(row.committed),
            "committed_ref": row.committed_ref,
            "native_turn": _native_link(native),
        }
        self.reviews[review_ref] = result
        return result

    async def _private_payload(self, turn_id: int, kind: str, *, status: str | None = None) -> dict[str, object] | None:
        if (turn_id, kind, status) in self.payloads:
            return self.payloads[(turn_id, kind, status)]
        statement = select(AgentEvent).where(
            AgentEvent.turn_id == turn_id,
            AgentEvent.event_type == kind,
            AgentEvent.model_visible.is_(False),
            AgentEvent.id <= self.event_max,
        )
        if status is not None:
            statement = statement.where(AgentEvent.status == status)
        event = await self.db.scalar(statement.order_by(AgentEvent.sequence.desc()).limit(1))
        return load_event_payload(event) if event is not None else None

    async def contact(self, attempt_ref: str) -> tuple[AgentTurn, ContextSession] | None:
        await self.prefetch([], [attempt_ref])
        contact = self.contacts.get(attempt_ref)
        if contact is None or contact.turn_id is None:
            return None
        native = self.native_contacts.get(attempt_ref)
        if native is None or self.contact_counts.get(contact.turn_id) != 1:
            return None
        member = self.members.get((contact.scope_id, contact.persona_key, contact.member_ref))
        if member is None or (member.user_id, member.platform_user_id) != (contact.user_id, contact.platform_user_id):
            return None
        turn, session = native
        if (
            session.reminder_task_ref
            or turn.id > self.turn_max
            or not self.persona_matches(session, contact.persona_key)
        ):
            return None
        if not self.persona_matches(self.source, contact.persona_key):
            return None
        cached = self.payloads.get((turn.id, "context_snapshot", None))
        snapshot = cached.get("selection", {}).get("ordinary_chat") if cached else None
        if isinstance(snapshot, str):
            snapshot = json_object(snapshot)
        if (
            isinstance(snapshot, Mapping)
            and snapshot.get("session_ref") == self.source.session_ref
            and snapshot.get("status") in {"present", "empty"}
            and self.source.created_at <= turn.created_at
        ):
            return turn, session
        origin = self.rows.get(contact.origin_review_token)
        if (
            origin is not None
            and origin.persona_key == contact.persona_key
            and await self.review(contact.origin_review_token) is not None
        ):
            return turn, session
        return None


async def review_activity_sources_many(
    db: Any, scope_id: int, review_refs: list[str], *, event_max: int, turn_max: int
) -> dict[str, list[str]]:
    """Batch native ownership, snapshots and source sessions for a review page."""
    result: dict[str, list[str]] = {ref: [] for ref in review_refs}
    if not review_refs:
        return result
    placeholder = ContextSession(id=0, scope_id=scope_id, sequence=0, session_ref="", created_at=datetime.min)
    tables = await archive_tables(db)
    reader = CompanionActivity(db, placeholder, tables=tables, event_max=event_max, turn_max=turn_max)
    await reader.prefetch(review_refs, [])
    explicit: dict[str, set[str]] = {}
    legacy_turns: dict[str, set[int]] = {}
    for ref in review_refs:
        review = reader.rows.get(ref)
        native = reader.native_reviews.get(ref)
        if review is None or native is None or native[0].id > turn_max:
            continue
        starts = reader.starts.get(native[0].id, [])
        if len(starts) != 1 or starts[0].get("lease_token") != review.lease_token:
            continue
        start = starts[0]
        if "source_session_ref" in start:
            source_ref = start.get("source_session_ref")
            if isinstance(source_ref, str) and 1 <= len(source_ref) <= 200:
                explicit.setdefault(source_ref, set()).add(ref)
        elif review.legacy:
            state = await reader._private_payload(native[0].id, "companion_state")
            proposal = await reader._private_payload(native[0].id, "companion_reflection", status="succeeded")
            pairs = _recorded_pairs(state, proposal.get("proposal") if proposal else None)
            pairs.update(_recorded_pairs(None, {"contact": json_object(review.contact_proposal_json)}))
            legacy_turns[ref] = {turn_id for _, turn_id in pairs if turn_id <= turn_max}
    sources: dict[int, ContextSession] = {}
    candidates: dict[int, set[str]] = {}
    if explicit:
        rows = (
            await db.scalars(
                select(ContextSession).where(
                    ContextSession.scope_id == scope_id,
                    ContextSession.purpose == "chat",
                    ContextSession.reminder_task_ref == "",
                    ContextSession.session_ref.in_(explicit),
                )
            )
        ).all()
        for source in rows:
            sources[source.id] = source
            candidates.setdefault(source.id, set()).update(explicit[source.session_ref])
    ids = sorted(set().union(*legacy_turns.values())) if legacy_turns else []
    for offset in range(0, len(ids), 100):
        rows = (
            await db.execute(
                select(AgentTurn.id, ContextSession)
                .join(ContextSession, ContextSession.id == AgentTurn.session_id)
                .where(
                    AgentTurn.id.in_(ids[offset : offset + 100]),
                    ContextSession.scope_id == scope_id,
                    ContextSession.purpose == "chat",
                    ContextSession.reminder_task_ref == "",
                )
            )
        ).all()
        for turn_id, source in rows:
            sources[source.id] = source
            candidates.setdefault(source.id, set()).update(
                ref for ref, turn_ids in legacy_turns.items() if turn_id in turn_ids
            )
    if sources:
        reader.personas.update((key, None) for key in sources)
        payload = case(
            (func.json_valid(SessionPersonaSnapshot.snapshot_json) == 1, SessionPersonaSnapshot.snapshot_json),
            else_="{}",
        )
        snapshots = (
            await db.execute(
                select(SessionPersonaSnapshot.session_id, func.json_extract(payload, "$.key")).where(
                    SessionPersonaSnapshot.session_id.in_(sources)
                )
            )
        ).all()
        reader.personas.update((key, (value,)) for key, value in snapshots)
    for source_id, refs in candidates.items():
        scoped = CompanionActivity(db, sources[source_id], tables=tables, event_max=event_max, turn_max=turn_max)
        for attribute in (
            "rows",
            "contacts",
            "native_reviews",
            "native_contacts",
            "personas",
            "starts",
            "payloads",
            "members",
            "contact_counts",
            "loaded_reviews",
            "loaded_contacts",
        ):
            setattr(scoped, attribute, getattr(reader, attribute))
        for ref in refs:
            if await scoped.review(ref) is not None:
                result[ref].append(sources[source_id].session_ref)
    return {ref: sorted(values) for ref, values in result.items()}
