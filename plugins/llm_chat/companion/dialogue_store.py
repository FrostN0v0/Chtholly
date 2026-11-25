"""Finite ambient/contact claims; idle continuations own no timer or model work."""
from __future__ import annotations
from dataclasses import dataclass
from datetime import datetime
from sqlalchemy import select
from entari_plugin_database import Base
from .types import ScopePolicySnapshot
from . import dialogue_models  # noqa: F401 -- register the original read-only historical ORM module
from .dialogue_run_models import DialogueRun, OWNED_TABLES
from .persistence import session, transaction, token, naive
from ..models import ChatScope, ScopePersonaSelection
from ..session_manager import ScopeIdentity
from ..scope_policy_store import load_scope_policy


@dataclass(frozen=True, slots=True)
class DialogueRunSnapshot:
    scope: ChatScope
    policy: ScopePolicySnapshot
    revision: int
    status: str
    run_token: str | None


async def resolve_id(scope_id: int, *, session_factory=None):
    async with session(session_factory) as db:
        scope = await db.get(ChatScope, scope_id)
        policy = await load_scope_policy(db, scope_id)
        selection = await db.get(ScopePersonaSelection, scope_id)
        if (scope is None or policy is None or (selection is not None and selection.persona_key != policy.persona_key)
                or not (policy.participation == "ambient" or policy.proactive_contact)):
            return None
        return scope, policy


async def resolve_scope(identity: ScopeIdentity, *, session_factory=None):
    async with session(session_factory) as db:
        scope_id = await db.scalar(select(ChatScope.id).where(
            ChatScope.platform == identity.platform, ChatScope.account_id == identity.account_id,
            ChatScope.channel_id == identity.channel_id))
    return await resolve_id(scope_id, session_factory=session_factory) if scope_id is not None else None


async def valid(policy, *, session_factory=None):
    current = await resolve_id(policy.scope_id, session_factory=session_factory)
    return current is not None and (current[1].revision, current[1].persona_key) == (policy.revision, policy.persona_key)


async def initialize_store(*, now: datetime, session_factory=None):
    async with transaction(session_factory) as db:
        connection = await db.connection()
        await connection.run_sync(lambda conn: Base.metadata.create_all(conn, tables=list(OWNED_TABLES), checkfirst=True))
        for row in (await db.scalars(select(DialogueRun).where(DialogueRun.status == "running"))).all():
            row.status, row.run_token = "unknown", None
            row.revision += 1
            row.updated_at = naive(now)


async def begin(policy, *, now: datetime, session_factory=None):
    async with transaction(session_factory) as db:
        current = await load_scope_policy(db, policy.scope_id)
        if current is None or (current.revision, current.persona_key) != (policy.revision, policy.persona_key):
            return None
        row = await db.get(DialogueRun, policy.scope_id)
        if row is not None and row.status == "running":
            return None
        if row is None:
            row = DialogueRun(scope_id=policy.scope_id, policy_revision=policy.revision,
                              persona_key=policy.persona_key, revision=0, confirmed_deliveries=0)
            db.add(row)
        row.policy_revision, row.persona_key = policy.revision, policy.persona_key
        row.revision += 1
        row.status, row.run_token, row.updated_at = "running", token("dialogue"), naive(now)
        return row.run_token


async def finish(policy, run_token: str, decision, *, status: str, confirmed_deliveries: int,
                 now: datetime, session_factory=None, cancelled=None):
    if status not in {"completed", "unknown", "failed", "cancelled"}:
        raise ValueError("Invalid dialogue outcome status")
    async with transaction(session_factory) as db:
        row = await db.get(DialogueRun, policy.scope_id)
        if row is None or row.run_token != run_token or row.status != "running":
            return None
        current = await load_scope_policy(db, policy.scope_id)
        if ((cancelled is not None and cancelled()) or current is None
                or (current.revision, current.persona_key) != (policy.revision, policy.persona_key)):
            status = "cancelled"
        row.status, row.run_token = ("idle" if status == "completed" else status), None
        row.revision += 1
        row.confirmed_deliveries += confirmed_deliveries
        row.updated_at = naive(now)
        scope = await db.get(ChatScope, policy.scope_id)
        return DialogueRunSnapshot(scope, current, row.revision, row.status, None) if current else None


async def cancel(scope_id, *, now, session_factory=None, expected=None):
    async with transaction(session_factory) as db:
        row = await db.get(DialogueRun, scope_id)
        if row is not None and (expected is None or (row.revision, row.run_token) == (expected.revision, expected.run_token)):
            row.status, row.run_token = "cancelled", None
            row.revision += 1
            row.updated_at = naive(now)
