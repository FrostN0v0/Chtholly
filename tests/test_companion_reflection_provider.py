"""Synthetic native reflection deadlines settle without delivery or state loss."""

from __future__ import annotations

import json
import asyncio
from datetime import timedelta

import pytest
from companion_helpers import (
    NOW,
    Clock,
    scope,
    config,
    settled,
    native_rows,
    enable_member,
    install_provider,
)

from utils.companion_core import AttentionUpdate, ReflectionProposal
from plugins.llm_chat.models import AgentTurn, AgentEvent
from plugins.llm_chat.companion import store
from plugins.llm_chat.companion.models import ContactReview
from plugins.llm_chat.scope_policy_models import ScopePolicy
from plugins.llm_chat.companion.service import CompanionService

pytest_plugins = ["companion_helpers"]


@pytest.mark.asyncio
async def test_reflection_deadline_fails_owned_review_without_replay_or_state_loss(
    companion_db, native_transport, monkeypatch
):
    native_scope = await scope(companion_db)
    member = await enable_member(companion_db, native_scope, at=NOW - timedelta(minutes=15))
    attention = AttentionUpdate(
        member_ref=member.member_ref,
        key="exam-concern",
        kind="concern",
        summary="The synthetic member is awaiting an exam result.",
        status="open",
        evidence_turn_ids=[member.last_turn_id],
    )
    seed_at = NOW - timedelta(minutes=10)
    seed = await store.claim_review(native_scope.id, "alpha", now=seed_at)
    committed = await store.finish_review(
        seed,
        ReflectionProposal(attention=[attention]),
        now=seed_at,
        next_review_at=NOW,
    )
    assert committed is not None
    entered, cancelled = asyncio.Event(), asyncio.Event()

    async def ignores_sdk_timeout(payload):
        assert "timeout" not in payload, "SDK timeout is client configuration, not a provider body field"
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    calls = install_provider(monkeypatch, [ignores_sdk_timeout])
    worker = CompanionService(
        config(proactive_contact={'review': {'request_timeout': 5}}), accounts=lambda: [native_transport.account], clock=Clock()
    )
    try:
        await worker.start()
        await asyncio.wait_for(entered.wait(), 5)
        # The host deadline, not an SDK timeout or the service's extra 30 seconds,
        # must end this request and settle the finite private audit.
        await asyncio.wait_for(cancelled.wait(), 8)
        await settled(worker)
        assert len(calls) == 1
        reviews = await native_rows(companion_db, ContactReview)
        failed = [review for review in reviews if review.status == "failed"]
        assert len(failed) == 1
        assert failed[0].reason == "TimeoutError"
        assert failed[0].committed_ref is None
        assert failed[0].proposal_json is None
        assert failed[0].proposal_digest is None
        policy = await store.get_scope_policy(native_scope.id)
        policies = await native_rows(companion_db, ScopePolicy)
        stored_policy = next(row for row in policies if row.scope_id == native_scope.id)
        assert stored_policy.review_token is None
        assert stored_policy.review_deadline is None
        assert policy.next_review_at > NOW
        context = await store.read_companion_context(native_scope.id, "alpha", member.user_id)
        seed_review = next(review for review in reviews if review.committed_ref == committed.review_ref)
        assert seed_review.proposal_digest == committed.proposal_digest
        assert ReflectionProposal.model_validate_json(seed_review.proposal_json).attention == [attention]
        assert "life" not in context
        assert context["attention"] == [attention.model_dump(mode="json")]
        turns = [turn for turn in await native_rows(companion_db, AgentTurn) if turn.trigger_kind == "reflection"]
        assert len(turns) == 1
        assert turns[0].status == "failed"
        assert turns[0].finished_at is not None
        events = [event for event in await native_rows(companion_db, AgentEvent) if event.turn_id == turns[0].id]
        assert sum(event.event_type == "model_request" for event in events) == 1
        assert sum(event.event_type == "model_response" for event in events) == 1
        terminal = next(
            event for event in events if event.event_type == "companion_reflection" and event.status == "failed"
        )
        assert json.loads(terminal.payload_json)["error"] == "TimeoutError"
        await settled(worker)
        assert len(calls) == 1
        assert native_transport.network.wire == []
    finally:
        await worker.aclose()
