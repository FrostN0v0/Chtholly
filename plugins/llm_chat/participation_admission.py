"""Classify real input once; continuation never grants another member's authority."""
from __future__ import annotations
from dataclasses import dataclass
from satori import ChannelType
from sqlalchemy import select
from entari_plugin_database import get_session
from .models import ChatScope, ScopePersonaSelection
from .scope_policy_store import ScopePolicySnapshot, bind_scope_channel, ensure_scope_policy, load_scope_policy
from .participant_exchanges import can_follow


@dataclass(frozen=True, slots=True)
class MemberAdmission:
    policy: ScopePolicySnapshot
    directed: bool


async def resolve_member_admission(session, *, directed: bool, config) -> MemberAdmission | None:
    from .agent_runtime import initialize_agent_store

    # A service's blocking stage starts before its initialization body finishes.
    # Join the same cutover lock as Ready before even creating a ChatScope, so
    # new input cannot enter the legacy-scope migration high-water boundary.
    await initialize_agent_store()
    from .session_manager import scope_identity, resolve_scope_identity, get_or_create_scope
    from .personality import persona_scope_lock, resolve_scope_persona
    private = session.channel.type == ChannelType.DIRECT
    identity = scope_identity(session)
    async with get_session() as db:
        scope = await db.scalar(select(ChatScope).where(ChatScope.platform == identity.platform,
            ChatScope.account_id == identity.account_id, ChatScope.channel_id == identity.channel_id))
    if scope is None:
        if not (directed or private):
            return None
        scope = await get_or_create_scope(await resolve_scope_identity(session))
    await bind_scope_channel(scope, session.channel, session_factory=get_session)
    async with persona_scope_lock(scope.id):
        persona = await resolve_scope_persona(config, scope.id)
        async with get_session() as db:
            policy = await ensure_scope_policy(db, scope, persona.key, default_mode=config.participation.default_mode)
            await db.commit()
        if policy.persona_key != persona.key:
            from .scope_policy_store import rebind_scope_persona
            policy = await rebind_scope_persona(scope.id, persona.key)
    if directed or private:
        return MemberAdmission(policy, True)
    async with get_session() as db:
        eligible = await can_follow(db, scope.id, str(session.user.id), policy)
    from .channel_turns import participant_owner_accepts
    if eligible or participant_owner_accepts(session, policy):
        return MemberAdmission(policy, False)
    return None


async def admission_current(session, admission: MemberAdmission) -> bool:
    async with get_session() as db:
        policy = await load_scope_policy(db, admission.policy.scope_id)
        selection = await db.get(ScopePersonaSelection, admission.policy.scope_id)
        if policy is None or (selection is not None and selection.persona_key != policy.persona_key):
            return False
        if (policy.revision, policy.persona_key) != (admission.policy.revision, admission.policy.persona_key):
            return False
        if admission.directed:
            return True
        from .channel_turns import participant_owner_accepts
        return participant_owner_accepts(session, policy) or await can_follow(
            db, policy.scope_id, str(session.user.id), policy)


async def revoke_member_exchange(session):
    """A source edit/deletion cannot leave that member's old exchange authorized."""
    from .session_manager import scope_identity
    from .channel_turns import fence_participant_scope
    from .participant_exchanges import close_scope_exchanges
    identity = scope_identity(session)
    async with get_session() as db:
        scope_id = await db.scalar(select(ChatScope.id).where(ChatScope.platform == identity.platform,
            ChatScope.account_id == identity.account_id, ChatScope.channel_id == identity.channel_id))
    if scope_id is not None:
        fence_participant_scope(scope_id, platform_user_id=str(session.user.id))
        await close_scope_exchanges(scope_id, platform_user_id=str(session.user.id))
