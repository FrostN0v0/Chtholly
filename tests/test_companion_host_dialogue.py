"""Committed native host openings are finite, receipt-fenced and never human listeners."""

from __future__ import annotations

import json
from datetime import timedelta

import pytest
from satori import ChannelType
from companion_helpers import (
    NOW,
    MODEL,
    Clock,
    scope,
    config,
    response,
    tool_call,
    native_rows,
    native_tools,
    enable_member,
    install_provider,
)

from utils.companion_core import ContactProposal, ReflectionProposal
from plugins.llm_chat.models import AgentTurn, AgentEvent, Conversation, UserRelation, RelationshipEvidence
from plugins.llm_chat.companion import store, host_dialogue
from plugins.llm_chat.generation import generate_chat_response
from utils.companion_core.dialogue import DialogueDecision
from plugins.llm_chat.tools.send_msg import SendMsgToolContext, register_send_msg
from plugins.llm_chat.companion.types import CompanionConflict
from plugins.llm_chat.tools._delivery import send_with_delivery
from plugins.llm_chat.companion.models import ContactReview, CompanionMember, CompanionContact
from plugins.llm_chat.companion.context import companion_limits
from plugins.llm_chat.tools.finish_turn import register_finish_turn
from plugins.llm_chat.companion.claim_store import claim_contact
from plugins.llm_chat.companion.scope_kinds import bind_scope_channel
from plugins.llm_chat.companion.opportunities import build_opportunity, validate_opportunity
from plugins.llm_chat.participant_exchange_models import ParticipantExchange
from plugins.llm_chat.memory.models import MemoryEvidence
from plugins.llm_chat.companion.dialogue_manager import DialogueBatch

pytest_plugins = ["companion_helpers"]


async def make_batch(native_scope, native_session, *, trigger="opportunity", opportunity=None):
    policy = await store.get_scope_policy(native_scope.id)
    callbacks = []

    async def pull(_limit):
        return ()

    async def valid():
        current = await store.get_scope_policy(native_scope.id)
        return (
            current.proactive_contact
            and current.revision == policy.revision
            and current.context_revision == policy.context_revision
            and current.persona_key == policy.persona_key
        )

    return DialogueBatch(
        native_scope, policy, (), opportunity, trigger, native_session, None, pull, valid, callbacks.append
    ), callbacks


async def committed_opportunity(native_scope, proposal, *, at=NOW):
    claim = await store.claim_review(native_scope.id, "alpha", now=at)
    assert claim is not None
    committed = await store.finish_review(
        claim, ReflectionProposal(contact=proposal), now=at, next_review_at=at + timedelta(hours=1)
    )
    assert committed is not None
    assert committed.review_ref != claim.lease_token
    return build_opportunity(committed, proposal)


async def no_mentions(_session, _reference):
    raise AssertionError("Plain host opening must not resolve an invented participant")


@pytest.mark.asyncio
async def test_native_channel_opportunity_persists_output_without_member_listener(
    companion_db,
    native_transport,
    monkeypatch,
):
    native_scope = await scope(companion_db)
    member = await enable_member(companion_db, native_scope)
    inbound = native_transport.session()
    await bind_scope_channel(native_scope, inbound.channel)
    proposal = ContactProposal(
        target="channel",
        key="group-palette",
        purpose="share",
        topic="An imagined indigo palette",
        reason="A concrete group conversation topic",
    )
    opportunity = await committed_opportunity(native_scope, proposal)
    batch, _ = await make_batch(native_scope, inbound, trigger="opportunity", opportunity=opportunity)
    payloads = install_provider(
        monkeypatch,
        [
            response(
                calls=[
                    tool_call(
                        "send_msg",
                        {"segments": [{"type": "text", "text": "I imagined a tiny indigo moon."}]},
                        "host-send",
                    ),
                ]
            ),
            response(calls=[tool_call("finish_turn", {"outcome": "delivered", "continuation": "listen"}, "host-finish")]),
        ],
    )
    monkeypatch.setattr(host_dialogue, "get_model_config", lambda *_args, **_kwargs: MODEL)

    async def native_runner(session, ctx, prepared, **kwargs):
        await generate_chat_response(
            prepared.chat_messages,
            system=prepared.system,
            model=kwargs["model_name"],
            channel_id=session.channel.id,
            ctx=ctx,
            web_limits=prepared.web_limits,
            delivery_state=prepared.delivery_state,
            image_inputs=prepared.image_inputs,
            media_intent=prepared.media_intent,
            tool_trace=prepared.lifecycle.tool_trace,
            agent_events=prepared.agent_events,
            agent_access=prepared.agent_access,
            resolution=prepared.resolution,
        )
        assert prepared.resolution.outcome == "delivered"
        assert prepared.scope_policy == batch.policy
        await prepared.lifecycle.persist_delivered_text()
        return "completed"

    async with native_tools() as dispatcher:
        register_send_msg(dispatcher, SendMsgToolContext(no_mentions))
        register_finish_turn(dispatcher)
        outcome = await host_dialogue.run_host_dialogue(
            config(), batch, tool_schemas=(), clock=Clock(), runner=native_runner
        )
    assert outcome.status == "completed"
    assert outcome.confirmed_deliveries == 1
    assert outcome.decision == DialogueDecision("end")
    assert len(payloads) == 2
    assert len(native_transport.network.wire) == 1
    attempts = await native_rows(companion_db, CompanionContact)
    assert len(attempts) == 1
    assert attempts[0].member_ref == attempts[0].user_id == attempts[0].platform_user_id == ""
    assert attempts[0].status == "delivered"
    review = (await native_rows(companion_db, ContactReview))[0]
    assert attempts[0].origin_review_token == review.committed_ref
    assert attempts[0].policy_revision == batch.policy.revision
    assert json.loads(attempts[0].confirmed_receipts_json) == ["native-receipt-1"]
    turns = [turn for turn in await native_rows(companion_db, AgentTurn) if turn.trigger_kind == "autonomous"]
    assert len(turns) == 1
    assert turns[0].user_id == ""
    assert turns[0].trigger_message_id == ""
    events = [event for event in await native_rows(companion_db, AgentEvent) if event.turn_id == turns[0].id]
    assert not any(event.event_type == "user_input" for event in events)
    assert any(event.event_type == "companion_trigger" for event in events)
    assert [row.content for row in await native_rows(companion_db, Conversation) if row.role == "assistant"] == [
        "I imagined a tiny indigo moon."
    ]
    assert {row.user_id for row in await native_rows(companion_db, CompanionMember)} == {member.user_id}
    assert all(row.user_id for row in await native_rows(companion_db, UserRelation))
    assert await native_rows(companion_db, RelationshipEvidence) == []
    assert await native_rows(companion_db, ParticipantExchange) == []
    assert await native_rows(companion_db, MemoryEvidence) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("daily_cap", [0, 1])
async def test_silent_committed_opportunity_is_not_replayed_or_fabricated_as_human(
    companion_db, native_transport, monkeypatch, daily_cap
):
    native_scope = await scope(companion_db)
    await enable_member(companion_db, native_scope)
    inbound = native_transport.session()
    await bind_scope_channel(native_scope, inbound.channel)
    opportunity = await committed_opportunity(
        native_scope,
        ContactProposal(target="channel", key="quiet-topic", purpose="share", topic="Shared color palette", reason="A topic"),
    )
    monkeypatch.setattr(host_dialogue, "get_model_config", lambda *_args, **_kwargs: MODEL)
    seen = []

    async def silent(session, _ctx, prepared, **_kwargs):
        seen.append(prepared)
        assert session.event.message is None
        assert session.user.id == native_transport.account.self_id
        assert prepared.agent_access.user_id == prepared.agent_access.raw_user_text == ""
        assert not prepared.agent_access.is_operator
        assert prepared.scope_policy.proactive_contact
        return "silent"

    settings = config(proactive_contact={'daily_limit': daily_cap})
    first, _ = await make_batch(native_scope, inbound, opportunity=opportunity)
    outcome = await host_dialogue.run_host_dialogue(settings, first, tool_schemas=(), clock=Clock(), runner=silent)
    assert outcome.status == "completed"
    assert outcome.decision == DialogueDecision("end")
    second, _ = await make_batch(native_scope, inbound, opportunity=opportunity)
    blocked = await host_dialogue.run_host_dialogue(settings, second, tool_schemas=(), clock=Clock(), runner=silent)
    assert blocked.decision.action == "end"
    assert len(seen) == daily_cap
    assert native_transport.network.wire == []
    attempts = await native_rows(companion_db, CompanionContact)
    assert len(attempts) == daily_cap
    if attempts:
        review = (await native_rows(companion_db, ContactReview))[0]
        assert attempts[0].origin_review_token == review.committed_ref
        assert attempts[0].status == "silent"
    assert await native_rows(companion_db, RelationshipEvidence) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("quiet", [False, True])
async def test_private_committed_opportunity_targets_known_peer_and_obeys_quiet_hours(
    companion_db, native_transport, monkeypatch, quiet
):
    native_scope = await scope(companion_db, channel="private:alice")
    peer = await enable_member(companion_db, native_scope)
    inbound = native_transport.session(channel=native_scope.channel_id, channel_type=ChannelType.DIRECT)
    await bind_scope_channel(native_scope, inbound.channel)
    at = NOW.replace(hour=16) if quiet else NOW
    opportunity = await committed_opportunity(
        native_scope,
        ContactProposal(member_ref=peer.member_ref, key="peer-topic", purpose="share", topic="A shared song", reason="A topic"),
        at=at,
    )
    monkeypatch.setattr(host_dialogue, "get_model_config", lambda *_args, **_kwargs: MODEL)
    seen = []

    async def silent(_session, _ctx, prepared, **_kwargs):
        seen.append(prepared.agent_access.user_id)
        return "silent"

    batch, _ = await make_batch(native_scope, inbound, opportunity=opportunity)
    outcome = await host_dialogue.run_host_dialogue(
        config(), batch, tool_schemas=(), clock=Clock(at), runner=silent
    )
    assert outcome.status == "completed"
    assert seen == ([] if quiet else [peer.user_id])
    if quiet:
        assert outcome.decision.action == "end"
        assert await native_rows(companion_db, CompanionContact) == []
    proposal = ContactProposal(
        target="channel", key="not-a-private-target", purpose="free_chat", topic="A thought", reason="A topic"
    )
    later = at + timedelta(hours=1)
    review = await store.claim_review(native_scope.id, "alpha", now=later)
    assert review is not None
    with pytest.raises(CompanionConflict, match="native text channel"):
        await store.finish_review(
            review, ReflectionProposal(contact=proposal), now=later, next_review_at=later + timedelta(hours=1)
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("trigger", ["input", "opportunity"])
async def test_unreviewed_host_wake_has_no_claim_or_native_transport(companion_db, native_transport, trigger):
    native_scope = await scope(companion_db)
    await enable_member(companion_db, native_scope)
    batch, _ = await make_batch(native_scope, native_transport.session(), trigger=trigger)
    with pytest.raises(ValueError):
        await host_dialogue.run_host_dialogue(config(), batch, tool_schemas=(), clock=Clock())
    assert await native_rows(companion_db, CompanionContact) == []
    assert await native_rows(companion_db, ContactReview) == []
    assert native_transport.network.wire == []


@pytest.mark.asyncio
@pytest.mark.parametrize("transport_outcome", ["unknown", "empty"])
async def test_unknown_host_send_is_never_rescheduled_or_replayed(
    companion_db,
    native_transport,
    monkeypatch,
    transport_outcome,
):
    native_scope = await scope(companion_db)
    await enable_member(companion_db, native_scope)
    inbound = native_transport.session()
    await bind_scope_channel(native_scope, inbound.channel)
    opportunity = await committed_opportunity(
        native_scope,
        ContactProposal(target="channel", key="unknown-topic", purpose="share", topic="One shared topic", reason="A topic"),
    )
    monkeypatch.setattr(host_dialogue, "get_model_config", lambda *_args, **_kwargs: MODEL)
    native_transport.network.outcome = transport_outcome
    invocations = []

    async def send(session, _ctx, prepared, **_kwargs):
        invocations.append(prepared.agent_access.turn_id)
        await send_with_delivery(
            session, "One irreversible host send", prepared.delivery_state, texts=["One irreversible host send"]
        )
        return "completed"

    batch, _ = await make_batch(native_scope, inbound, opportunity=opportunity)
    outcome = await host_dialogue.run_host_dialogue(config(), batch, tool_schemas=(), clock=Clock(), runner=send)
    assert outcome.status == "unknown"
    assert outcome.decision.action == "end"
    assert outcome.confirmed_deliveries == 0
    again, _ = await make_batch(native_scope, inbound, opportunity=opportunity)
    blocked = await host_dialogue.run_host_dialogue(config(), again, tool_schemas=(), clock=Clock(), runner=send)
    assert blocked.decision.action == "end"
    assert len(invocations) == len(native_transport.network.wire) == 1
    row = (await native_rows(companion_db, CompanionContact))[0]
    assert row.status == "unknown"
    assert row.transport_inflight


@pytest.mark.asyncio
async def test_opportunity_handoff_revalidates_the_committed_motive_and_scope(companion_db, native_transport):
    native_scope = await scope(companion_db)
    peer = await enable_member(companion_db, native_scope)
    await bind_scope_channel(native_scope, native_transport.session().channel)
    proposal = ContactProposal(
        member_ref=peer.member_ref,
        key="honest-motive",
        purpose="share",
        topic="An imagined color",
        reason="A shared topic",
    )
    payload = await committed_opportunity(native_scope, proposal)
    review, restored = validate_opportunity(payload, scope_id=native_scope.id)
    assert restored == proposal
    with pytest.raises(ValueError):
        validate_opportunity(payload, scope_id=native_scope.id + 1)
    forged = proposal.model_copy(update={"topic": "A different uncommitted motive"})
    with pytest.raises(CompanionConflict, match="committed originating review"):
        await claim_contact(
            native_scope.id, "alpha", peer.member_ref, forged, now=NOW, origin=review, limits=companion_limits(config())
        )
