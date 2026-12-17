"""Classify real input once; continuation never grants another member's authority."""
from __future__ import annotations

from dataclasses import dataclass

from satori import ChannelType
from sqlalchemy import select
from entari_plugin_database import get_session

from .models import ChatScope, ScopePersonaSelection
from .steering import Continuation
from .triggering import match_additional_trigger
from .scope_policy_store import ScopePolicySnapshot, load_scope_policy, bind_scope_channel, ensure_scope_policy
from .participant_exchanges import can_follow


@dataclass(frozen=True, slots=True)
class MemberAdmission:
    policy: ScopePolicySnapshot
    directed: bool
    quoted_message_id: str = ""
    trigger_rule: str | None = None
    idle_minutes: int = 0
    pending: Continuation | None = None
    ambient: bool = False
    bot_rule: bool = False
    contribution_to: str = ""


async def resolve_member_admission(session, *, directed: bool, config, extra_only: bool = False) -> MemberAdmission | None:
    from .agent_runtime import initialize_agent_store
    from .channel_turns import contribution_owner, inflight_continuation

    # Capture the live owner before any database wait. A late supplement can
    # wait for its exact settlement, not implicitly reopen a closed exchange.
    pending = None if directed or extra_only else inflight_continuation(session)
    # A service's blocking stage starts before its initialization body finishes.
    # Join the same cutover lock as Ready before even creating a ChatScope, so
    # new input cannot enter the legacy-scope migration high-water boundary.
    await initialize_agent_store()
    from .personality import persona_scope_lock, resolve_scope_persona
    from .session_manager import (
        scope_identity,
        known_bot_reply,
        get_or_create_scope,
        native_input_current,
        resolve_scope_identity,
    )
    private = session.channel.type == ChannelType.DIRECT
    identity = scope_identity(session)
    event = session.event
    native_id = str(getattr(getattr(event, "message", None), "id", "") or "")
    reply = getattr(session, "reply", None)
    quote = getattr(reply, "quote", None) or getattr(session, "quote", None)
    quote_id = "" if private or extra_only else str(getattr(quote, "id", "") or "")
    decision = await match_additional_trigger(session, config.participation.triggers) if extra_only else None
    if decision is not None and decision.status != "matched":
        return None
    async with get_session() as db:
        scope = await db.scalar(select(ChatScope).where(ChatScope.platform == identity.platform,
            ChatScope.account_id == identity.account_id, ChatScope.channel_id == identity.channel_id))
        if scope is not None and not await native_input_current(db, scope.id, native_id):
            return None
        known_reply = bool(quote_id and scope is not None and await known_bot_reply(db, scope, quote_id))
    if known_reply:
        directed = True
    native_reply = quote_id
    if not known_reply:
        quote_id = ""
    if scope is None:
        if not directed and not private and decision is None and config.participation.default_mode != "ambient":
            decision = await match_additional_trigger(session, config.participation.triggers)
            if decision.status != "matched":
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
    if decision is not None:
        return MemberAdmission(policy, True, quote_id, decision.rule, bot_rule=extra_only)
    if native_reply and not known_reply and (directed or policy.allows_followup):
        from .questions.runtime import own_input

        if own_input(session)[0] and contribution_owner(session, policy, native_reply):
            return MemberAdmission(policy, directed, contribution_to=native_reply)
    if directed or private:
        return MemberAdmission(policy, True, quote_id)
    idle = config.context.idle_minutes
    if not native_reply and pending is not None:
        return MemberAdmission(policy, False, idle_minutes=idle, pending=pending)
    if policy.allows_followup and not native_reply:
        async with get_session() as db:
            if await can_follow(db, scope.id, str(session.user.id), policy, idle_minutes=idle):
                return MemberAdmission(policy, False, idle_minutes=idle)
    decision = await match_additional_trigger(session, config.participation.triggers)
    if decision.status == "matched":
        return MemberAdmission(policy, True, trigger_rule=decision.rule)
    if decision.status == "unmatched" and policy.participation == "ambient":
        from .ambient import should_join

        if await should_join(session, config, policy):
            return MemberAdmission(policy, False, ambient=True)
    return None


async def admission_current(session, admission: MemberAdmission) -> bool:
    from .session_manager import native_input_current

    native_id = str(getattr(getattr(session.event, "message", None), "id", "") or "")
    async with get_session() as db:
        policy = await load_scope_policy(db, admission.policy.scope_id)
        selection = await db.get(ScopePersonaSelection, admission.policy.scope_id)
        if policy is None or (selection is not None and selection.persona_key != policy.persona_key):
            return False
        if (policy.revision, policy.persona_key) != (admission.policy.revision, admission.policy.persona_key):
            return False
        if not await native_input_current(db, policy.scope_id, native_id):
            return False
        if admission.directed or admission.ambient or admission.contribution_to:
            return True
        from .channel_turns import inflight_continuation, participant_owner_accepts

        if admission.pending is not None:
            return inflight_continuation(session) is admission.pending or admission.pending.confirmed
        return participant_owner_accepts(session, policy) or await can_follow(
            db, policy.scope_id, str(session.user.id), policy, idle_minutes=admission.idle_minutes,
        )
