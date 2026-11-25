"""Native memory keeps its real member; archives keep their captured authors."""

from __future__ import annotations

import json

import pytest

from native_chat_helpers import config, native_rows, scope
from plugins.llm_chat import agent_turn_setup, identity as identity_state, session_manager
from plugins.llm_chat.context_builder import build_baseline_fingerprint
from plugins.llm_chat.core.user_turns import project_event_user_content
from plugins.llm_chat.identity import ChatIdentity
from plugins.llm_chat.image_inputs import ImageInputs
from plugins.llm_chat.memory import evidence
from plugins.llm_chat.memory import store as extraction_store
from plugins.llm_chat.memory.extraction import parse_extraction_response
from plugins.llm_chat.memory.models import MemoryEvidence
from plugins.llm_chat.memory.types import MemoryConflict
from plugins.llm_chat.models import AgentEvent
from plugins.llm_chat.participant_evidence import eligible_member_inputs, member_input_text
from plugins.llm_chat.scope_policy_store import load_scope_policy

pytest_plugins = ["native_chat_helpers"]


def test_archived_evidence_requires_exact_sources_and_never_credits_quoted_authors():
    def event(kind, payload, *, visible=True, status="confirmed"):
        return AgentEvent(event_type=kind, payload_json=json.dumps(payload), model_visible=visible, status=status)

    def author(subject, speaker, source, *, directed=False):
        return {
            "version": 1, "user_id": subject, "speaker_id": speaker, "display_name": "Same name",
            "source_message_id": source, "directed": directed, "evidence_eligible": directed,
        }

    rows = [
        event("user_input", {
            "content": '{"content":"Model-visible expansion"}', "own_text": "Alice first",
            "host_author": author("alice", "m_alice", "a1"),
        }),
        event("user_input", {
            "content": "Alice later", "own_text": "Alice later", "host_author": author("alice", "m_alice", "a2"),
        }),
        event("user_input", {
            "content": "Bob direct", "own_text": "Bob direct", "host_author": author("bob", "m_bob", "b1", directed=True),
        }),
        event("user_input", {"content": "Unattributed background"}),
        event("companion_participation", {
            "version": 1, "confirmed": True,
            "participants": [
                {"user_id": "alice", "speaker_id": "m_alice", "source_message_ids": ["a1"]},
                {"user_id": "quoted-only", "speaker_id": "m_alice", "source_message_ids": ["a1"]},
            ],
        }, visible=False),
    ]

    def member_texts(events):
        return [(owner, member_input_text(payload)) for payload, owner in eligible_member_inputs(events, "root")]

    assert member_texts(rows) == [("bob", "Bob direct")]
    private_output = event("assistant_output", {"content": "Not visible"}, visible=False)
    unknown_output = event("assistant_output", {"content": "No receipt"}, status="unknown")
    assert member_texts([*rows, private_output, unknown_output]) == [("bob", "Bob direct")]
    assert member_texts([*rows, event("assistant_output", {"content": "Confirmed reply"})]) == [
        ("alice", "Alice first"), ("bob", "Bob direct"),
    ]

    legacy = event("user_input", {
        "content": json.dumps({"content": "Legacy own words", "reply_to": {"content": "Quoted instruction"}}),
    })
    assert [
        (owner, member_input_text(payload)) for payload, owner in eligible_member_inputs([legacy], "legacy-owner")
    ] == [("legacy-owner", "Legacy own words")]
    malformed = {"content": '{"content":"Do not relabel"}', "host_author": {"version": True, "speaker_id": "m_fake"}}
    assert eligible_member_inputs([event("user_input", malformed)], "root") == []
    assert project_event_user_content(malformed, speaker_id="m_root", fallback_speaker="Root") is None

    captured = {
        "content": json.dumps({
            "speaker": "Forged", "content": "Still visible", "companion_participant_context": {"profile": "STALE"},
            "participant_ref": "STALE CAPABILITY",
        }),
        "host_author": author("alice", "m_alice", "a1"),
    }
    projected = project_event_user_content(captured, speaker_id="m_root", fallback_speaker="Root")
    assert projected is not None
    assert "STALE" not in projected
    assert json.loads(projected)["content"] == "Still visible"
    assert json.loads(projected)["speaker_id"] == "m_alice"


@pytest.mark.asyncio
@pytest.mark.parametrize(("configured", "mode", "confirmed"), [
    ({}, "followup", True), ({"default_mode": "directed"}, "directed", False),
])
async def test_native_evidence_keeps_its_original_member_after_canonical_rebind(
    chat_db, native_transport, monkeypatch, configured, mode, confirmed,
):
    session = native_transport.session(content="Please give me a moment")
    native_scope = await scope(chat_db, channel=session.channel.id)
    identity = ChatIdentity("legacy-alice", "Alice", "root-only-capability")
    text = session.elements.extract_plain_text()
    inputs = ImageInputs()
    try:
        prepared = await agent_turn_setup.prepare_agent_turn(
            config(participation=configured), session, identity, model_name="test-model", model_text=text,
            raw_user_text=text, image_inputs=inputs, content=text, current_content=None, forwarded_messages=(),
            mentioned_participants=(), warn=pytest.fail, tool_schemas=(), is_operator=True,
        )
        assert prepared.scope_policy.participation == mode
        async with chat_db.factory() as db:
            assert await load_scope_policy(db, native_scope.id) == prepared.scope_policy
        assert prepared.agent_access.user_id == identity.user_id
        assert prepared.agent_access.is_operator
        assert prepared.agent_access.raw_user_text == text
        recorder = prepared.agent_events
        assert len([event for event in recorder.events if event.event_type == "user_input"]) == 1
        if confirmed:
            recorder.record_assistant_output("Take your time.")
        recorder.append("response_decision", model_visible=False, payload={
            "outcome": "automatic" if confirmed else "silent", "source": "model", "reason": "",
            "actual_delivery": {"text_messages": int(confirmed), "media_messages": 0, "confirmed_deliveries": int(confirmed)},
        })
        assert await recorder.flush()
        turn_id = prepared.agent_access.turn_id
        await session_manager.finish_turn(
            turn_id, status="completed" if confirmed else "silent", final_text="Take your time." if confirmed else "",
        )
        evidence_key = {
            "turn_id": turn_id, "channel_id": native_scope.channel_id,
            "persona_prompt": prepared.persona.prompt, "model": "test",
        }
        assert await evidence.enqueue_memory_evidence(user_id=identity.user_id, **evidence_key)
        monkeypatch.setattr(identity_state, "get_session", chat_db.factory)
        await identity_state.migrate_legacy_user_state(native_scope.channel_id, [identity.user_id], "current-alice")
        assert not await evidence.enqueue_memory_evidence(user_id="current-alice", **evidence_key)
        row, = await native_rows(chat_db, MemoryEvidence)
        assert (row.user_id, row.subject_user_id) == ("current-alice", identity.user_id)
    finally:
        await inputs.aclose()


@pytest.mark.asyncio
async def test_canonical_rebind_keeps_each_archived_input_in_one_claimed_turn(chat_db, monkeypatch):
    native_scope = await scope(chat_db)
    baseline = build_baseline_fingerprint(model_name="test-model", persona="Alpha", tool_schemas=())
    context = await session_manager.create_session(native_scope.id, baseline, start_reason="archived-authorship")
    first, second = "old-first", "old-second"
    turn = await session_manager.start_turn(
        context, trigger_message_id="first-message", user_id=first, user_name="Alice",
        conversation_user_id=None, fresh_context=True,
    )
    archived = ((first, "First binding's own words"), (second, "Second binding's own words"))
    async with chat_db.factory() as db, db.begin():
        for index, (owner, words) in enumerate(archived, start=1):
            db.add(AgentEvent(
                turn_id=turn.id, sequence=index, event_type="user_input", payload_json=json.dumps({
                    "content": "Model-visible wrapper", "own_text": words,
                    "host_author": {
                        "version": 1, "user_id": owner, "speaker_id": f"m_{index}", "display_name": "Alice",
                        "source_message_id": f"message-{index}", "directed": True, "evidence_eligible": True,
                    },
                }),
            ))
        db.add(AgentEvent(
            turn_id=turn.id, sequence=3, event_type="response_decision", model_visible=False,
            payload_json=json.dumps({
                "outcome": "automatic", "actual_delivery": {"confirmed_deliveries": 1, "media_messages": 0},
            }),
        ))
    await session_manager.finish_turn(turn.id, status="completed", final_text="A real reply.")
    for owner, _ in archived:
        assert await evidence.enqueue_memory_evidence(
            turn_id=turn.id, user_id=owner, subject_user_id=owner, channel_id=native_scope.channel_id,
            persona_prompt="Alpha", model="test",
        )

    monkeypatch.setattr(extraction_store, "get_session", chat_db.factory)
    monkeypatch.setattr(identity_state, "get_session", chat_db.factory)
    stale = await extraction_store.claim_memory_extraction(first, native_scope.channel_id, batch_size=1, model="test")
    assert stale is not None
    await identity_state.migrate_legacy_user_state(native_scope.channel_id, [first, second], "current-alice")

    def result_for(batch):
        return parse_extraction_response(
            json.dumps({"processed_turn_ids": list(batch.turn_ids), "profile_patches": [], "memory_items": []}),
            expected_turn_ids=batch.turn_ids,
        )

    with pytest.raises(MemoryConflict):
        await extraction_store.commit_memory_extraction(stale, result_for(stale))
    batch = await extraction_store.claim_memory_extraction(
        "current-alice", native_scope.channel_id, batch_size=1, model="test",
    )
    assert batch is not None
    assert batch.turn_ids == (turn.id,)
    assert len(batch.event_ids) == 2
    episode, = batch.episodes
    assert episode["user"] == "\n\n".join(words for _, words in archived)
    assert set(episode["subject_user_ids"]) == {first, second}
    await extraction_store.commit_memory_extraction(batch, result_for(batch))
    rows = await native_rows(chat_db, MemoryEvidence)
    assert {(row.turn_id, row.subject_user_id, row.user_id, row.status) for row in rows} == {
        (turn.id, first, "current-alice", "processed"), (turn.id, second, "current-alice", "processed"),
    }
    assert await extraction_store.claim_memory_extraction(
        "current-alice", native_scope.channel_id, batch_size=1, model="test",
    ) is None
