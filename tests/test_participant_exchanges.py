"""Real SQLite contracts for passive member continuation and policy fences."""
from __future__ import annotations
import json
from datetime import timedelta
import pytest
from satori import Channel, ChannelType
from native_chat_helpers import NOW, scope, set_policy
from plugins.llm_chat.models import MigrationState, ScopePersonaSelection
from plugins.llm_chat.scope_policy_migration import MIGRATION_KEY
from plugins.llm_chat.scope_policy_models import ScopeChannelKind, ScopePolicy
from plugins.llm_chat.scope_policy_store import (
    ScopePolicyConflict, bind_scope_channel, ensure_scope_policy, load_scope_policy, update_scope_policy,
)
from plugins.llm_chat.participant_exchange_models import ParticipantExchange
from plugins.llm_chat.participant_exchanges import (
    begin_exchange, settle_exchange, can_follow, close_scope_exchanges, initialize_exchanges,
)

pytest_plugins = ["native_chat_helpers"]


async def row(database, scope_id, member="alice"):
    async with database.factory() as db:
        return await db.get(ParticipantExchange, (scope_id, member))


@pytest.mark.asyncio
async def test_confirmed_reply_allows_only_its_actual_member(chat_db):
    native = await scope(chat_db)
    policy = await set_policy(native.id)
    claim = await begin_exchange(policy, "alice", 10, session_factory=chat_db.factory)
    await settle_exchange(claim, status="completed", confirmed=1, attempts=1, session_factory=chat_db.factory)
    async with chat_db.factory() as db:
        assert await can_follow(db, native.id, "alice", policy)
        assert not await can_follow(db, native.id, "bob", policy)
        assert not await can_follow(db, native.id, "quoted-alice", policy)
    assert (await row(chat_db, native.id)).status == "listening"
    assert (await row(chat_db, native.id)).last_turn_id == 10


@pytest.mark.asyncio
@pytest.mark.parametrize("status,confirmed,attempts,continuation", [
    ("silent", 0, 0, "listen"), ("declined", 1, 1, "listen"),
    ("partial", 1, 2, "listen"), ("unknown", 0, 1, "listen"),
    ("failed", 1, 1, "listen"), ("cancelled", 1, 1, "listen"),
    ("waiting_input", 1, 1, "listen"), ("completed", 1, 1, "end"),
    ("completed", 1, 2, "listen"), ("completed", 0, 0, "listen"),
])
async def test_unconfirmed_or_ended_turns_never_listen(chat_db, status, confirmed, attempts, continuation):
    native = await scope(chat_db)
    policy = await set_policy(native.id)
    claim = await begin_exchange(policy, "alice", 10, session_factory=chat_db.factory)
    await settle_exchange(claim, status=status, confirmed=confirmed, attempts=attempts,
                          continuation=continuation, session_factory=chat_db.factory)
    assert (await row(chat_db, native.id)).status == "closed"


@pytest.mark.asyncio
async def test_retraction_and_new_owner_cannot_be_reopened_by_old_settlement(chat_db):
    native = await scope(chat_db)
    policy = await set_policy(native.id)
    old = await begin_exchange(policy, "alice", 10, session_factory=chat_db.factory)
    await close_scope_exchanges(native.id, session_factory=chat_db.factory)
    closed = await row(chat_db, native.id)
    await close_scope_exchanges(native.id, session_factory=chat_db.factory)
    assert (await row(chat_db, native.id)).revision == closed.revision
    new = await begin_exchange(policy, "alice", 11, session_factory=chat_db.factory)
    await settle_exchange(old, status="completed", confirmed=1, attempts=1, session_factory=chat_db.factory)
    assert (await row(chat_db, native.id)).status == "running"
    assert new.exchange_ref != old.exchange_ref
    await settle_exchange(new, status="completed", confirmed=1, attempts=1, session_factory=chat_db.factory)
    assert (await row(chat_db, native.id)).status == "listening"


@pytest.mark.asyncio
async def test_restart_keeps_passive_listening_but_never_replays_running(chat_db):
    native = await scope(chat_db)
    policy = await set_policy(native.id)
    listening = await begin_exchange(policy, "alice", 10, session_factory=chat_db.factory)
    await settle_exchange(listening, status="completed", confirmed=1, attempts=1, session_factory=chat_db.factory)
    await begin_exchange(policy, "bob", 11, session_factory=chat_db.factory)
    async with chat_db.factory() as db, db.begin():
        await initialize_exchanges(db, now=NOW)
    assert (await row(chat_db, native.id, "alice")).status == "listening"
    assert (await row(chat_db, native.id, "bob")).status == "closed"


@pytest.mark.asyncio
async def test_policy_cas_preserves_persona_binding_and_fences_exchange(chat_db):
    native = await scope(chat_db)
    policy = await set_policy(native.id)
    claim = await begin_exchange(policy, "alice", 10, session_factory=chat_db.factory)
    current = await update_scope_policy(native.id, expected_revision=policy.revision,
        participation="directed", persona_key="beta", now=NOW,
        session_factory=chat_db.factory, explicit_persona=True)
    assert current.revision == policy.revision + 1
    async with chat_db.factory() as db:
        assert (await db.get(ScopePersonaSelection, native.id)).persona_key == "beta"
        assert not await can_follow(db, native.id, "alice", current)
    await settle_exchange(claim, status="completed", confirmed=1, attempts=1, session_factory=chat_db.factory)
    assert (await row(chat_db, native.id)).status == "closed"
    with pytest.raises(ScopePolicyConflict):
        await update_scope_policy(native.id, expected_revision=policy.revision, participation="followup",
            persona_key="alpha", now=NOW, session_factory=chat_db.factory)
    with pytest.raises(ValueError, match="Invalid scope policy"):
        await update_scope_policy(native.id, expected_revision=current.revision, participation="outreach",
            persona_key="beta", now=NOW, session_factory=chat_db.factory)
    same = await update_scope_policy(native.id, expected_revision=current.revision,
        participation="directed", persona_key="beta", now=NOW, session_factory=chat_db.factory)
    assert same == current


@pytest.mark.asyncio
async def test_missing_old_policy_is_not_a_new_followup_scope(chat_db):
    native = await scope(chat_db)
    async with chat_db.factory() as db, db.begin():
        marker = await db.get(MigrationState, MIGRATION_KEY)
        marker.details_json = json.dumps({"last_legacy_scope_id": native.id})
        existing = await db.get(ScopePolicy, native.id)
        if existing is not None:
            await db.delete(existing)
    async with chat_db.factory() as db:
        assert await load_scope_policy(db, native.id) is None
        with pytest.raises(RuntimeError, match="Historical scope"):
            await ensure_scope_policy(db, native, "alpha", now=NOW)


@pytest.mark.asyncio
async def test_new_scope_defaults_followup(chat_db):
    native = await scope(chat_db)
    async with chat_db.factory() as db, db.begin():
        policy = await ensure_scope_policy(db, native, "alpha", now=NOW)
    assert policy.participation == "followup"
    assert policy.revision == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("details", ["null", "[]", "{}", '{"last_legacy_scope_id":true}',
    '{"last_legacy_scope_id":-1}', '{"last_legacy_scope_id":NaN}', '{"last_legacy_scope_id":"0"}', "not-json"])
async def test_corrupt_migration_boundary_never_grants_new_followup(chat_db, details):
    native = await scope(chat_db)
    async with chat_db.factory() as db, db.begin():
        marker = await db.get(MigrationState, MIGRATION_KEY)
        marker.details_json = details
    async with chat_db.factory() as db:
        with pytest.raises(RuntimeError, match="boundary is invalid"):
            await ensure_scope_policy(db, native, "alpha", now=NOW)
        assert await load_scope_policy(db, native.id) is None


@pytest.mark.asyncio
async def test_explicitly_fixing_inherited_role_changes_epoch_only_once(chat_db):
    native = await scope(chat_db)
    async with chat_db.factory() as db, db.begin():
        await db.delete(await db.get(ScopePersonaSelection, native.id))
        policy = await ensure_scope_policy(db, native, "alpha", now=NOW)
    claim = await begin_exchange(policy, "alice", 10, session_factory=chat_db.factory)
    await settle_exchange(claim, status="completed", confirmed=1, attempts=1, session_factory=chat_db.factory)
    fixed = await update_scope_policy(native.id, expected_revision=policy.revision, participation="followup",
        persona_key="alpha", explicit_persona=True, now=NOW, session_factory=chat_db.factory)
    assert fixed.revision == policy.revision + 1
    assert (await row(chat_db, native.id)).status == "closed"
    async with chat_db.factory() as db:
        assert (await db.get(ScopePersonaSelection, native.id)).persona_key == "alpha"
    again = await update_scope_policy(native.id, expected_revision=fixed.revision, participation="followup",
        persona_key="alpha", explicit_persona=True, now=NOW + timedelta(hours=1), session_factory=chat_db.factory)
    assert again.revision == fixed.revision


@pytest.mark.asyncio
async def test_scope_channel_binding_accepts_only_matching_native_type(chat_db):
    native = await scope(chat_db)
    async with chat_db.factory() as db:
        assert await db.get(ScopeChannelKind, native.id) is None
    with pytest.raises(ScopePolicyConflict):
        await bind_scope_channel(native, Channel("different", ChannelType.DIRECT), session_factory=chat_db.factory)
    for _ in range(2):
        await bind_scope_channel(native, Channel(native.channel_id, ChannelType.TEXT), session_factory=chat_db.factory)
    with pytest.raises(ScopePolicyConflict):
        await bind_scope_channel(native, Channel(native.channel_id, ChannelType.DIRECT), session_factory=chat_db.factory)
    async with chat_db.factory() as db:
        assert (await db.get(ScopeChannelKind, native.id)).kind == "text"
