"""Member-local passive continuation with revision-checked settlement."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from sqlalchemy import update
from .participant_exchange_models import ParticipantExchange, OWNED_TABLES
from .companion.persistence import transaction, token, naive
from .scope_policy_store import load_scope_policy


@dataclass(frozen=True, slots=True)
class ExchangeClaim:
    scope_id: int
    platform_user_id: str
    exchange_ref: str
    revision: int
    policy_revision: int
    persona_key: str


async def initialize_exchanges(db, *, now):
    """Startup recovery never replays running/unknown input."""
    connection = await db.connection()
    from entari_plugin_database import Base
    await connection.run_sync(lambda conn: Base.metadata.create_all(conn, tables=list(OWNED_TABLES), checkfirst=True))
    await db.execute(update(ParticipantExchange).where(ParticipantExchange.status == "running").values(
        status="closed", revision=ParticipantExchange.revision + 1, updated_at=naive(now)))


async def can_follow(db, scope_id: int, platform_user_id: str, policy) -> bool:
    if policy.participation == "directed":
        return False
    row = await db.get(ParticipantExchange, (scope_id, platform_user_id))
    return bool(row and row.status == "listening" and row.policy_revision == policy.revision
                and row.persona_key == policy.persona_key)


async def begin_exchange(policy, platform_user_id: str, turn_id: int, *, session_factory=None) -> ExchangeClaim | None:
    async with transaction(session_factory) as db:
        current = await load_scope_policy(db, policy.scope_id)
        if current is None or (current.revision, current.persona_key) != (policy.revision, policy.persona_key):
            return None
        row = await db.get(ParticipantExchange, (policy.scope_id, platform_user_id))
        if row is None:
            row = ParticipantExchange(scope_id=policy.scope_id, platform_user_id=platform_user_id,
                                      exchange_ref=token("exchange"), revision=0, policy_revision=policy.revision,
                                      participation=policy.participation, persona_key=policy.persona_key)
            db.add(row)
        elif row.status == "closed" or (row.policy_revision, row.persona_key) != (policy.revision, policy.persona_key):
            row.exchange_ref = token("exchange")
        row.revision += 1
        row.policy_revision, row.persona_key = policy.revision, policy.persona_key
        row.participation, row.status, row.last_turn_id = policy.participation, "running", turn_id
        row.updated_at = datetime.utcnow()
        return ExchangeClaim(row.scope_id, row.platform_user_id, row.exchange_ref, row.revision,
                             row.policy_revision, row.persona_key)


async def settle_exchange(claim: ExchangeClaim, *, status: str, confirmed: int, attempts: int,
                          continuation: str = "listen", session_factory=None) -> None:
    async with transaction(session_factory) as db:
        row = await db.get(ParticipantExchange, (claim.scope_id, claim.platform_user_id))
        if row is None or (row.exchange_ref, row.revision) != (claim.exchange_ref, claim.revision):
            return
        policy = await load_scope_policy(db, claim.scope_id)
        listening = (status == "completed" and confirmed > 0 and attempts == confirmed
                     and continuation == "listen" and policy is not None
                     and policy.participation != "directed"
                     and (policy.revision, policy.persona_key) == (claim.policy_revision, claim.persona_key))
        row.status = "listening" if listening else "closed"
        row.updated_at = datetime.utcnow()


async def close_scope_exchanges(scope_id: int, *, platform_user_id=None, session_factory=None):
    async with transaction(session_factory) as db:
        query = update(ParticipantExchange).where(ParticipantExchange.scope_id == scope_id,
                                                ParticipantExchange.status != "closed")
        if platform_user_id is not None:
            query = query.where(ParticipantExchange.platform_user_id == platform_user_id)
        await db.execute(query.values(status="closed", revision=ParticipantExchange.revision + 1,
                                     updated_at=datetime.utcnow()))
