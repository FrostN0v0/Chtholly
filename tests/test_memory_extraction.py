"""Fact-memory transactions, real strict transport, migration and crash recovery."""

from __future__ import annotations

import asyncio
import json
import sqlite3
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest
from arclet.entari.config import EntariConfig
from sqlalchemy import func, select, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

if not hasattr(EntariConfig, "instance"):
    EntariConfig.instance = EntariConfig.load(Path(__file__).resolve().parents[1] / "entari.full.example.yml")
from entari_plugin_database import Base
from entari_plugin_llm.config import ScopedModel

from plugins.llm_chat import identity
from plugins.llm_chat.canonical_identity import resolve_canonical_owner
from plugins.llm_chat.config import LLMChatConfig
from plugins.llm_chat.core.profile import ProfilePatch, MemoryItem
from plugins.llm_chat.memory import audit, evidence, extraction, migration, recovery, store, worker
from plugins.llm_chat.memory.models import MemoryEvidence, MemoryOwner, MemoryProvenance
from plugins.llm_chat.memory.types import MemoryClaimDeferred, MemoryConflict
from plugins.llm_chat.models import (
    AgentEvent, AgentTurn, ChatScope, ContextSession, MigrationState,
    RelationshipEvidence, UserAffect, UserMemory, UserProfileFact, UserRelation,
)
from plugins.llm_chat.persona import memory_context, memory_update
from scripts.native_probe_transport import openai_wire_transport
from plugins.llm_chat.temporal import clock_context, turn_time_evidence
from plugins.llm_chat.conversation_journal.models import JournalMessage, JournalMessageVersion, JournalTurnSource


@pytest.fixture
async def memory_store(tmp_path, monkeypatch, request):
    # Contention tests use timeout=0 to exercise our retry rather than SQLite's busy handler.
    timeout = getattr(request, "param", 15)
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'memory.db'}", connect_args={"timeout": timeout})
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    for module in (evidence, recovery, store, worker, memory_context, memory_update, identity):
        monkeypatch.setattr(module, "get_session", factory)
    monkeypatch.setattr(worker, "_STOPPING", False)

    async def no_embedding(*_args):
        return None

    monkeypatch.setattr(memory_update, "embed_text", no_embedding)
    try:
        yield SimpleNamespace(factory=factory, engine=engine)
    finally:
        await worker.cancel_pending_extractions()
        await engine.dispose()


async def _turn(factory, user="alice", content="I prefer tea.", *, host_inputs=None):
    async with factory() as db:
        scope = await db.scalar(select(ChatScope).where(ChatScope.channel_id == "channel"))
        if scope is None:
            scope = ChatScope(platform="test", account_id="bot", channel_id="channel")
            db.add(scope)
            await db.flush()
            session = ContextSession(scope_id=scope.id, sequence=1)
            db.add(session)
            await db.flush()
        else:
            session = await db.scalar(select(ContextSession).where(ContextSession.scope_id == scope.id))
        sequence = (await db.scalar(select(func.max(AgentTurn.sequence)).where(AgentTurn.session_id == session.id)) or 0) + 1
        turn = AgentTurn(
            session_id=session.id, sequence=sequence, user_id=user, user_name=user,
            status="completed", final_text="I will remember that.", finished_at=datetime.utcnow(),
        )
        db.add(turn)
        await db.flush()
        inputs = host_inputs if host_inputs is not None else [{"content": json.dumps({"speaker": user, "content": content})}]
        payloads = [("context_snapshot", {"persona": {"prompt": "A thoughtful conversational character."}}, False)]
        payloads += [("user_input", item, True) for item in inputs]
        payloads.append(("response_decision", {
            "outcome": "automatic", "actual_delivery": {"confirmed_deliveries": 1, "media_messages": 0},
        }, False))
        for index, (kind, payload, visible) in enumerate(payloads, 1):
            db.add(AgentEvent(
                turn_id=turn.id, sequence=index, event_type=kind,
                role="user" if kind == "user_input" else "assistant",
                payload_json=json.dumps(payload), model_visible=visible,
            ))
        await db.commit()
        return turn


async def _enqueue(turn):
    return await evidence.enqueue_memory_evidence(
        turn_id=turn.id, user_id=turn.user_id, channel_id="channel",
        persona_prompt="A thoughtful conversational character.", model="synthetic",
    )


def _result(batch, *, facts=True, memories=True):
    return extraction.MemoryExtractionResult(
        batch.turn_ids,
        [ProfilePatch("preference", "drink", "tea", 0.9, "The member explicitly prefers tea.")] if facts else [],
        [MemoryItem("The member and persona discussed tea.", 0.8)] if memories else [],
    )


async def _initialize(factory, *, legacy_boundary=0):
    async with factory() as db:
        db.add(MigrationState(key="relationship_affect_v1", status="completed", details_json=json.dumps({"cutover_turn_id": legacy_boundary})))
        await db.flush()
        await migration.migrate_memory_evidence(db, datetime.utcnow())
        await db.commit()


def _wire_response(content):
    return {"model": "memory-wire-model", "choices": [{"index": 0, "message": {"role": "assistant", "content": content}, "finish_reason": "stop"}]}


@pytest.mark.parametrize("ids", [[1, 1], [True], [2, 1], [], [1]])
def test_extraction_requires_complete_ordered_unique_host_evidence(ids):
    content = json.dumps({"processed_turn_ids": ids, "profile_patches": [], "memory_items": []})
    assert extraction.parse_extraction_response(content, expected_turn_ids=(1, 2)) is None


def test_extraction_rejects_simulation_fields_but_preserves_real_relationship_facts():
    payload = {
        "processed_turn_ids": [1],
        "profile_patches": [{"category": "relationship", "key": "sister", "value": "The member has a sister.", "confidence": 0.9, "evidence": "The member said so."}],
        "memory_items": [],
    }
    result = extraction.parse_extraction_response(json.dumps(payload), expected_turn_ids=(1,))
    assert result is not None and result.profile_patches[0].category == "relationship"
    payload["emotions"] = []
    assert extraction.parse_extraction_response(json.dumps(payload), expected_turn_ids=(1,)) is None


async def test_complete_batch_writes_memory_and_consumption_exactly_once_without_affect(memory_store):
    first = await _turn(memory_store.factory)
    second = await _turn(memory_store.factory, content="Tea is still my favorite.")
    other = await _turn(memory_store.factory, "bob", "I prefer coffee.")
    for turn in (first, second, other):
        assert await _enqueue(turn)
    assert not await _enqueue(first)
    batch = await store.claim_memory_extraction("alice", "channel", batch_size=8, model="synthetic")
    assert batch.turn_ids == (first.id, second.id)
    assert await store.claim_memory_extraction("alice", "channel", batch_size=8, model="synthetic") is None
    result = _result(batch)
    prepared = await memory_update.prepare_memory_updates(LLMChatConfig(), "alice", "channel", result)
    await store.commit_memory_extraction(batch, result, memory=prepared)
    with pytest.raises(MemoryConflict):
        await store.commit_memory_extraction(batch, result, memory=prepared)
    async with memory_store.factory() as db:
        facts = list((await db.scalars(select(UserProfileFact))).all())
        memories = list((await db.scalars(select(UserMemory))).all())
        rows = list((await db.scalars(select(MemoryEvidence).order_by(MemoryEvidence.turn_id))).all())
        audit = list(
            (await db.scalars(select(AgentEvent).where(AgentEvent.event_type == "memory_extraction"))).all()
        )
        assert await db.scalar(select(func.count()).select_from(UserAffect)) == 0
        assert await db.scalar(select(func.count()).select_from(UserRelation)) == 0
    assert len(facts) == 1 and facts[0].evidence_count == 1
    assert len(memories) == 1
    assert [row.status for row in rows] == ["processed", "processed", "pending"]
    assert sum(event.status == "succeeded" and event.effect == "state_updated" for event in audit) == 2


async def test_memory_write_failure_rolls_back_consumption_owner_and_audit(memory_store, monkeypatch):
    turn = await _turn(memory_store.factory)
    await _enqueue(turn)
    batch = await store.claim_memory_extraction("alice", "channel", batch_size=1, model="synthetic")
    result = _result(batch)
    prepared = await memory_update.prepare_memory_updates(LLMChatConfig(), "alice", "channel", result)
    apply = store.apply_memory_updates

    async def fail_after_writes(db, updates):
        await apply(db, updates)
        await db.flush()
        raise RuntimeError("synthetic write failure")

    monkeypatch.setattr(store, "apply_memory_updates", fail_after_writes)
    with pytest.raises(RuntimeError, match="synthetic write failure"):
        await store.commit_memory_extraction(batch, result, memory=prepared)
    async with memory_store.factory() as db:
        assert await db.scalar(select(func.count()).select_from(UserProfileFact)) == 0
        assert await db.scalar(select(func.count()).select_from(UserMemory)) == 0
        owner = await db.get(MemoryOwner, ("alice", "channel"))
        row = await db.get(MemoryEvidence, (turn.id, "alice"))
        audit = await db.get(AgentEvent, row.event_id)
        assert owner.revision == batch.revision and owner.claim_ref == batch.extraction_ref
        assert row.status == audit.status == "running"
    await store.release_memory_extraction(batch, "write failed")
    retry = await store.claim_memory_extraction("alice", "channel", batch_size=1, model="synthetic")
    assert retry is not None and retry.extraction_ref != batch.extraction_ref


async def test_cancel_release_and_restart_restore_pending_without_accepting_stale_commit(memory_store):
    turn = await _turn(memory_store.factory)
    await _enqueue(turn)
    first = await store.claim_memory_extraction("alice", "channel", batch_size=1, model="synthetic")
    await store.release_memory_extraction(first, "cancelled", cancelled=True)
    second = await store.claim_memory_extraction("alice", "channel", batch_size=1, model="synthetic")
    async with memory_store.factory() as db:
        assert await recovery.recover_interrupted_extractions(db, datetime.utcnow()) == 1
        await db.commit()
    for stale in (first, second):
        with pytest.raises(MemoryConflict):
            await store.commit_memory_extraction(stale, _result(stale, facts=False, memories=False))
    retry = await store.claim_memory_extraction("alice", "channel", batch_size=1, model="synthetic")
    await store.commit_memory_extraction(retry, _result(retry, facts=False, memories=False))
    assert await store.claim_memory_extraction("alice", "channel", batch_size=1, model="synthetic") is None


async def test_legacy_transfer_is_transactional_idempotent_and_never_reinforces_processed(memory_store):
    turns = [await _turn(memory_store.factory, content=status) for status in ("pending", "failed", "running", "processed")]
    async with memory_store.factory() as db:
        db.add(MigrationState(key="relationship_affect_v1", status="completed", details_json='{"cutover_turn_id":0}'))
        db.add(UserProfileFact(user_id="alice", channel_id="channel", category="preference", key="drink", value="tea", confidence=0.9, evidence_count=4))
        for turn, status in zip(turns, ("pending", "failed", "running", "processed")):
            event = AgentEvent(turn_id=turn.id, sequence=4, event_type="relationship_evaluation", status=status, model_visible=False, payload_json='{"model":"legacy"}')
            db.add(event)
            await db.flush()
            db.add(RelationshipEvidence(
                turn_id=turn.id, subject_user_id="alice", user_id="alice", channel_id="channel",
                persona_prompt="Captured persona", payload_json=json.dumps({
                    "turn_id": turn.id, "subject_user_id": "alice", "user": "unverified summary",
                    "assistant": "historical simulation",
                }),
                event_id=event.id, status=status, attempts=3,
            ))
        await db.commit()
    async with memory_store.factory() as db:
        assert await migration.migrate_memory_evidence(db, datetime.utcnow()) == {"pending": 1, "failed": 1, "running": 1, "processed": 1}
        await db.rollback()
    async with memory_store.factory() as db:
        assert await db.scalar(select(func.count()).select_from(MemoryEvidence)) == 0
        assert await db.get(MigrationState, migration.MIGRATION_KEY) is None
        await migration.migrate_memory_evidence(db, datetime.utcnow())
        await db.commit()
    async with memory_store.factory() as db:
        assert await migration.migrate_memory_evidence(db, datetime.utcnow()) == {"pending": 0, "failed": 0, "running": 0, "processed": 0}
        await db.commit()
    assert await recovery.recover_unqueued_memory_evidence("synthetic") == 0
    batch = await store.claim_memory_extraction("alice", "channel", batch_size=8, model="synthetic")
    assert batch.turn_ids == tuple(turn.id for turn in turns[:3])
    assert [episode["user"] for episode in batch.episodes] == ["pending", "failed", "running"]
    assert all("assistant" not in episode for episode in batch.episodes)
    await store.commit_memory_extraction(batch, _result(batch, facts=False, memories=False))
    async with memory_store.factory() as db:
        old = list((await db.scalars(select(RelationshipEvidence).order_by(RelationshipEvidence.turn_id))).all())
        old_audit = list((await db.scalars(select(AgentEvent).where(AgentEvent.event_type == "relationship_evaluation").order_by(AgentEvent.turn_id))).all())
        assert [row.status for row in old] == ["pending", "failed", "running", "processed"]
        assert [event.status for event in old_audit] == ["pending", "failed", "running", "processed"]
        assert (await db.scalar(select(UserProfileFact))).evidence_count == 4
        assert (await db.get(MemoryEvidence, (turns[-1].id, "alice"))).event_id is None


async def test_recovery_preserves_old_boundary_and_captures_finalized_unqueued_turn(memory_store):
    await _initialize(memory_store.factory)
    turn = await _turn(memory_store.factory)
    assert await recovery.recover_unqueued_memory_evidence("synthetic") == 1
    assert await recovery.recover_unqueued_memory_evidence("synthetic") == 0
    batch = await store.claim_memory_extraction("alice", "channel", batch_size=1, model="synthetic")
    assert batch.turn_ids == (turn.id,) and batch.persona_prompt == "A thoughtful conversational character."


async def test_canonical_rebinding_fences_memory_but_leaves_historical_simulation_unchanged(memory_store):
    turn = await _turn(memory_store.factory, "platform-alice")
    await _enqueue(turn)
    batch = await store.claim_memory_extraction("platform-alice", "channel", batch_size=1, model="synthetic")
    async with memory_store.factory() as db:
        db.add(UserRelation(user_id="platform-alice", channel_id="channel", trust=83))
        db.add(UserAffect(user_id="platform-alice", channel_id="channel", version=9, emotions_json='[{"name":"legacy"}]'))
        await db.commit()
    await identity.migrate_legacy_user_state("channel", ["platform-alice"], "alice")
    with pytest.raises(MemoryConflict):
        await store.commit_memory_extraction(batch, _result(batch, facts=False, memories=False))
    async with memory_store.factory() as db:
        assert await resolve_canonical_owner(db, "platform-alice", "channel") == "alice"
        relation = await db.get(UserRelation, ("platform-alice", "channel"))
        affect = await db.get(UserAffect, ("platform-alice", "channel"))
        assert relation.trust == 83 and affect.version == 9 and affect.emotions_json == '[{"name":"legacy"}]'
        assert await db.get(UserRelation, ("alice", "channel")) is None
    retry = await store.claim_memory_extraction("alice", "channel", batch_size=1, model="synthetic")
    assert retry.evidence_keys == ((turn.id, "platform-alice"),)


async def test_participant_evidence_uses_only_directed_real_authors_not_siblings_or_quotes(memory_store):
    inputs = []
    for user, directed in (("alice", True), ("bob", False)):
        inputs.append({
            "host_author": {"version": 1, "user_id": user, "speaker_id": f"member-{user}", "source_message_id": f"msg-{user}", "directed": directed, "evidence_eligible": directed},
            "own_text": f"{user}'s own words", "content": "quoted context from someone else",
            "source_time": {"event_at": "2026-10-01T10:00:00+00:00" if user == "alice" else "2026-11-01T10:00:00+00:00",
                            "observed_at": None, "timestamp_source": "native_event_timestamp"},
        })
    turn = await _turn(memory_store.factory, host_inputs=inputs)
    assert await evidence.enqueue_participant_memory_evidence(turn_id=turn.id, persona_prompt="Persona", model="synthetic") == 1
    batch = await store.claim_memory_extraction("alice", "channel", batch_size=1, model="synthetic")
    assert batch.episodes[0]["user"] == "alice's own words"
    assert len(batch.episodes[0]["inputs"]) == 1
    assert batch.episodes[0]["inputs"][0]["time_evidence"]["author_id"] == "alice"
    assert batch.episodes[0]["inputs"][0]["time_evidence"]["event_at"] == "2026-10-01T10:00:00+00:00"
    assert await store.claim_memory_extraction("bob", "channel", batch_size=1, model="synthetic") is None


async def test_autonomous_archive_never_queues_new_memory_or_replays_simulated_prose(memory_store):
    await _initialize(memory_store.factory)
    inputs = [
        {
            "host_author": {"version": 1, "user_id": user, "speaker_id": user, "source_message_id": f"msg-{user}",
                            "directed": False, "evidence_eligible": False},
            "own_text": own_text,
        }
        for user, own_text in (("alice", "I prefer tea."), ("bob", "Unselected background remark."))
    ]
    turn = await _turn(memory_store.factory, host_inputs=inputs)
    async with memory_store.factory() as db, db.begin():
        persisted = await db.get(AgentTurn, turn.id)
        persisted.trigger_kind = "autonomous"
        persisted.final_text = "An invented life event."
        context = await db.get(ContextSession, turn.session_id)
        context.purpose = "companion"
        db.add(AgentEvent(
            turn_id=turn.id, sequence=5, event_type="companion_participation", model_visible=False,
            payload_json=json.dumps({"version": 1, "confirmed": True, "participants": [
                {"user_id": "alice", "speaker_id": "alice", "source_message_ids": ["msg-alice"]},
            ]}),
        ))

    assert not await _enqueue(turn)
    assert await evidence.enqueue_participant_memory_evidence(turn_id=turn.id, persona_prompt="Persona", model="test") == 0
    assert await recovery.recover_unqueued_memory_evidence("test") == 0

    async with memory_store.factory() as db, db.begin():
        event = await audit.create_extraction_event(
            db, turn_id=turn.id, user_id="alice", subject_user_id="alice", model="test", queued_at=datetime.utcnow(),
        )
        db.add(MemoryEvidence(
            turn_id=turn.id, user_id="alice", subject_user_id="alice", channel_id="channel",
            persona_prompt="Persona", event_id=event.id,
            payload_json=json.dumps({"turn_id": turn.id, "user": "Unverified summary", "inputs": [],
                                     "assistant": "An invented life event."}),
        ))
    batch = await store.claim_memory_extraction("alice", "channel", batch_size=1, model="test")
    assert batch is not None
    assert [item["text"] for item in batch.episodes[0]["inputs"]] == ["I prefer tea."]
    prompt = extraction.build_extraction_prompt(batch.persona_prompt, [], batch.episodes)
    assert "I prefer tea." in prompt
    assert all(text not in prompt for text in ("life event", "Unverified summary", "Unselected background"))
    await store.commit_memory_extraction(batch, _result(batch, facts=False, memories=False))


async def test_strict_native_extraction_commits_real_serialized_transport_result(memory_store, monkeypatch):
    turn = await _turn(memory_store.factory, user="private-memory-owner", host_inputs=[{
        "content": "I prefer tea.", "own_text": "I prefer tea.",
        "host_author": {
            "version": 1, "user_id": "private-memory-owner", "speaker_id": "m_scoped",
            "source_message_id": "private-native-message", "directed": True, "evidence_eligible": True,
        },
        "source_time": {
            "event_at": "2026-10-01T10:00:00+00:00", "observed_at": "2026-10-01T10:01:00+00:00",
        },
    }])
    await _enqueue(turn)
    batch = await store.claim_memory_extraction("private-memory-owner", "channel", batch_size=1, model="synthetic")
    source = batch.episodes[0]["inputs"][0]["time_evidence"]
    assert source["author_id"] == "private-memory-owner"
    assert source["source_message_id"] == "private-native-message"
    profile_facts = [{
        "category": "preference", "key": "tea", "value": "Tea", "confidence": 0.9, "aliases": [],
        "provenance": {
            "temporal_kind": "fact", "source_evidence": [{**source, "source_fingerprint": "private-fingerprint"}],
            "supporting_evidence": [],
        },
    }]
    model = ScopedModel(name="memory-wire-model", provider="openai-compatible", api_key="synthetic-key", base_url="https://provider.invalid/v1", extra={"tools": [{"type": "web_search"}]})
    monkeypatch.setattr("utils.llm_model_core.snapshot.get_model_config", lambda *_args: model)
    payload = {"processed_turn_ids": list(batch.turn_ids), "profile_patches": [], "memory_items": []}
    async with openai_wire_transport(lambda **_body: _wire_response(json.dumps(payload))) as wire:
        result = await extraction.run_memory_extraction(
            LLMChatConfig(), batch.persona_prompt, profile_facts, batch.episodes, batch.channel_id,
        )
        assert result is not None and result.processed_turn_ids == batch.turn_ids
        assert len(wire.requests) == 1
        body = wire.requests[0]
        assert not {"tools", "functions", "tool_choice", "function_call", "parallel_tool_calls"} & body.keys()
        assert "relationship" not in json.loads(body["messages"][-1]["content"])
        prompt = json.loads(body["messages"][-1]["content"])
        safe_keys = {"source_ref", "event_at", "observed_at", "applied_at", "timestamp_source"}
        projected = prompt["episodes"][0]["inputs"][0]
        assert set(projected) == {"text", "time_evidence"}
        assert projected["text"] == "I prefer tea."
        assert projected["time_evidence"] == {key: source[key] for key in safe_keys}
        assert prompt["existing_profile_facts"][0]["provenance"]["source_evidence"] == [projected["time_evidence"]]
        serialized = json.dumps(body)
        assert not any(key in serialized for key in (
            "author_id", "subject_user_id", "source_message_id", "source_fingerprint", "event_ref",
            "private-memory-owner", "private-native-message", "private-fingerprint",
        ))
        assert source["source_message_id"] == "private-native-message"
        assert profile_facts[0]["provenance"]["source_evidence"][0]["source_fingerprint"] == "private-fingerprint"
        assert all(options["max_retries"] == 0 for options in wire.client_options)
    await store.commit_memory_extraction(batch, result)


async def test_worker_cancel_through_real_transport_restores_pending_claim(memory_store, monkeypatch):
    turn = await _turn(memory_store.factory)
    model = ScopedModel(name="memory-wire-model", provider="openai-compatible", api_key="synthetic-key", base_url="https://provider.invalid/v1")
    monkeypatch.setattr("utils.llm_model_core.snapshot.get_model_config", lambda *_args: model)
    entered = asyncio.Event()
    warnings = []

    async def blocked(**_body):
        entered.set()
        await asyncio.Event().wait()

    config = LLMChatConfig(memory={'extraction': {'debounce_seconds': 0, 'request_timeout': 30}})
    async with openai_wire_transport(blocked):
        worker.schedule_memory_extraction(config, turn_id=turn.id, user_id="alice", channel_id="channel", persona_prompt="Persona", warn=warnings.append)
        await asyncio.wait_for(entered.wait(), 5)
        await worker.cancel_pending_extractions()
    async with memory_store.factory() as db:
        row = await db.get(MemoryEvidence, (turn.id, "alice"))
        owner = await db.get(MemoryOwner, ("alice", "channel"))
        assert row.status == "pending" and owner.claim_ref == ""
        assert (await db.get(AgentEvent, row.event_id)).status == "pending"
    assert warnings == []


def _contention_worker(monkeypatch):
    model = ScopedModel(name="memory-wire-model", provider="openai-compatible", api_key="synthetic-key",
                        base_url="https://provider.invalid/v1")
    monkeypatch.setattr("utils.llm_model_core.snapshot.get_model_config", lambda *_args: model)
    return LLMChatConfig(memory={"extraction": {"debounce_seconds": 0, "batch_size": 1}})


def _empty_extraction(**body):
    episodes = json.loads(body["messages"][-1]["content"])["episodes"]
    return _wire_response(json.dumps({
        "processed_turn_ids": [episode["turn_id"] for episode in episodes],
        "profile_patches": [], "memory_items": [],
    }))


async def _drain_memory_tasks():
    async with asyncio.timeout(5):
        while tasks := tuple(worker._PENDING_EXTRACTIONS):
            await asyncio.gather(*tasks)


def _assert_sqlite_busy(error):
    assert isinstance(error.orig, sqlite3.OperationalError)
    assert error.orig.sqlite_errorcode & 0xFF == sqlite3.SQLITE_BUSY


@pytest.mark.parametrize("memory_store", [0], indirect=True)
async def test_contended_multi_owner_claims_and_enqueue_drain_without_another_message(memory_store, monkeypatch):
    alice = await _turn(memory_store.factory)
    bob = await _turn(memory_store.factory, "bob")
    cara = await _turn(memory_store.factory, "cara")
    for turn in (alice, bob):
        assert await _enqueue(turn)
    config = _contention_worker(monkeypatch)
    claim = worker.claim_memory_extraction
    enqueue = worker.enqueue_memory_evidence
    claim_blocked = {turn.user_id: asyncio.Event() for turn in (alice, bob)}
    enqueue_blocked = asyncio.Event()
    warnings = []

    async def observe_claim(user_id, channel_id, **kwargs):
        try:
            return await claim(user_id, channel_id, **kwargs)
        except OperationalError as error:
            _assert_sqlite_busy(error)
            claim_blocked[user_id].set()
            raise

    async def observe_enqueue(**kwargs):
        try:
            return await enqueue(**kwargs)
        except OperationalError as error:
            _assert_sqlite_busy(error)
            enqueue_blocked.set()
            raise

    monkeypatch.setattr(worker, "claim_memory_extraction", observe_claim)
    monkeypatch.setattr(worker, "enqueue_memory_evidence", observe_enqueue)
    async with openai_wire_transport(_empty_extraction) as wire:
        async with memory_store.engine.connect() as writer:
            await writer.execute(text("BEGIN IMMEDIATE"))
            for turn in (alice, bob):
                worker._start_worker(config, (turn.user_id, "channel"), warnings.append)
            worker.schedule_memory_extraction(config, turn_id=cara.id, user_id=cara.user_id, channel_id="channel",
                                              persona_prompt="Persona", warn=warnings.append)
            async with asyncio.timeout(5):
                await asyncio.gather(enqueue_blocked.wait(), *(event.wait() for event in claim_blocked.values()))
            assert wire.requests == [] and warnings == []
            await writer.rollback()
        await _drain_memory_tasks()

    async with memory_store.factory() as db:
        rows = (await db.scalars(select(MemoryEvidence).order_by(MemoryEvidence.turn_id))).all()
        assert [(row.turn_id, row.status, row.attempts) for row in rows] == [
            (turn.id, "processed", 1) for turn in (alice, bob, cara)
        ]
        assert (await db.scalars(select(MemoryOwner.claim_ref))).all() == ["", "", ""]
    assert len(wire.requests) == 3 and warnings == []


@pytest.mark.parametrize("memory_store", [0], indirect=True)
async def test_busy_commit_rolls_back_and_retries_same_result_while_late_evidence_drains(memory_store, monkeypatch):
    turn = await _turn(memory_store.factory)
    late = await _turn(memory_store.factory, content="I also like coffee.")
    assert await _enqueue(turn)
    config = _contention_worker(monkeypatch)
    entered, respond, busy = (asyncio.Event() for _ in range(3))
    warnings = []
    commit = worker.commit_memory_extraction
    settlements = []
    requests = []

    async def wire_response(**body):
        episode, = json.loads(body["messages"][-1]["content"])["episodes"]
        requests.append(episode["turn_id"])
        if episode["turn_id"] != turn.id:
            return _empty_extraction(**body)
        entered.set()
        await respond.wait()
        return _wire_response(json.dumps({
            "processed_turn_ids": [turn.id], "memory_items": [],
            "profile_patches": [{
                "category": "preference", "key": "drink", "value": "tea", "confidence": 0.9,
                "evidence": "I prefer tea.", "temporal_kind": "fact",
                "source_refs": [episode["inputs"][0]["time_evidence"]["source_ref"]],
            }],
        }))

    async def observe_commit(batch, result, *, memory):
        settlements.append((batch, result, memory))
        try:
            return await commit(batch, result, memory=memory)
        except OperationalError as error:
            _assert_sqlite_busy(error)
            # A rollback-journal reader allows transactional updates but prevents COMMIT.
            assert error.statement is None
            busy.set()
            raise

    monkeypatch.setattr(worker, "commit_memory_extraction", observe_commit)
    async with openai_wire_transport(wire_response) as wire:
        worker._start_worker(config, (turn.user_id, "channel"), warnings.append)
        await asyncio.wait_for(entered.wait(), 5)
        # Another writer can enqueue evidence while the external model call is pending.
        assert await _enqueue(late)
        worker._start_worker(config, (turn.user_id, "channel"), warnings.append)
        async with memory_store.engine.connect() as reader:
            await reader.execute(text("BEGIN"))
            assert (await reader.execute(select(MemoryOwner.claim_ref))).scalar_one()
            respond.set()
            await asyncio.wait_for(busy.wait(), 5)
            assert requests == [turn.id] and warnings == []
            assert (await reader.execute(select(MemoryEvidence.status).order_by(MemoryEvidence.turn_id))).scalars().all() == [
                "running", "pending",
            ]
            assert (await reader.execute(select(func.count()).select_from(UserProfileFact))).scalar_one() == 0
            await reader.rollback()
        await _drain_memory_tasks()

    initial, retried = settlements[:2]
    assert all(first is second for first, second in zip(initial, retried, strict=True))
    async with memory_store.factory() as db:
        rows = (await db.scalars(select(MemoryEvidence).order_by(MemoryEvidence.turn_id))).all()
        assert [(row.status, row.attempts) for row in rows] == [("processed", 1), ("processed", 1)]
        for row in rows:
            assert (await db.get(AgentEvent, row.event_id)).status == "succeeded"
        assert (await db.scalars(select(MemoryOwner.claim_ref))).one() == ""
        assert (await db.scalars(select(UserProfileFact.evidence_count))).one() == 1
    assert requests == [turn.id, late.id] and len(wire.requests) == 2 and warnings == []


async def test_worker_waits_for_another_live_claim_when_new_evidence_exists(memory_store, monkeypatch):
    turn = await _turn(memory_store.factory)
    late = await _turn(memory_store.factory, content="I also like coffee.")
    assert await _enqueue(turn)
    original = await store.claim_memory_extraction("alice", "channel", batch_size=1, model="synthetic")
    assert original is not None
    assert await _enqueue(late)
    config = _contention_worker(monkeypatch)
    deferred = asyncio.Event()
    warnings = []

    async def observe_claim(*args, **kwargs):
        try:
            return await store.claim_memory_extraction(*args, **kwargs)
        except MemoryClaimDeferred:
            deferred.set()
            raise

    monkeypatch.setattr(worker, "claim_memory_extraction", observe_claim)
    async with openai_wire_transport(_empty_extraction) as wire:
        worker._start_worker(config, (turn.user_id, "channel"), warnings.append)
        await asyncio.wait_for(deferred.wait(), 5)
        assert wire.requests == []
        await store.commit_memory_extraction(original, _result(original, facts=False, memories=False))
        await _drain_memory_tasks()
    assert len(wire.requests) == 1 and warnings == []
    assert json.loads(wire.requests[0]["messages"][-1]["content"])["episodes"][0]["turn_id"] == late.id


@pytest.mark.parametrize("memory_store", [0], indirect=True)
@pytest.mark.parametrize("lock_clears", [True, False], ids=["clears", "persists"])
async def test_cancelled_worker_retries_busy_claim_compensation(memory_store, monkeypatch, lock_clears):
    turn = await _turn(memory_store.factory, "private-owner-id")
    await _initialize(memory_store.factory)
    assert await _enqueue(turn)
    config = _contention_worker(monkeypatch)
    entered, busy = asyncio.Event(), asyncio.Event()
    warnings = []

    async def blocked(**_body):
        entered.set()
        await asyncio.Event().wait()

    async def observe_release(batch, error, *, cancelled):
        assert cancelled
        try:
            await store.release_memory_extraction(batch, error, cancelled=cancelled)
        except OperationalError as exc:
            _assert_sqlite_busy(exc)
            busy.set()
            raise

    monkeypatch.setattr(worker, "release_memory_extraction", observe_release)
    async with openai_wire_transport(blocked) as wire:
        worker._start_worker(config, (turn.user_id, "channel"), warnings.append)
        await asyncio.wait_for(entered.wait(), 5)
        async with memory_store.engine.connect() as writer:
            await writer.execute(text("BEGIN IMMEDIATE"))
            cancelled = asyncio.create_task(worker.cancel_pending_extractions())
            await asyncio.wait_for(busy.wait(), 5)
            assert not cancelled.done()
            if not lock_clears:
                await asyncio.wait_for(cancelled, 5)
            await writer.rollback()
        await asyncio.wait_for(cancelled, 5)
    assert len(wire.requests) == 1
    if not lock_clears:
        assert len(warnings) == 1 and "OperationalError (SQLITE_BUSY)" in warnings[0]
        assert "private-owner-id" not in warnings[0] and "chat_memory_owners" not in warnings[0]
        async with memory_store.factory() as db:
            row = await db.get(MemoryEvidence, (turn.id, turn.user_id))
            assert row.status == "running" and row.attempts == 1
        # After disposal a new runtime can recover the durable uncommitted claim.
        async with openai_wire_transport(_empty_extraction) as recovered_wire:
            await worker.resume_memory_extractions(config, warnings.append)
            await _drain_memory_tasks()
        assert len(recovered_wire.requests) == 1 and len(warnings) == 1
        async with memory_store.factory() as db:
            row = await db.get(MemoryEvidence, (turn.id, turn.user_id))
            assert row.status == "processed" and row.attempts == 2
            assert (await db.get(MemoryOwner, (turn.user_id, "channel"))).claim_ref == ""
        return
    async with memory_store.factory() as db:
        row = await db.get(MemoryEvidence, (turn.id, turn.user_id))
        assert row.status == "pending" and row.attempts == 1
        assert (await db.get(AgentEvent, row.event_id)).status == "pending"
        assert (await db.get(MemoryOwner, (turn.user_id, "channel"))).claim_ref == ""
    assert warnings == []


@pytest.mark.parametrize("wrap", [False, True])
async def test_non_lock_sqlite_failure_is_not_retried_and_sql_and_binds_are_not_logged(memory_store, monkeypatch, wrap):
    turn = await _turn(memory_store.factory, "private-owner-id")
    assert await _enqueue(turn)
    config = _contention_worker(monkeypatch)
    warnings = []
    attempts = 0

    async def invalid_sql(db, prepared):
        nonlocal attempts
        attempts += 1
        try:
            await db.execute(text("SELECT :owner FROM missing_private_statement"), {"owner": prepared.user_id})
        except OperationalError as exc:
            assert "private-owner-id" in str(exc) and "missing_private_statement" in str(exc)
            if wrap:
                raise RuntimeError(f"memory persistence failed: {exc}") from exc
            raise
        pytest.fail("invalid SQL unexpectedly succeeded")

    monkeypatch.setattr(store, "apply_memory_updates", invalid_sql)
    async with openai_wire_transport(_empty_extraction) as wire:
        worker._start_worker(config, (turn.user_id, "channel"), warnings.append)
        await _drain_memory_tasks()
    assert attempts == 1 and len(wire.requests) == 1
    assert len(warnings) == 1 and "OperationalError (SQLITE_ERROR)" in warnings[0]
    async with memory_store.factory() as db:
        row = await db.get(MemoryEvidence, (turn.id, turn.user_id))
        audit = await db.get(AgentEvent, row.event_id)
        assert row.status == audit.status == "failed"
        assert (await db.get(MemoryOwner, (turn.user_id, "channel"))).claim_ref == ""
        for error in (warnings[0], row.error, json.loads(audit.payload_json)["error"]):
            assert "private-owner-id" not in error and "missing_private_statement" not in error


async def test_extraction_retains_profile_merge_embedding_dedup_and_capacity(memory_store, monkeypatch):
    async with memory_store.factory() as db:
        db.add(UserProfileFact(
            user_id="alice", channel_id="channel", category="preference", key="drink",
            value="green tea", confidence=0.8, evidence_count=2, embedding_json="[1.0,0.0]",
        ))
        db.add(UserMemory(
            user_id="alice", channel_id="channel", text="An existing shared event.",
            importance=0.7, embedding_json="[1.0,0.0]",
        ))
        await db.commit()
    requested = []

    async def embedding(_config, text):
        requested.append(text)
        return [0.0, 1.0] if text.startswith("A new") else [1.0, 0.0]

    monkeypatch.setattr(memory_update, "embed_text", embedding)
    first = await _turn(memory_store.factory)
    await _enqueue(first)
    batch = await store.claim_memory_extraction("alice", "channel", batch_size=1, model="synthetic")
    result = extraction.MemoryExtractionResult(
        batch.turn_ids,
        [ProfilePatch("preference", "drink", "tea", 0.9, "A new explicit statement.")],
        [MemoryItem("An existing shared event.", 0.95), MemoryItem("A new shared event.", 0.8)],
    )
    config = LLMChatConfig(memory={'max_records_per_user': 1})
    prepared = await memory_update.prepare_memory_updates(config, "alice", "channel", result)
    changes = await store.commit_memory_extraction(batch, result, memory=prepared)
    assert changes == {"profile_facts": 1, "new_memories": 0, "reinforced_memories": 1}
    async with memory_store.factory() as db:
        fact = await db.scalar(select(UserProfileFact))
        memories = list((await db.scalars(select(UserMemory))).all())
        assert fact.value == "green tea" and fact.evidence_count == 3
        assert fact.confidence == pytest.approx(0.95) and json.loads(fact.embedding_json) == [1.0, 0.0]
        assert len(memories) == 1 and memories[0].importance == 0.95
    assert "preference:drink:tea" in requested


async def test_memory_commit_rechecks_capacity_after_preparation(memory_store):
    first = await _turn(memory_store.factory)
    await _enqueue(first)
    batch = await store.claim_memory_extraction("alice", "channel", batch_size=1, model="synthetic")
    result = _result(batch, facts=False)
    prepared = await memory_update.prepare_memory_updates(
        LLMChatConfig(memory={'max_records_per_user': 1}), "alice", "channel", result,
    )
    async with memory_store.factory() as db:
        db.add(UserMemory(user_id="alice", channel_id="channel", text="An independently admitted event.", importance=0.9))
        await db.commit()
    changes = await store.commit_memory_extraction(batch, result, memory=prepared)
    assert changes["new_memories"] == 0
    async with memory_store.factory() as db:
        row = await db.get(MemoryEvidence, (first.id, "alice"))
        payload = json.loads((await db.get(AgentEvent, row.event_id)).payload_json)
        assert payload["changes"]["new_memories"] == 0
        assert await db.scalar(select(func.count()).select_from(UserMemory)) == 1


def test_clock_keeps_policy_timezone_separate_from_unknown_member_timezone():
    clock = clock_context(datetime(2026, 11, 9, 1, 2, tzinfo=UTC))
    assert clock == {
        "now_utc": "2026-11-09T01:02:00+00:00",
        "policy_timezone": "Asia/Shanghai",
        "policy_local_time": "2026-11-09T09:02:00+08:00",
        "member_timezone": None,
    }
    with pytest.raises(ValueError, match="aware"):
        clock_context(datetime(2026, 11, 9))


async def test_memory_reinforcement_retains_original_plan_time_and_new_support(memory_store, monkeypatch):
    origin = "2026-10-01T10:00:00+00:00"
    later = "2026-11-09T10:00:00+00:00"

    async def vector(*_args):
        return [1.0, 0.0]

    monkeypatch.setattr(memory_update, "embed_text", vector)
    monkeypatch.setattr(memory_context, "embed_text", vector)
    stored_at = datetime(2026, 10, 2)
    first_ref = None
    for position, event_at in enumerate((origin, later)):
        turn = await _turn(memory_store.factory, host_inputs=[{
            "content": json.dumps({"speaker": "alice", "content": "I plan to take an exam tomorrow."}),
            "source_time": {"event_at": event_at, "observed_at": event_at, "timestamp_source": "native_event_timestamp"},
        }])
        assert await _enqueue(turn)
        batch = await store.claim_memory_extraction("alice", "channel", batch_size=1, model="synthetic")
        reference = batch.episodes[0]["inputs"][0]["time_evidence"]["source_ref"]
        result = extraction.MemoryExtractionResult(batch.turn_ids, [], [
            MemoryItem("The member planned to take an exam the next day.", 0.8 + position * 0.1, "plan", (reference,)),
        ])
        updates = await memory_update.prepare_memory_updates(LLMChatConfig(), "alice", "channel", result)
        await store.commit_memory_extraction(batch, result, memory=updates)
        async with memory_store.factory() as db:
            row = await db.scalar(select(UserMemory))
            if position == 0:
                first_ref = reference
                row.created_at = stored_at
                await db.commit()
            else:
                provenance = await db.get(MemoryProvenance, ("memory", row.id))
                assert row.created_at == stored_at
                assert provenance.temporal_kind == "plan"
                assert json.loads(provenance.origin_json)[0]["event_at"] == origin
                assert json.loads(provenance.origin_json)[0]["source_ref"] == first_ref
                assert json.loads(provenance.origin_json)[0]["author_id"] == "alice"
                assert "source_message_id" in json.loads(provenance.origin_json)[0]
                assert json.loads(provenance.support_json)[0]["event_at"] == later
    context = await memory_context.load_memory_context(LLMChatConfig(), "alice", "channel", "exam")
    rendered = json.loads(context.relevant_memories[0])
    assert rendered["temporal_kind"] == "plan"
    assert rendered["source_evidence"][0]["event_at"] == origin
    assert rendered["supporting_evidence"][0]["event_at"] == later
    safe_keys = {"source_ref", "event_at", "observed_at", "applied_at", "timestamp_source"}
    assert set(rendered["source_evidence"][0]) == safe_keys
    assert set(rendered["supporting_evidence"][0]) == safe_keys


async def test_legacy_journal_observation_never_becomes_message_event_time(memory_store):
    turn = await _turn(memory_store.factory)
    async with memory_store.factory() as db:
        event = await db.scalar(select(AgentEvent).where(AgentEvent.turn_id == turn.id, AgentEvent.event_type == "user_input"))
        context = await db.get(ContextSession, turn.session_id)
        message = JournalMessage(
            scope_id=context.scope_id, native_message_id="legacy", direction="incoming", speaker_id="alice",
            created_at=datetime(2025, 1, 1), observed_at=datetime(2026, 11, 1), version=2,
        )
        db.add(message)
        await db.flush()
        original = JournalMessageVersion(message_id=message.id, version=1, fingerprint="a" * 64,
                                         observed_at=datetime(2026, 10, 1))
        edited = JournalMessageVersion(message_id=message.id, version=2, fingerprint="b" * 64,
                                       observed_at=datetime(2026, 11, 1))
        db.add_all([original, edited])
        await db.flush()
        db.add(JournalTurnSource(turn_id=turn.id, session_id=turn.session_id, message_id=message.id,
                                version_id=original.id, event_id=event.id, relation="input"))
        await db.commit()
        source = (await turn_time_evidence(db, [turn.id]))[turn.id][0]
        assert source["event_at"] is None
        assert source["observed_at"] == "2026-10-01T00:00:00+00:00"
        assert source["timestamp_source"] == "journal_version_observation"
        assert source["author_id"] == "alice"
        assert source["source_ref"] == message.message_ref + ":v1"


async def test_temporal_memory_cannot_cite_another_members_input(memory_store):
    turn = await _turn(memory_store.factory)
    await _enqueue(turn)
    batch = await store.claim_memory_extraction("alice", "channel", batch_size=1, model="synthetic")
    result = extraction.MemoryExtractionResult(batch.turn_ids, [], [
        MemoryItem("A plan without this member's evidence.", 0.8, "plan", ("another-member-event",)),
    ])
    prepared = await memory_update.prepare_memory_updates(LLMChatConfig(), "alice", "channel", result)
    with pytest.raises(ValueError, match="outside its captured member evidence"):
        await store.commit_memory_extraction(batch, result, memory=prepared)
    async with memory_store.factory() as db:
        row = await db.get(MemoryEvidence, (turn.id, "alice"))
        assert row.status == "running"
        assert await db.scalar(select(func.count()).select_from(MemoryProvenance)) == 0
        assert await db.scalar(select(func.count()).select_from(UserMemory)) == 0


async def test_legacy_memory_reinforcement_records_unknown_origin_without_renewing_time(memory_store):
    original_storage_time = datetime(2001, 2, 3)
    async with memory_store.factory() as db:
        memory = UserMemory(user_id="alice", channel_id="channel", text="A shared event.", importance=0.7,
                            created_at=original_storage_time)
        db.add(memory)
        await db.commit()
        identifier = memory.id
    turn = await _turn(memory_store.factory)
    await _enqueue(turn)
    batch = await store.claim_memory_extraction("alice", "channel", batch_size=1, model="synthetic")
    ref = batch.episodes[0]["inputs"][0]["time_evidence"]["source_ref"]
    result = extraction.MemoryExtractionResult(batch.turn_ids, [], [MemoryItem("A shared event.", 0.9, "unknown", (ref,))])
    prepared = await memory_update.prepare_memory_updates(LLMChatConfig(), "alice", "channel", result)
    await store.commit_memory_extraction(batch, result, memory=prepared)
    async with memory_store.factory() as db:
        memory = await db.get(UserMemory, identifier)
        provenance = await db.get(MemoryProvenance, ("memory", identifier))
        assert memory.created_at == original_storage_time
        assert memory.importance == 0.9
        assert provenance.temporal_kind == "unknown" and json.loads(provenance.origin_json) == []
        assert json.loads(provenance.support_json)[0]["source_ref"] == ref
        assert json.loads(provenance.support_json)[0]["event_at"] is None
