"""Host contact decisions stay distinct from proposals and external outcomes."""

from __future__ import annotations

import json
from datetime import timedelta

import pytest
from companion_helpers import (
    NOW,
    Clock,
    scope,
    config,
    settled,
    response,
    set_policy,
    native_rows,
    enable_member,
    install_provider,
)

from utils.companion_core import ContactProposal, ReflectionProposal
from plugins.llm_chat.models import AgentEvent
from plugins.llm_chat.tools._delivery import send_with_delivery
from plugins.llm_chat.companion.models import ContactReview, CompanionContact
from plugins.llm_chat.companion.service import CompanionService

pytest_plugins = ["companion_helpers"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("propose", "outcome", "cap", "status", "reason"),
    [
        (False, "success", 24, "not_proposed", "no_contact_proposed"),
        (True, "success", 0, "queued", "dialogue_opportunity_queued"),
        (True, "success", 24, "queued", "dialogue_opportunity_queued"),
        (True, "unknown", 24, "queued", "dialogue_opportunity_queued"),
        (True, "provider_error", 24, "failed", None),
    ],
)
async def test_native_reflection_records_actual_gate_without_replaying(
    companion_db, native_transport, monkeypatch, propose, outcome, cap, status, reason
):
    native_scope = await scope(companion_db)
    member = await enable_member(companion_db, native_scope)
    clock = Clock()
    proposal = ReflectionProposal(
        contact=ContactProposal(
            member_ref=member.member_ref,
            key="colors",
            purpose="free_chat",
            topic="Talk about colors",
            reason="A shared interest in painting",
        )
        if propose
        else None,
    )
    scripted = (
        [TimeoutError("External provider timed out")]
        if outcome == "provider_error"
        else [response(proposal.model_dump_json())]
    )
    payloads = install_provider(monkeypatch, scripted)
    native_transport.network.outcome = "unknown" if outcome == "unknown" else "success"

    async def runner(session, _ctx, prepared, **_kwargs):
        await send_with_delivery(
            session, "The colors are ready.", prepared.delivery_state, texts=["The colors are ready."]
        )
        await prepared.lifecycle.persist_delivered_text()
        return "completed"

    worker = CompanionService(
        config(proactive_contact={'daily_limit': cap}),
        accounts=lambda: [native_transport.account],
        clock=clock,
        runner=runner,
    )
    try:
        await worker.start()
        await settled(worker)
        events = await native_rows(companion_db, AgentEvent)
        audit = [event for event in events if event.event_type == "companion_contact_decision"]
        assert len(audit) == 1
        decision = json.loads(audit[0].payload_json)
        assert decision["status"] == status
        if reason is not None:
            assert decision["reason"] == reason
        assert not audit[0].model_visible
        review = (await native_rows(companion_db, ContactReview))[0]
        if outcome == "provider_error":
            assert decision["review_ref"] == review.lease_token
            assert review.status == "failed"
            assert review.committed_ref is review.proposal_json is review.proposal_digest is None
        else:
            assert review.status == "completed"
            assert review.committed_ref is not None
            assert decision["review_ref"] == review.committed_ref
            assert decision["review_ref"] != review.lease_token
            assert ReflectionProposal.model_validate_json(review.proposal_json) == proposal
        contacts = await native_rows(companion_db, CompanionContact)
        should_attempt = propose and cap > 0 and outcome != "provider_error"
        assert "attempt_ref" not in decision
        if should_attempt:
            assert len(contacts) == 1
            assert len(native_transport.network.wire) == 1
            assert contacts[0].origin_review_token == review.committed_ref
            assert contacts[0].policy_revision == review.policy_revision
            assert contacts[0].status == ("unknown" if outcome == "unknown" else "delivered")
        else:
            assert contacts == []
            assert native_transport.network.wire == []
        requests = len(payloads)
        await settled(worker)
        assert len(payloads) == requests
        assert len(native_transport.network.wire) == (1 if should_attempt else 0)
    finally:
        await worker.aclose()


@pytest.mark.asyncio
async def test_policy_revocation_after_generated_proposal_does_not_report_committed_or_sent(
    companion_db, native_transport, monkeypatch
):
    native_scope = await scope(companion_db)
    member = await enable_member(companion_db, native_scope)

    async def provider(_payload):
        await set_policy(native_scope.id, proactive_contact=False, persona_key="alpha", now=NOW + timedelta(seconds=1))
        return response(
            ReflectionProposal(
                contact=ContactProposal(
                    member_ref=member.member_ref,
                    key="colors",
                    purpose="free_chat",
                    topic="Colors",
                    reason="Shared interest",
                ),
            ).model_dump_json()
        )

    install_provider(monkeypatch, [provider])
    worker = CompanionService(config(), accounts=lambda: [native_transport.account], clock=Clock())
    try:
        await worker.start()
        await settled(worker)
        events = await native_rows(companion_db, AgentEvent)
        decisions = [
            json.loads(event.payload_json) for event in events if event.event_type == "companion_contact_decision"
        ]
        assert [(item["status"], item["reason"]) for item in decisions] == [("blocked", "policy_changed")]
        review = (await native_rows(companion_db, ContactReview))[0]
        assert review.status == "cancelled"
        assert review.committed_ref is review.proposal_json is review.proposal_digest is None
        assert await native_rows(companion_db, CompanionContact) == []
        assert native_transport.network.wire == []
    finally:
        await worker.aclose()
