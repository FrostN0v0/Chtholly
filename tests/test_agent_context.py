"""Behavioral contracts for AgentEvent context sessions."""

from __future__ import annotations

import json
from types import SimpleNamespace
import base64
from typing import Any, cast
import asyncio
from hashlib import sha256
from pathlib import Path
from datetime import UTC, datetime, timedelta
from dataclasses import replace

import pytest
from satori import Channel, ChannelType
from sqlalchemy import event, select
from arclet.entari import Session
from arclet.entari.config import EntariConfig

if not hasattr(EntariConfig, "instance"):
    setattr(
        EntariConfig, "instance", EntariConfig.load(Path(__file__).resolve().parents[1] / "entari.full.example.yml")
    )

from entari_plugin_database import Base
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from plugins.llm_chat import (
    generation,
    agent_query,
    personality,
    agent_events,
    agent_migration,
    context_builder,
    session_handoff,
    session_manager,
    agent_turn_setup,
    agent_attachments,
    session_inspection,
)
from plugins.llm_chat.core import tool_trace
from plugins.llm_chat.config import LLMChatConfig, PersonaConfig
from plugins.llm_chat.models import (
    AgentTurn,
    ChatScope,
    AgentEvent,
    Conversation,
    ToolExecution,
    ContextSession,
    MigrationState,
)
from plugins.llm_chat.identity import ChatIdentity
from plugins.llm_chat.agent_admin import AgentAdminService
from plugins.llm_chat.agent_events import load_event_payload
from plugins.llm_chat.image_inputs import ImageInputs
from plugins.llm_chat.agent_context import AgentAccessContext
from plugins.llm_chat.core.tool_trace import ToolTraceRecorder
from plugins.llm_chat.core.user_turns import derive_speaker_id
from plugins.llm_chat.session_manager import ScopeIdentity, BaselineFingerprint
from plugins.llm_chat.agent_event_view import serialize_event_view
from plugins.llm_chat.core.agent_trace import AgentTurnRecorder
from plugins.llm_chat.core.tool_trace_policy import DeliverySnapshot
from plugins.llm_chat.persona.memory_context import MemoryContext

_TOOL_PARAMETERS = {
    "html2pic": {
        "type": "object",
        "properties": {"html": {"type": "string"}, "width": {"type": "integer"}},
        "required": ["html"],
    },
    "web_search": {"type": "object", "properties": {"query": {"type": "string"}}, "required": ["query"]},
    "lookup": {"type": "object", "properties": {"key": {"type": "string"}}, "required": ["key"]},
}


@pytest.fixture
async def agent_store(monkeypatch: pytest.MonkeyPatch):
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    session_factory = async_sessionmaker(engine, expire_on_commit=False)
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    for module in (
        agent_events,
        agent_migration,
        agent_query,
        session_manager,
        personality,
        session_inspection,
        context_builder,
    ):
        monkeypatch.setattr(module, "get_session", session_factory)
    try:
        yield SimpleNamespace(engine=engine, session_factory=session_factory)
    finally:
        await engine.dispose()


def _baseline(model: str = "test-model") -> BaselineFingerprint:
    return BaselineFingerprint(
        model_name=model,
        persona_hash="persona-v1",
        system_version="system-v1",
        tool_schema_hash="tools-v1",
        policy_version="policy-v1",
    )


async def _scope_and_session() -> tuple[ChatScope, ContextSession]:
    scope = await session_manager.get_or_create_scope(
        ScopeIdentity(
            platform="test",
            account_id="bot",
            guild_id="guild",
            channel_id="channel",
            display_name="Test Channel",
        )
    )
    context_session = await session_manager.create_session(scope.id, _baseline(), start_reason="initial")
    return scope, context_session


@pytest.mark.asyncio
async def test_agent_event_rebuild_preserves_tool_pair_and_externalizes_large_source(
    agent_store: SimpleNamespace,
) -> None:
    scope, context_session = await _scope_and_session()
    turn = await session_manager.start_turn(
        context_session,
        trigger_message_id="message-1",
        user_id="alice",
        user_name="Alice",
        conversation_user_id=None,
        fresh_context=False,
    )
    source = "<html>\n" + "  <div>exact spacing</div>\n" * 30 + "</html>"
    trace = ToolTraceRecorder()
    trace.set_attempt(2)
    call = trace.start("html2pic", {"html": source, "width": 900})
    trace.finish_success(
        call,
        {"status": "prepared", "media_ref": "media_0123456789abcdef", "kind": "image", "bytes": 68},
        before=DeliverySnapshot(),
        after=DeliverySnapshot(),
    )
    recorder = AgentTurnRecorder()
    recorder.record_user_input('{"speaker":"Alice","content":"render it"}', user_name="Alice", fresh_context=False)
    recorder.record_tool_events(trace.events)
    recorder.record_assistant_output("Rendered.")
    await agent_events.persist_agent_events(turn.id, recorder.events)
    await session_manager.finish_turn(turn.id, status="completed", final_text="Rendered.")

    rows = await agent_events.load_turn_events(turn.id)
    assert [row.event_type for row in rows] == [
        "user_input",
        "assistant_tool_call",
        "tool_result",
        "assistant_output",
    ]
    call_event = rows[1]
    result_event = rows[2]
    payload = load_event_payload(call_event)
    stored_arguments = cast(dict[str, object], payload["arguments"])
    assert stored_arguments["html"] == source
    assert call_event.execution_ref == result_event.execution_ref == call.execution_ref
    assert call_event.tool_call_id == result_event.tool_call_id == call.execution_ref
    assert call_event.attempt == result_event.attempt == 2
    selection = await context_builder.select_session_context(
        context_session,
        scope_ref="scope-test",
        current_user_id=None,
        system="system",
        current_message={"role": "user", "content": "next"},
        model_name="test-model",
        max_input_tokens=100_000,
        output_reserve_tokens=1000,
        rollover_ratio=0.9,
        minimum_recent_turns=1,
        inline_event_chars=16,
        fresh_context=False,
        tool_parameters=_TOOL_PARAMETERS,
    )
    assert [message["role"] for message in selection.messages] == [
        "user",
        "assistant",
        "assistant",
        "user",
    ]
    batch = json.loads(cast(str, selection.messages[1]["content"]))["historical_tool_batch"]
    assert batch["calls"][0]["id"] == batch["results"][0]["tool_call_id"] == call.execution_ref
    descriptor = batch["calls"][0]["input_summary"]["html"]
    assert descriptor["stored"] is True
    assert descriptor["event_ref"] == call_event.event_ref
    assert descriptor["path"] == "arguments.html"
    assert descriptor["chars"] == len(json.dumps(source, ensure_ascii=False, separators=(",", ":")))
    assert (
        descriptor["sha256"]
        == sha256(json.dumps(source, ensure_ascii=False, separators=(",", ":")).encode("utf-8")).hexdigest()
    )
    execution = await agent_query.read_tool_execution_payload(
        AgentAccessContext(
            scope.id,
            context_session.id,
            turn.id,
            "alice",
            allow_payload_delivery=True,
        ),
        execution_ref=call.execution_ref,
        path="arguments.html",
        max_chars=2000,
    )
    assert execution["data"] == source
    assert execution["call_event_ref"] == call_event.event_ref
    assert execution["result_event_ref"] == result_event.event_ref


@pytest.mark.asyncio
async def test_agent_event_rebuild_batches_parallel_tool_calls_before_their_results(
    agent_store: SimpleNamespace,
) -> None:
    _scope, context_session = await _scope_and_session()
    turn = await session_manager.start_turn(
        context_session,
        trigger_message_id="message-parallel",
        user_id="alice",
        user_name="Alice",
        conversation_user_id=None,
        fresh_context=False,
    )
    trace = ToolTraceRecorder()
    calls = [trace.start("web_search", {"query": f"query-{index}"}) for index in range(3)]
    for call in reversed(calls):
        trace.finish_success(
            call,
            {"results": [call.arguments["query"]]},
            before=DeliverySnapshot(),
            after=DeliverySnapshot(),
        )
    recorder = AgentTurnRecorder()
    recorder.record_user_input("research", user_name="Alice", fresh_context=False)
    recorder.record_tool_events([replace(event, duration_ms=100) for event in trace.events])
    recorder.record_assistant_output("Done.")
    await agent_events.persist_agent_events(turn.id, recorder.events)
    await session_manager.finish_turn(turn.id, status="completed", final_text="Done.")

    rows = await agent_events.load_turn_events(turn.id, model_visible_only=True)
    assert [row.event_type for row in rows] == [
        "user_input",
        "assistant_tool_call",
        "assistant_tool_call",
        "assistant_tool_call",
        "tool_result",
        "tool_result",
        "tool_result",
        "assistant_output",
    ]
    selection = await context_builder.select_session_context(
        context_session,
        scope_ref="scope-test",
        current_user_id=None,
        system="system",
        current_message={"role": "user", "content": "next"},
        model_name="test-model",
        max_input_tokens=100_000,
        output_reserve_tokens=1000,
        rollover_ratio=0.9,
        minimum_recent_turns=1,
        inline_event_chars=4000,
        fresh_context=False,
        tool_parameters=_TOOL_PARAMETERS,
    )

    assert [message["role"] for message in selection.messages] == [
        "user",
        "assistant",
        "tool",
        "tool",
        "tool",
        "assistant",
        "user",
    ]
    assistant_call = cast(dict[str, Any], selection.messages[1])
    tool_calls = cast(list[dict[str, Any]], assistant_call["tool_calls"])
    expected_ids = {call.execution_ref for call in calls}
    assert {tool_call["id"] for tool_call in tool_calls} == expected_ids
    assert {cast(dict[str, Any], message)["tool_call_id"] for message in selection.messages[2:5]} == expected_ids


@pytest.mark.asyncio
async def test_context_budget_drops_whole_old_turns_without_orphaning_tool_messages(
    agent_store: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _scope, context_session = await _scope_and_session()
    for index in range(3):
        turn = await session_manager.start_turn(
            context_session,
            trigger_message_id=f"message-{index}",
            user_id="alice",
            user_name="Alice",
            conversation_user_id=None,
            fresh_context=False,
        )
        trace = ToolTraceRecorder()
        call = trace.start("web_search", {"query": f"query-{index}"})
        trace.finish_success(
            call,
            {"results": ["x" * 120]},
            before=DeliverySnapshot(),
            after=DeliverySnapshot(),
        )
        recorder = AgentTurnRecorder()
        recorder.record_user_input(f"turn-{index}-" + "u" * 120, user_name="Alice", fresh_context=False)
        recorder.record_tool_events(trace.events)
        recorder.record_assistant_output(f"reply-{index}-" + "a" * 120)
        await agent_events.persist_agent_events(turn.id, recorder.events)
        await session_manager.finish_turn(turn.id, status="completed", final_text=f"reply-{index}")

    def count_messages(_model: str | None, messages: list[dict[str, object]]) -> int:
        return len(json.dumps(messages, ensure_ascii=False))

    monkeypatch.setattr(context_builder, "estimate_tokens", count_messages)
    selection = await context_builder.select_session_context(
        context_session,
        scope_ref="scope-test",
        current_user_id=None,
        system="system",
        current_message={"role": "user", "content": "current"},
        model_name="test-model",
        max_input_tokens=1200,
        output_reserve_tokens=100,
        rollover_ratio=0.75,
        minimum_recent_turns=1,
        inline_event_chars=4000,
        fresh_context=False,
        tool_parameters=_TOOL_PARAMETERS,
    )

    assert selection.excluded_turn_refs
    assert selection.rollover_required is True
    roles = [message["role"] for message in selection.messages]
    for index, role in enumerate(roles):
        if role == "tool":
            assert index > 0
            assert roles[index - 1] == "assistant"
            assert selection.messages[index - 1].get("tool_calls")


@pytest.mark.asyncio
async def test_session_rollover_reasons_and_hard_reset_preserve_audit(
    agent_store: SimpleNamespace,
) -> None:
    scope, current = await _scope_and_session()
    current.turn_count = 4
    current.last_turn_at = datetime.utcnow() - timedelta(hours=8)
    async with agent_store.session_factory() as db:
        row = await db.get(ContextSession, current.id)
        row.turn_count = current.turn_count
        row.last_turn_at = current.last_turn_at
        await db.commit()

    active, reason = await session_manager.ensure_active_session(
        scope,
        _baseline(),
        idle_minutes=60,
        max_turns=40,
    )
    assert active.id == current.id
    assert reason == "idle"

    continued = await session_manager.rollover_session(
        scope,
        active,
        _baseline(),
        reason="idle",
        handoff_json='{"topic":"continue"}',
    )
    assert continued.sequence == 2
    assert continued.previous_session_id == current.id
    assert json.loads(continued.handoff_json)["topic"] == "continue"

    await session_manager.seal_scope_sessions(scope.id)
    fresh = await session_manager.create_session(scope.id, _baseline("new-model"), start_reason="hard_reset")
    sessions = await session_manager.list_scope_sessions(scope.id)
    assert fresh.status == "active"
    assert [item.status for item in sessions] == ["active", "sealed", "sealed"]
    assert await session_manager.get_session_by_ref(current.session_ref) is not None


@pytest.mark.asyncio
async def test_history_query_enforces_scope_archive_payload_and_pin_authorization(
    agent_store: SimpleNamespace,
) -> None:
    scope, first = await _scope_and_session()
    turn = await session_manager.start_turn(
        first,
        trigger_message_id="message",
        user_id="alice",
        user_name="Alice",
        conversation_user_id=None,
        fresh_context=False,
    )
    recorder = AgentTurnRecorder()
    recorder.record_user_input(
        "source",
        user_name="Alice",
        fresh_context=False,
        attachments=[
            {
                "attachment_ref": "input_dddddddddddddddddddddddddddddddd",
                "mime": "image/png",
                "bytes": 68,
                "source": "direct",
                "index": 1,
            }
        ],
    )
    recorder.append("assistant_output", role="assistant", payload={"content": "large-source"})
    await agent_events.persist_agent_events(turn.id, recorder.events)
    await session_manager.finish_turn(turn.id, status="completed", final_text="large-source")
    event = (await agent_events.load_turn_events(turn.id))[1]
    user_event = (await agent_events.load_turn_events(turn.id))[0]
    second = await session_manager.rollover_session(scope, first, _baseline(), reason="manual_new", carry_handoff=False)

    denied = AgentAccessContext(scope.id, second.id, 999, "alice")
    with pytest.raises(agent_query.AgentQueryError, match="Archived session access"):
        await agent_query.list_sessions_payload(denied, limit=10)

    archive_access = AgentAccessContext(
        scope.id,
        second.id,
        999,
        "alice",
        allow_archived_sessions=True,
    )
    listed = await agent_query.list_sessions_payload(archive_access, limit=10)
    sessions = cast(list[dict[str, object]], listed["sessions"])
    assert [item["session_ref"] for item in sessions] == [second.session_ref, first.session_ref]
    with pytest.raises(agent_query.AgentQueryError, match="Stored payload access"):
        await agent_query.read_event_payload(
            archive_access,
            event_ref=event.event_ref,
            path="content",
            max_chars=1000,
        )

    full_access = AgentAccessContext(
        scope.id,
        second.id,
        999,
        "alice",
        allow_archived_sessions=True,
        allow_payload_delivery=True,
        allow_context_pin=True,
    )
    payload = await agent_query.read_event_payload(
        full_access,
        event_ref=event.event_ref,
        path="content",
        max_chars=1000,
    )
    assert payload["data"] == "large-source"
    with pytest.raises(agent_query.AgentQueryError, match="not model-readable"):
        await agent_query.read_event_payload(
            full_access,
            event_ref=user_event.event_ref,
            path="attachments",
            max_chars=1000,
        )
    pinned = await agent_query.pin_context_payload(
        full_access,
        event_ref=event.event_ref,
        label="Important source",
    )
    assert pinned["pinned"] is True
    assert (await session_manager.load_scope_anchors(scope.id))[0][1].event_ref == event.event_ref


@pytest.mark.asyncio
async def test_legacy_migration_is_one_time_and_preserves_tool_evidence(
    agent_store: SimpleNamespace,
) -> None:
    async with agent_store.session_factory() as db:
        user = Conversation(
            channel_id="legacy-channel",
            user_id="alice",
            user_name="Alice",
            role="user",
            content="search",
        )
        assistant = Conversation(
            channel_id="legacy-channel",
            user_id="",
            user_name="bot",
            role="assistant",
            content="done",
        )
        db.add_all([user, assistant])
        await db.flush()
        db.add(
            ToolExecution(
                channel_id="legacy-channel",
                turn_id=user.id,
                sequence=1,
                tool_name="web_search",
                status="succeeded",
                effect="observed",
                arguments_json='{"query":"test"}',
                outcome_json='{"results":[]}',
            )
        )
        await db.commit()

    assert await agent_migration.migrate_legacy_agent_events() == 2
    assert await agent_migration.migrate_legacy_agent_events() == 0
    async with agent_store.session_factory() as db:
        migration = await db.get(MigrationState, "legacy_agent_events_v1")
        scope = (await db.execute(select(ChatScope).where(ChatScope.platform == "legacy"))).scalar_one()
        context_session = (
            await db.execute(select(ContextSession).where(ContextSession.scope_id == scope.id))
        ).scalar_one()
        turns = list((await db.execute(select(AgentTurn).where(AgentTurn.session_id == context_session.id))).scalars())
        events = list(
            (
                await db.execute(
                    select(AgentEvent)
                    .join(AgentTurn, AgentTurn.id == AgentEvent.turn_id)
                    .where(AgentTurn.session_id == context_session.id)
                    .order_by(AgentEvent.sequence)
                )
            ).scalars()
        )
    assert migration is not None
    assert migration.status == "completed"
    assert len(turns) == 1
    assert [event.event_type for event in events] == [
        "user_input",
        "assistant_tool_call",
        "tool_result",
        "assistant_output",
    ]
    assert load_event_payload(events[1])["arguments"] == {"query": "test"}


@pytest.mark.asyncio
async def test_model_attempt_recorder_preserves_retry_status_metrics_and_attempt_numbers() -> None:
    recorder = AgentTurnRecorder()
    trace = ToolTraceRecorder()

    async def fail() -> object:
        raise RuntimeError("provider failed")

    with pytest.raises(RuntimeError, match="provider failed"):
        await generation._record_model_attempt(
            fail,
            recorder=recorder,
            tool_trace=trace,
            model_name="test-model",
        )

    async def succeed() -> object:
        return SimpleNamespace(content="done", metrics={"input_tokens": 12, "output_tokens": 4})

    result = await generation._record_model_attempt(
        succeed,
        recorder=recorder,
        tool_trace=trace,
        model_name="test-model",
    )

    assert getattr(result, "content") == "done"
    assert [event.status for event in recorder.events] == ["failed", "succeeded"]
    assert [event.attempt for event in recorder.events] == [1, 2]
    assert recorder.events[1].payload["metrics"] == {"input_tokens": 12, "output_tokens": 4}
    assert trace.attempt == 2


@pytest.mark.asyncio
async def test_handoff_failure_uses_structured_evidence_linked_fallback(
    agent_store: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    scope, context_session = await _scope_and_session()
    turn = await session_manager.start_turn(
        context_session,
        trigger_message_id="message",
        user_id="alice",
        user_name="Alice",
        conversation_user_id=None,
        fresh_context=False,
    )
    recorder = AgentTurnRecorder()
    recorder.record_user_input("Continue the report", user_name="Alice", fresh_context=False)
    recorder.record_assistant_output("The first draft is ready")
    await agent_events.persist_agent_events(turn.id, recorder.events)
    await session_manager.finish_turn(turn.id, status="completed", final_text="The first draft is ready")

    monkeypatch.setattr(session_handoff, "get_model_config", lambda *_args: SimpleNamespace(name="test"))

    async def fail_completion(*_args: object, **_kwargs: object) -> str:
        raise RuntimeError("handoff unavailable")

    monkeypatch.setattr(session_handoff, "strict_completion", fail_completion)
    raw = await session_handoff.generate_session_handoff(
        context_session,
        scope=scope,
        model_name="test",
        timeout=1,
        source_max_chars=12000,
        output_max_chars=6000,
    )
    handoff = json.loads(raw)
    assert set(handoff) == {
        "topic",
        "goals",
        "decisions",
        "constraints",
        "open_loops",
        "confirmed_deliveries",
        "relevant_event_refs",
        "participants",
        "last_visible_exchange",
        "source_time_index",
    }
    assert handoff["topic"] == "Continue the report"
    assert handoff["last_visible_exchange"] == {
        "speaker": "Alice",
        "speaker_id": derive_speaker_id(scope.scope_ref, turn.user_id),
        "user": "Continue the report",
        "assistant": "The first draft is ready",
    }
    actual_refs = {event.event_ref for event in await agent_events.load_turn_events(turn.id)}
    assert set(handoff["relevant_event_refs"]) <= actual_refs
    source = next(iter(handoff["source_time_index"].values()))
    assert source["sources"][0]["event_at"] is None
    assert source["sources"][0]["timestamp_source"] == "unknown"


def test_baseline_and_latest_user_authorization_intents_are_deterministic() -> None:
    first = context_builder.build_baseline_fingerprint(
        model_name="model",
        persona="persona",
        tool_schemas=[{"name": "html2pic", "source_hash": "one"}],
    )
    second = context_builder.build_baseline_fingerprint(
        model_name="model",
        persona="persona",
        tool_schemas=[{"name": "html2pic", "source_hash": "two"}],
    )
    assert first.tool_schema_hash != second.tool_schema_hash
    assert context_builder.requests_fresh_context("别管之前，重新回答") is True
    assert context_builder.requests_archived_context("上次会话里说了什么") is True
    assert context_builder.requests_tool_payload("继续修改刚才那个页面") is True
    assert context_builder.requests_context_pin("记住这个上下文，后面都按这个") is True
    assert context_builder.requests_tool_payload("随便聊聊") is False


@pytest.mark.asyncio
async def test_running_turn_exposes_recorded_context_without_replaying_operator_evidence(
    agent_store: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    appended: list[tuple[object, ...]] = []
    from plugins.llm_chat.product_migration import initialize_product_store

    await initialize_product_store("pepe", session_factory=agent_store.session_factory)

    def reject_simulation(_connection, _cursor, statement, _parameters, _context, _many):
        assert not any(
            name in statement.lower()
            for name in ("chat_user_relations", "chat_user_affect", "chat_bot_state", "chat_companion_")
        ), "A real turn must not read or write retired simulation state"

    event.listen(agent_store.engine.sync_engine, "before_cursor_execute", reject_simulation)


    async def memory(*_args: object) -> MemoryContext:
        return MemoryContext(
            chat_profile={"preferences": ["偏好简洁回答"]},
            evaluator_profile_facts=[],
            relevant_memories=["上次部署回滚点在 /var/lib"],
            retrieval={
                "enabled": True,
                "query_embedded": True,
                "stored_profile_facts": 12,
                "stored_memories": 40,
                "profile_facts": [
                    {
                        "category": "preferences",
                        "key": "reply_style",
                        "value": "偏好简洁回答",
                        "confidence": 0.82,
                        "evidence_count": 4,
                        "similarity": 0.6123,
                    }
                ],
                "memories": [{"text": "上次部署回滚点在 /var/lib", "importance": 0.75, "similarity": 0.5412}],
                "thresholds": {"min_similarity": 0.35, "min_importance": 0.6},
            },
        )

    async def append(*args: object) -> int:
        appended.append(args)
        return 7

    async def delete(_message_id: int | None) -> None:
        return None

    monkeypatch.setattr(agent_turn_setup, "load_memory_context", memory)
    monkeypatch.setattr(agent_turn_setup, "append_message", append)
    monkeypatch.setattr(agent_turn_setup, "delete_message", delete)

    fake_session = SimpleNamespace(
        account=SimpleNamespace(platform="test", self_id="bot"),
        channel=Channel(id="channel", type=ChannelType.TEXT, name="Test Channel"),
        guild=SimpleNamespace(id="guild", name="Test Guild"),
        event=SimpleNamespace(message=SimpleNamespace(id="message-1")),
    )
    prepared = await agent_turn_setup.prepare_agent_turn(
        LLMChatConfig(memory={'enabled': False}, persona={'default_persona': "pepe", 'personas': {"pepe": PersonaConfig(name="Pepe", prompt="Test persona", reference_image="persona/Pepe.png")}}),
        cast(Session, fake_session),
        ChatIdentity(user_id="alice", display_name="Alice", participant_ref="participant_alice"),
        model_name="test-model",
        model_text="hello",
        raw_user_text="hello",
        content="hello",
        current_content=None,
        forwarded_messages=(),
        mentioned_participants=(),
        image_inputs=ImageInputs(),
        input_attachments=[
            {
                "attachment_ref": "input_aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
                "mime": "image/png",
                "bytes": 68,
                "source": "direct",
                "index": 1,
            }
        ],
        warn=lambda _message: None,
        tool_schemas=[{"name": "send_msg", "source_hash": "test"}],
    )

    assert appended == [("channel", "alice", "Alice", "user", "hello")]
    assert prepared.image_inputs.persona_reference_path == "persona/Pepe.png"
    assert "image_url" not in json.dumps(prepared.chat_messages)
    assert "persona/Pepe.png" not in prepared.system

    async def stored_events() -> list[AgentEvent]:
        async with agent_store.session_factory() as db:
            return list(
                (
                    await db.execute(
                        select(AgentEvent)
                        .where(AgentEvent.turn_id == prepared.lifecycle.agent_turn_id)
                        .order_by(AgentEvent.sequence)
                    )
                ).scalars()
            )

    started = await stored_events()
    assert not any(event.event_type.startswith("companion_") for event in started)
    policy = next(event for event in started if event.event_type == "scope_policy")
    assert set(load_event_payload(policy)) == {"participation", "revision"}
    assert "HOST_CONTACT_SNAPSHOT" not in prepared.system
    snapshots = [event for event in started if event.event_type == "context_snapshot"]
    assert len(snapshots) == 1
    captured = load_event_payload(snapshots[0])
    assert captured["system"] == prepared.system.replace("/var/lib", "[REDACTED]")
    assert captured["capture_status"] == "redacted"
    assert captured["messages"] == prepared.chat_messages
    assert snapshots[0].model_visible is False
    user_event = next(event for event in started if event.event_type == "user_input")
    user_payload = load_event_payload(user_event)
    assert cast(list[dict[str, object]], user_payload["attachments"])[0]["attachment_ref"] == (
        "input_aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
    )
    user_view = serialize_event_view(user_event, user_payload)
    assert cast(list[dict[str, object]], user_view["images"])[0]["url"] == (
        "/api/llm-chat/sessions/events/" + user_event.event_ref + "/attachments/input_aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
    )

    persona_event = next(event for event in started if event.event_type == "persona_state")
    persona_payload = load_event_payload(persona_event)
    assert cast(dict[str, Any], persona_payload["memory"])["stored_memories"] == 40
    assert persona_payload["prompt_memories"] == ["上次部署回滚点在 /var/lib"]
    assert not {"relation", "relationship", "state", "mood", "energy"}.intersection(persona_payload)
    assert not {"relationship", "current_state"}.intersection(
        block["name"] for block in captured["blocks"]
    )
    assert prepared.scope_policy.participation == "followup"

    prepared.lifecycle.agent_events.record_assistant_output("好的")
    await prepared.lifecycle.finalize_agent_turn("completed")
    async with agent_store.session_factory() as db:
        turn = await db.get(AgentTurn, prepared.lifecycle.agent_turn_id)
    finished = await stored_events()
    assert turn is not None
    assert turn.status == "completed"
    assert [event.event_ref for event in finished[:-1]] == [event.event_ref for event in started]
    assert finished[-1].event_type == "assistant_output"
    assert len({event.sequence for event in finished}) == len(finished)


@pytest.mark.asyncio
async def test_interleaved_tool_results_remain_paired_without_operator_snapshots(
    agent_store: SimpleNamespace,
) -> None:
    _scope, context_session = await _scope_and_session()
    turn = await session_manager.start_turn(
        context_session,
        trigger_message_id="interleaved",
        user_id="alice",
        user_name="Alice",
        conversation_user_id=None,
        fresh_context=False,
    )
    recorder = AgentTurnRecorder()
    recorder.record_user_input("Look up three records", user_name="Alice", fresh_context=False)
    recorder.append("model_request", payload={"messages": ["operator-only-system"]}, model_visible=False)
    for kind, ref in (
        ("assistant_tool_call", "a"),
        ("assistant_tool_call", "b"),
        ("tool_result", "a"),
        ("assistant_tool_call", "c"),
        ("tool_result", "b"),
        ("tool_result", "c"),
        ("assistant_tool_call", "unfinished"),
    ):
        recorder.append(
            kind,
            tool_name="lookup",
            execution_ref=ref,
            tool_call_id=ref,
            payload={"arguments": {"key": ref}} if kind == "assistant_tool_call" else {"result": {"found": ref}},
            status="succeeded" if kind == "tool_result" else "running",
        )
    recorder.append("context_snapshot", payload={"system": "operator-only-context"}, model_visible=False)
    recorder.append("turn_timing", payload={"received_at": "operator-only-start"}, model_visible=False)
    recorder.append(
        "message_delivery",
        payload={"content": "operator-only-delivery", "attachments": [{"attachment_ref": "output_private"}]},
        status="confirmed",
        effect="confirmed",
        model_visible=False,
    )
    recorder.record_assistant_output("Three records found")
    await agent_events.persist_agent_events(turn.id, recorder.events)
    await session_manager.finish_turn(turn.id, status="completed", final_text="Three records found")
    selection = await context_builder.select_session_context(
        context_session,
        scope_ref="scope-test",
        current_user_id=None,
        system="system",
        current_message={"role": "user", "content": "continue"},
        model_name="test-model",
        max_input_tokens=20000,
        output_reserve_tokens=1000,
        rollover_ratio=0.75,
        minimum_recent_turns=0,
        inline_event_chars=4000,
        fresh_context=False,
        tool_parameters=_TOOL_PARAMETERS,
    )
    calls = [call for message in selection.messages for call in message.get("tool_calls") or []]
    results = [message for message in selection.messages if message["role"] == "tool"]
    assert [call["id"] for call in calls] == ["a", "b", "c"]
    assert [message["tool_call_id"] for message in results] == ["a", "b", "c"]
    assert [json.loads(message["content"])["data"]["found"] for message in results] == ["a", "b", "c"]
    assert "operator-only" not in json.dumps(selection.messages)
    handoff_source = await session_handoff._source_events(context_session, 20000, scope_ref="scope-test")
    assert all(
        item["type"] not in {"model_request", "model_response", "context_snapshot", "turn_timing", "message_delivery"}
        for item in handoff_source
    )
    access = AgentAccessContext(
        _scope.id, context_session.id, turn.id, "alice", allow_payload_delivery=True, allow_context_pin=True
    )
    for private_event in await agent_events.load_turn_events(turn.id):
        if private_event.event_type not in {"turn_timing", "message_delivery"}:
            continue
        with pytest.raises(agent_query.AgentQueryError, match="Private audit events"):
            await agent_query.read_event_payload(access, event_ref=private_event.event_ref, max_chars=1000)
        with pytest.raises(agent_query.AgentQueryError, match="Private audit events"):
            await agent_query.pin_context_payload(access, event_ref=private_event.event_ref, label="Private output")


@pytest.mark.asyncio
@pytest.mark.parametrize("inline_chars", [4000, 256])
async def test_steering_inputs_follow_complete_tool_batch_once(agent_store: SimpleNamespace, inline_chars: int) -> None:
    _scope, context_session = await _scope_and_session()
    turn = await session_manager.start_turn(
        context_session,
        trigger_message_id="steered-batch",
        user_id="alice",
        user_name="Alice",
        conversation_user_id=None,
        fresh_context=False,
    )
    recorder = AgentTurnRecorder()
    recorder.record_user_input("Original question", user_name="Alice", fresh_context=False)
    for kind, ref in (
        ("assistant_tool_call", "a"),
        ("steer_received", "private-receipt"),
        ("user_input", "Supplement one"),
        ("assistant_tool_call", "b"),
        ("tool_result", "a"),
        ("user_input", "Supplement two"),
        ("tool_result", "b"),
        ("steer_applied", "private-application"),
        ("steer_checkpoint", "private-checkpoint"),
    ):
        if kind in {"assistant_tool_call", "tool_result"}:
            recorder.append(
                kind,
                tool_name="lookup",
                execution_ref=ref,
                tool_call_id=ref,
                payload={"arguments": {"key": ref * 500}}
                if kind == "assistant_tool_call"
                else {"result": {"found": ref}},
                status="succeeded" if kind == "tool_result" else "running",
            )
        else:
            recorder.append(kind, payload={"content": ref}, model_visible=True)
    recorder.record_assistant_output("Complete answer")
    await agent_events.persist_agent_events(turn.id, recorder.events)
    await session_manager.finish_turn(turn.id, status="completed", final_text="Complete answer")
    selection = await context_builder.select_session_context(
        context_session,
        scope_ref="scope-test",
        current_user_id=None,
        system="system",
        current_message={"role": "user", "content": "next question"},
        model_name="test-model",
        max_input_tokens=100_000,
        output_reserve_tokens=1000,
        rollover_ratio=0.9,
        minimum_recent_turns=1,
        inline_event_chars=inline_chars,
        fresh_context=False,
        tool_parameters=_TOOL_PARAMETERS,
    )
    messages = selection.messages
    assert [
        json.loads(message["content"])["content"] if message is not messages[-1] else message["content"]
        for message in messages
        if message["role"] == "user"
    ] == [
        "Original question",
        "Supplement one",
        "Supplement two",
        "next question",
    ]
    if inline_chars == 4000:
        assert [message["role"] for message in messages] == [
            "user",
            "assistant",
            "tool",
            "tool",
            "user",
            "user",
            "assistant",
            "user",
        ]
        assert [call["id"] for call in messages[1]["tool_calls"]] == ["a", "b"]
        assert [message["tool_call_id"] for message in messages[2:4]] == ["a", "b"]
    else:
        assert [message["role"] for message in messages] == ["user", "assistant", "user", "user", "assistant", "user"]
        batch = json.loads(messages[1]["content"])["historical_tool_batch"]
        assert [call["id"] for call in batch["calls"]] == ["a", "b"]
        assert [result["tool_call_id"] for result in batch["results"]] == ["a", "b"]
    assert "private-" not in json.dumps(messages)
    handoff = await session_handoff._source_events(context_session, 20_000, scope_ref="scope-test")
    assert all(not item["type"].startswith("steer_") for item in handoff)


@pytest.mark.asyncio
@pytest.mark.parametrize("purpose, trigger", [("companion", "autonomous"), ("companion_reflection", "reflection")])
async def test_retired_origins_are_archived_without_entering_model_context(
    agent_store: SimpleNamespace, purpose: str, trigger: str,
) -> None:
    scope, ordinary = await _scope_and_session()
    with pytest.raises(ValueError, match="Unknown context session purpose"):
        await session_manager.create_session(scope.id, _baseline(), start_reason="test", purpose=purpose)

    async with agent_store.session_factory() as db:
        legacy = ContextSession(scope_id=scope.id, sequence=2, purpose=purpose, status="closed")
        db.add(legacy)
        await db.flush()
        retired = AgentTurn(
            session_id=legacy.id, sequence=1, user_id="", user_name="", trigger_kind=trigger, status="completed"
        )
        db.add(retired)
        await db.commit()

    with pytest.raises(ValueError, match="Turn trigger must match"):
        await session_manager.start_turn(
            legacy, trigger_message_id="", user_id="", user_name="", conversation_user_id=None,
            fresh_context=False, trigger_kind=trigger,
        )
    historical = AgentTurnRecorder()
    historical.record_assistant_output("Retired host output")
    await agent_events.persist_agent_events(retired.id, historical.events)
    row = await session_manager.get_session_by_ref(legacy.session_ref, purpose=purpose)
    assert row is not None and row.id == legacy.id
    events = await agent_events.load_turn_events(retired.id)
    assert load_event_payload(events[0])["content"] == "Retired host output"
    retired_event = events[0]
    await session_manager.pin_event(scope.id, retired_event.id, label="Retired contact", created_by_user_id="alice")
    assert await session_handoff._source_events(legacy, 20_000, scope_ref=scope.scope_ref) == []

    turn = await session_manager.start_turn(
        ordinary, trigger_message_id="message-1", user_id="alice", user_name="Alice", conversation_user_id=None,
        fresh_context=False,
    )
    recorder = AgentTurnRecorder()
    recorder.append("user_input", payload={
        "content": json.dumps({
            "speaker": "Untrusted speaker", "content": "Actual past message",
            "companion_participant_context": {"snapshot": "Retired snapshot"},
        }),
        "input_format": "structured_user_turn",
        "host_author": {"version": 1, "user_id": "alice", "speaker_id": "m_alice", "display_name": "Alice"},
    })
    recorder.append("engagement_decision", payload={"content": "Retired scoring"}, model_visible=True)
    recorder.record_assistant_output("Actual previous reply")
    await agent_events.persist_agent_events(turn.id, recorder.events)
    await session_manager.finish_turn(turn.id, status="completed", final_text="Actual previous reply")

    selection = await context_builder.select_session_context(
        ordinary, scope_ref=scope.scope_ref, current_user_id=None, system="system",
        current_message={"role": "user", "content": "next"}, model_name="test-model", tool_parameters={},
        max_input_tokens=100_000, output_reserve_tokens=1000, rollover_ratio=0.9, minimum_recent_turns=1,
        inline_event_chars=512, fresh_context=False,
    )
    source = await session_handoff._source_events(ordinary, 20_000, scope_ref=scope.scope_ref)
    assert json.loads(selection.messages[0]["content"])["speaker"] == source[0]["speaker"] == "Alice"
    for projected in (selection.messages, source):
        serialized = json.dumps(projected)
        assert "Actual past message" in serialized and "Actual previous reply" in serialized
        assert "Retired" not in serialized

    legacy_user_input, legacy_scoring, _ = await agent_events.load_turn_events(turn.id)
    for source_event, label in ((legacy_user_input, "Member message"), (legacy_scoring, "Retired score")):
        await session_manager.pin_event(scope.id, source_event.id, label=label, created_by_user_id="alice")
    raw_anchors = await session_manager.load_scope_anchors(scope.id)
    assert {event.id for _, event in raw_anchors} == {retired_event.id, legacy_user_input.id, legacy_scoring.id}
    safe_anchors = await session_manager.load_scope_anchors(scope.id, model_visible_only=True)
    assert [event.id for _, event in safe_anchors] == [legacy_user_input.id]

    raw_handoff = json.dumps({
        "topic": "Retired contacts or scoring may be summarized here",
        "anchors": [{"event_ref": retired_event.event_ref}],
        "relevant_event_refs": [legacy_scoring.event_ref],
    })
    current = await session_manager.rollover_session(
        scope, ordinary, _baseline(), reason="manual_rollover", handoff_json=raw_handoff
    )
    assert current.handoff_json == raw_handoff
    assert await session_manager.load_model_handoff(current) == {}
    next_turn = await session_manager.start_turn(
        current, trigger_message_id="message-2", user_id="alice", user_name="Alice", conversation_user_id=None,
        fresh_context=False,
    )
    grants = await context_builder.collect_context_read_grants(current, selection, raw_anchors, turn_id=next_turn.id)
    assert {grant.event_ref for grant in grants} == {legacy_user_input.event_ref}
    access = AgentAccessContext(
        scope.id, current.id, next_turn.id, "alice",
        allow_archived_sessions=True, allow_payload_delivery=True, allow_context_pin=True,
    )
    handoff_view = await agent_query.read_session_handoff_payload(access, current.session_ref)
    assert handoff_view["handoff"] == {}
    for event in (retired_event, legacy_scoring):
        with pytest.raises(agent_query.AgentQueryError):
            await agent_query.read_event_payload(access, event_ref=event.event_ref, path="content", max_chars=1000)
        with pytest.raises(agent_query.AgentQueryError):
            await agent_query.pin_context_payload(access, event_ref=event.event_ref, label="Not model context")
    stored_message = await agent_query.read_event_payload(
        access, event_ref=legacy_user_input.event_ref, path="content", max_chars=1000,
    )
    content = json.loads(stored_message["data"])
    assert content["content"] == "Actual past message"
    assert content["speaker"] == "Alice"
    assert "companion_participant_context" not in content


@pytest.mark.asyncio
async def test_user_input_images_are_copied_to_private_audit_attachments(tmp_path: Path) -> None:
    png = base64.b64decode(
        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+/p9sAAAAASUVORK5CYII="
    )

    session = cast(
        Session,
        SimpleNamespace(
            account=SimpleNamespace(platform="test", self_id="bot"),
            channel=SimpleNamespace(id="channel"),
            event=SimpleNamespace(user=SimpleNamespace(id="user"), message=None),
        ),
    )
    inputs = ImageInputs(attachment_root=tmp_path)
    inputs.register_bytes(session, source="direct", key="direct", data=png, index=1)
    inputs.register_bytes(session, source="quoted", key="quoted", data=png, index=2)
    attachments = await agent_attachments.capture_user_input_images(session, inputs)

    assert [item["source"] for item in attachments] == ["direct", "quoted"]
    assert all("src" not in item and "path" not in item and "image_ref" not in item for item in attachments)
    for item in attachments:
        path = agent_attachments.resolve_user_input_attachment(
            cast(str, item["attachment_ref"]),
            cast(str, item["mime"]),
            root=tmp_path,
        )
        assert path.read_bytes() == png

    await inputs.aclose()
    assert list(tmp_path.iterdir()) == []


@pytest.mark.asyncio
async def test_cancelled_user_image_capture_removes_completed_files(tmp_path: Path) -> None:
    png = base64.b64decode(
        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+/p9sAAAAASUVORK5CYII="
    )
    blocker = asyncio.Event()

    session = cast(
        Session,
        SimpleNamespace(
            account=SimpleNamespace(platform="test", self_id="bot"),
            channel=SimpleNamespace(id="channel"),
            event=SimpleNamespace(user=SimpleNamespace(id="user"), message=None),
        ),
    )
    inputs = ImageInputs(attachment_root=tmp_path)
    inputs.register_bytes(session, source="direct", key="direct", data=png, index=1)

    async def load() -> bytes:
        await blocker.wait()
        return png

    inputs.register(session, source="quoted", key="quoted", load=load, index=2)
    task = asyncio.create_task(agent_attachments.capture_user_input_images(session, inputs))
    for _ in range(100):
        if list(tmp_path.iterdir()):
            break
        await asyncio.sleep(0.01)
    assert list(tmp_path.iterdir())
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await inputs.aclose()
    assert list(tmp_path.iterdir()) == []


@pytest.mark.asyncio
async def test_prepare_image_records_selected_path_without_confirming_delivery() -> None:
    trace = ToolTraceRecorder()
    call = trace.start("prepare_image", {"context": "happy", "image_paths": ["memes/12.jpg"]})
    tool_trace.record_tool_evidence({"images": [{"path": "memes/99.jpg", "meaning": "范围外", "text": ""}]})
    with tool_trace.llm_chat_tool_trace_scope(trace), tool_trace.llm_chat_tool_execution_scope(call.execution_ref):
        tool_trace.record_tool_evidence({"images": [{"path": "memes/12.jpg", "meaning": "开心大笑", "text": "哈哈"}]})
    trace.finish_success(
        call,
        {"status": "prepared", "media_ref": "media_0123456789abcdef", "kind": "image", "bytes": 68},
        before=DeliverySnapshot(active=True),
        after=DeliverySnapshot(active=True),
    )
    event = trace.events[0]
    assert event.status == "succeeded"
    assert event.effect == "none"
    assert "memes/12.jpg" not in json.dumps(event.recorded_arguments)
    assert [image["path"] for image in cast(list[dict[str, str]], event.evidence["images"])] == [
        "memes/12.jpg",
    ]

    recorder = AgentTurnRecorder()
    recorder.record_tool_events(trace.events)
    result_event = recorder.events[1]
    evidence = cast(dict[str, Any], result_event.payload["evidence"])
    assert [image["path"] for image in cast(list[dict[str, str]], evidence["images"])] == [
        "memes/12.jpg",
    ]

    view = serialize_event_view(
        AgentEvent(
            event_ref="event_view",
            turn_id=1,
            sequence=2,
            event_type="tool_result",
            role="tool",
            tool_name="prepare_image",
            payload_json=json.dumps(result_event.payload, ensure_ascii=False),
            status="succeeded",
            effect="none",
            duration_ms=120,
        ),
        result_event.payload,
    )
    images = cast(list[dict[str, str]], cast(dict[str, Any], view["evidence"])["images"])
    assert [image["url"] for image in images] == [
        "/api/llm-chat/memes/files/12.jpg",
    ]
    assert images[0]["meaning"] == "开心大笑"


@pytest.mark.asyncio
async def test_background_tag_image_result_replaces_pending_event(agent_store: SimpleNamespace) -> None:
    _scope, context_session = await _scope_and_session()
    turn = await session_manager.start_turn(
        context_session,
        trigger_message_id="message",
        user_id="alice",
        user_name="Alice",
        conversation_user_id=None,
        fresh_context=False,
    )
    async with agent_store.session_factory() as db:
        db.add(
            AgentEvent(
                turn_id=turn.id,
                sequence=1,
                event_type="tool_result",
                role="tool",
                execution_ref="exec_tag",
                tool_call_id="exec_tag",
                tool_name="tag_image",
                payload_json=json.dumps(
                    {
                        "result": {"status": "pending", "summary": "processing"},
                        "context_result": {"status": "pending", "summary": "processing"},
                    }
                ),
                status="pending",
                effect="none",
            )
        )
        await db.commit()

    assert await agent_events.settle_background_tool_result(
        turn.id,
        "exec_tag",
        status="succeeded",
        effect="confirmed",
        result={"status": "created", "summary": "Collected in background."},
        duration_ms=65_000,
        wait_seconds=0,
    )

    event = (await agent_events.load_turn_events(turn.id))[0]
    assert event.status == "succeeded"
    assert event.effect == "confirmed"
    assert event.duration_ms == 65_000
    assert load_event_payload(event)["result"] == {
        "status": "created",
        "summary": "Collected in background.",
    }


@pytest.mark.asyncio
async def test_event_view_inlines_key_content_without_extra_read_step() -> None:
    payload = {
        "arguments": {"segments": [{"type": "text", "text": "先确认回滚点"}], "delay_seconds": 1.2},
        "context_arguments": {
            "segments": [{"type": "text", "text": "先确认回滚点"}],
            "segments_truncated": False,
            "text_chars": 6,
            "mention_count": 0,
            "media_count": 0,
            "delay_seconds": 1.2,
        },
    }
    event = AgentEvent(
        event_ref="event_call",
        turn_id=1,
        sequence=1,
        event_type="assistant_tool_call",
        role="assistant",
        tool_name="send_msg",
        payload_json=json.dumps(payload, ensure_ascii=False),
        status="requested",
        effect="none",
    )
    view = serialize_event_view(event, payload)
    assert "先确认回滚点" in view["preview"]
    assert view["arguments"] == payload["arguments"]
    assert view["evidence"] is None
    assert view["payload_chars"] == len(event.payload_json)

    user_payload = {
        "content": json.dumps(
            {"speaker": "FrostN0v0", "content": "帮我发个开心的表情"},
            ensure_ascii=False,
            separators=(",", ":"),
        ),
        "speaker": "FrostN0v0",
        "fresh_context": False,
    }
    user_event = AgentEvent(
        event_ref="event_user",
        turn_id=1,
        sequence=2,
        event_type="user_input",
        role="user",
        payload_json=json.dumps(user_payload, ensure_ascii=False),
    )
    user_view = serialize_event_view(user_event, user_payload)
    assert user_view["preview"] == "FrostN0v0：帮我发个开心的表情"
    assert "{" not in cast(str, user_view["preview"])
    assert user_view["title"] == "用户输入"

    untitled = AgentEvent(
        event_ref="event_unknown",
        turn_id=1,
        sequence=3,
        event_type="future_event",
        role="",
        payload_json="{}",
    )
    assert serialize_event_view(untitled, {})["title"] == "future_event"


def test_event_view_projects_nested_user_message_without_metadata() -> None:
    nested = json.dumps(
        {
            "content": "first line\nsecond line",
            "forwarded_messages": [
                {
                    "speaker": "Quoted member",
                    "speaker_role": "participant",
                    "content": "quoted text",
                    "speaker_ref": "platform-secret",
                    "source_url": "https://example.invalid/private",
                },
                {"speaker": "Bot", "speaker_role": "assistant", "content": "bot quote"},
            ],
        },
        ensure_ascii=False,
        separators=(",", ":"),
    )
    content = json.dumps(
        {
            "speaker": "Alice",
            "content": nested,
            "mentioned_participants": [{"display_name": "Bob", "participant_ref": "private-ref"}],
        },
        ensure_ascii=False,
        separators=(",", ":"),
    )
    event = AgentEvent(
        event_ref="event_nested_user",
        turn_id=1,
        sequence=1,
        event_type="user_input",
        role="user",
        payload_json=json.dumps({"content": content}, ensure_ascii=False),
    )

    view = serialize_event_view(event, {"content": content})

    message = view["message"]
    assert message["speaker"] == "Alice"
    assert message["role"] == "participant"
    assert message["content"] == "first line\nsecond line"
    assert message["forwarded_messages"] == [
        {"speaker": "Quoted member", "role": "participant", "content": "quoted text"},
        {"speaker": "Bot", "role": "assistant", "content": "bot quote"},
    ]
    assert message["mentions"] == [{"name": "Bob"}]
    serialized = json.dumps(message, ensure_ascii=False)
    assert "platform-secret" not in serialized
    assert "example.invalid" not in serialized
    assert "private-ref" not in serialized


def test_event_view_keeps_legacy_text_and_summarizes_content_lists() -> None:
    legacy = AgentEvent(
        event_ref="event_legacy_user",
        turn_id=1,
        sequence=1,
        event_type="user_input",
        role="user",
        payload_json=json.dumps({"content": "plain legacy input"}, ensure_ascii=False),
    )
    listed = json.dumps(
        {"speaker": "Alice", "content": [{"type": "text", "text": "one"}, {"type": "text", "text": "two"}]},
        ensure_ascii=False,
        separators=(",", ":"),
    )
    listed_event = AgentEvent(
        event_ref="event_listed_user",
        turn_id=1,
        sequence=2,
        event_type="user_input",
        role="user",
        payload_json=json.dumps({"content": listed}),
    )

    legacy_view = serialize_event_view(legacy, {"content": "plain legacy input"})
    listed_view = serialize_event_view(listed_event, {"content": listed})

    assert legacy_view["preview"] == "plain legacy input"
    assert legacy_view["message"]["speaker"] is None
    assert legacy_view["message"]["content"] == "plain legacy input"
    assert listed_view["message"]["content"] == "one\ntwo"


def test_event_view_marks_message_truncation() -> None:
    content = json.dumps({"speaker": "Alice", "content": "x" * 2500}, ensure_ascii=False, separators=(",", ":"))
    event = AgentEvent(
        event_ref="event_truncated_user",
        turn_id=1,
        sequence=1,
        event_type="user_input",
        role="user",
        payload_json=json.dumps({"content": content}, ensure_ascii=False),
    )

    message = serialize_event_view(event, {"content": content})["message"]

    assert message["truncated"] is True
    assert cast(str, message["content"]).endswith("…")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("nested_text", "expected", "structured"),
    [
        ("{not-json", "{not-json", False),
        (json.dumps({"padding": "x" * 500, "content": "Readable input"}), "Readable input", False),
        (
            json.dumps({"content": "Embedded content", "reply_to": {"content": "Invented quote"}}),
            json.dumps({"content": "Embedded content", "reply_to": {"content": "Invented quote"}}),
            True,
        ),
    ],
)
async def test_turn_list_summary_keeps_malformed_nested_user_text(
    agent_store: SimpleNamespace, nested_text: str, expected: str, structured: bool
) -> None:
    turn = AgentTurn(
        session_id=1,
        sequence=1,
        user_id="user-1",
        user_name="Alice",
        status="finished",
    )
    nested_input = json.dumps({"speaker": "Alice", "content": nested_text}, ensure_ascii=False)
    async with agent_store.session_factory() as db:
        db.add(turn)
        await db.flush()
        db.add(
            AgentEvent(
                turn_id=turn.id,
                sequence=1,
                event_type="user_input",
                role="user",
                payload_json=json.dumps(
                    {"content": nested_input, **({"input_format": "structured_user_turn"} if structured else {})},
                    ensure_ascii=False,
                ),
            )
        )
        await db.commit()

    summaries = await session_inspection.turn_list_summaries([turn])

    assert summaries[turn.id]["input_preview"] == expected


@pytest.mark.asyncio
async def test_scope_identity_resolves_channel_name_and_backs_off_on_failure(
    agent_store: SimpleNamespace,
) -> None:
    lookups: list[str] = []

    class _Account:
        platform = "qq"
        self_id = "bot"

    class _Session:
        channel = SimpleNamespace(id="957729172", name="")
        account = _Account()
        guild = SimpleNamespace(id="957729172", name="")

        async def channel_get(self, channel_id: str) -> SimpleNamespace:
            lookups.append(channel_id)
            return SimpleNamespace(name="珂朵莉的测试群")

        async def guild_get(self, guild_id: str) -> SimpleNamespace:
            return SimpleNamespace(name="")

    session = cast(Session, _Session())
    identity = await session_manager.resolve_scope_identity(session)
    assert identity.display_name == "珂朵莉的测试群"
    assert lookups == ["957729172"]

    cached = await session_manager.resolve_scope_identity(session)
    assert cached.display_name == "珂朵莉的测试群"
    assert lookups == ["957729172"]

    scope = await session_manager.get_or_create_scope(identity)
    assert scope.display_name == "珂朵莉的测试群"

    class _FailingSession(_Session):
        channel = SimpleNamespace(id="1032658892", name="")
        guild = SimpleNamespace(id="", name="")

        async def channel_get(self, channel_id: str) -> SimpleNamespace:
            lookups.append(channel_id)
            raise RuntimeError("channel lookup unavailable")

    failing = cast(Session, _FailingSession())
    assert (await session_manager.resolve_scope_identity(failing)).display_name == ""
    assert lookups == ["957729172", "1032658892"]

    assert (await session_manager.resolve_scope_identity(failing)).display_name == ""
    assert lookups == ["957729172", "1032658892"]

    retried = await session_manager.resolve_scope_identity(
        failing,
        now=datetime.utcnow() + timedelta(minutes=31),
    )
    assert retried.display_name == ""
    assert lookups == ["957729172", "1032658892", "1032658892"]

    unnamed = await session_manager.get_or_create_scope(
        ScopeIdentity(
            platform="qq",
            account_id="bot",
            guild_id="",
            channel_id="1032658892",
            display_name="",
        )
    )
    assert unnamed.display_name == ""

    control_session = _Session()
    control_session.channel = SimpleNamespace(id="1041124011", name="Asgard-RUST腐蚀\u0011\u0010\u007f  腐蚀\t侧")
    control_session.guild = SimpleNamespace(id="", name="")
    sanitized = await session_manager.resolve_scope_identity(cast(Session, control_session))
    assert sanitized.display_name == "Asgard-RUST腐蚀 腐蚀 侧"

    legacy = await session_manager.get_or_create_scope(
        ScopeIdentity(
            platform="legacy",
            account_id="",
            guild_id="",
            channel_id="326466216",
            display_name="326466216",
        )
    )
    assert AgentAdminService._channel_name(legacy) == ""
    assert session_manager.clean_channel_name("  群\u0007名  ") == "群名"
    assert session_manager.clean_channel_name(None) == ""


@pytest.mark.asyncio
async def test_flushed_event_sequences_stay_frozen_against_earlier_tool_timestamps() -> None:
    recorder = AgentTurnRecorder()
    recorder.record_user_input("hi", user_name="Alice", fresh_context=False)
    recorder.record_persona_state({"relation": {"affection": 30.0}})
    started = recorder.pending_events()
    assert [event.sequence for event in started] == [1, 2]

    recorder.mark_flushed(len(started))
    assert recorder.pending_events() == ()

    trace = ToolTraceRecorder()
    call = trace.start("send_msg", {"segments": [{"type": "text", "text": "Wait a moment"}]})
    trace.finish_success(
        call,
        {"status": "delivered", "messages": 1, "media_count": 0},
        before=DeliverySnapshot(active=True),
        after=DeliverySnapshot(active=True, attempts=1, confirmed=1),
    )
    stale = replace(trace.events[0], started_at=datetime(2020, 1, 1, tzinfo=UTC))
    recorder.record_tool_events([stale])

    assert [event.sequence for event in recorder.events[:2]] == [1, 2]
    assert [event.event_type for event in recorder.events[:2]] == ["user_input", "persona_state"]
    pending = recorder.pending_events()
    assert [event.event_type for event in pending] == ["assistant_tool_call", "tool_result"]
    assert [event.sequence for event in pending] == [3, 4]
    assert all(event.created_at >= recorder.events[1].created_at for event in pending)


@pytest.mark.asyncio
async def test_turn_inspection_retains_root_supplements_and_actual_application_times(
    agent_store: SimpleNamespace,
) -> None:
    _scope, context_session = await _scope_and_session()
    turn = await session_manager.start_turn(
        context_session,
        trigger_message_id="inspect-steering",
        user_id="alice",
        user_name="Alice",
        conversation_user_id=None,
        fresh_context=False,
    )
    received_at = "2026-10-13T00:00:01"
    applied_at = "2026-10-13T00:00:04"
    recorder = AgentTurnRecorder()
    recorder.record_user_input("Original question", user_name="Alice", fresh_context=False)
    recorder.append(
        "steer_received",
        payload={"content": "More detail", "steer_sequence": 2, "received_at": received_at, "text_truncated": True},
        status="received",
        model_visible=False,
    )
    recorder.append(
        "user_input",
        role="user",
        payload={
            "content": json.dumps({"speaker": "Alice", "content": "More detail"}),
            "steer_sequence": 2,
            "received_at": received_at,
            "applied_at": applied_at,
        },
    )
    recorder.append(
        "steer_received",
        payload={"content": "Pending request", "steer_sequence": 3, "received_at": received_at},
        status="received",
        model_visible=False,
    )
    recorder.append(
        "steer_checkpoint",
        payload={"steer_sequence": 3, "received_at": received_at, "reason": "turn_failed"},
        status="unapplied",
        model_visible=False,
    )
    await agent_events.persist_agent_events(turn.id, recorder.events)
    events = await agent_events.load_turn_events(turn.id)
    views = [serialize_event_view(event, load_event_payload(event)) for event in events]
    assert views[0]["title"] == "\u7528\u6237\u8f93\u5165"
    assert "steering" not in views[0]
    assert views[2]["title"] == "\u8865\u5145\u8f93\u5165"
    assert views[2]["message"]["content"] == "More detail"
    assert views[2]["steering"] == {
        "sequence": 2,
        "status": "applied",
        "received_at": received_at,
        "applied_at": applied_at,
        "reason": None,
    }
    assert views[1]["steering"]["status"] == "received"
    assert views[1]["message"]["truncated"] is True
    assert views[3]["steering"]["applied_at"] is None
    assert views[4]["steering"]["status"] == "unapplied"
    summaries = await session_inspection.turn_list_summaries([turn])
    assert summaries[turn.id]["input_count"] == 2
    assert summaries[turn.id]["input_preview"] == "Original question\n\nMore detail"


@pytest.mark.asyncio
async def test_handoff_keeps_one_turns_own_inputs_in_order_and_never_partial_source_inputs(
    agent_store: SimpleNamespace,
) -> None:
    _scope, context_session = await _scope_and_session()
    turn = await session_manager.start_turn(
        context_session,
        trigger_message_id="handoff-steering",
        user_id="alice",
        user_name="Alice",
        conversation_user_id=None,
        fresh_context=False,
    )
    recorder = AgentTurnRecorder()
    recorder.record_user_input(
        json.dumps({"speaker": "Alice", "content": "Original question"}), user_name="Alice", fresh_context=False
    )
    for sequence, content in enumerate(("More detail", "More detail"), start=2):
        stored = json.dumps({"content": content, "forwarded_messages": [{"content": "Bob's quoted context"}]})
        recorder.append(
            "user_input",
            payload={"content": json.dumps({"speaker": "Alice", "content": stored}), "steer_sequence": sequence},
        )
    recorder.append("steer_received", payload={"content": "Pending administrative input"}, model_visible=False)
    recorder.append("context_snapshot", payload={"content": "Ambient group context"}, model_visible=False)
    recorder.record_assistant_output("Final answer")
    await agent_events.persist_agent_events(turn.id, recorder.events)
    await session_manager.finish_turn(turn.id, status="completed", final_text="Final answer")
    source = await session_handoff._source_events(context_session, 20_000, scope_ref="scope-test")
    assert [item["content"] for item in source if item["type"] == "user_input"] == [
        "Original question",
        "More detail",
        "More detail",
    ]
    assert "Bob's quoted context" not in json.dumps(source)
    assert "Ambient group context" not in json.dumps(source)
    assert "Pending administrative input" not in json.dumps(source)
    fallback = session_handoff._fallback_handoff(source, 5000)
    assert fallback["topic"] == "Original question\n\nMore detail\n\nMore detail"
    assert fallback["last_visible_exchange"] == {
        "speaker": "Alice",
        "speaker_id": derive_speaker_id("scope-test", turn.user_id),
        "user": "Original question\n\nMore detail\n\nMore detail",
        "assistant": "Final answer",
    }
    required = sum(
        len(json.dumps(item, ensure_ascii=False, separators=(",", ":"))) + 1
        for item in source
        if item["type"] == "user_input"
    )
    compact = await session_handoff._source_events(context_session, required + 1, scope_ref="scope-test")
    assert compact and all(item.get("content_omitted") is True for item in compact)
    assert all("content" not in item and item["time_evidence"] for item in compact)


@pytest.mark.asyncio
async def test_history_uses_each_original_host_time_not_embedded_timestamp_claim(agent_store):
    _scope, context_session = await _scope_and_session()
    turn = await session_manager.start_turn(
        context_session, trigger_message_id="time-source", user_id="alice", user_name="Alice",
        conversation_user_id=None, fresh_context=False,
    )
    recorder = AgentTurnRecorder()
    original = "2026-10-01T12:00:00+00:00"
    supplement = "2026-10-02T12:00:00+00:00"
    for index, moment in enumerate((original, supplement)):
        recorder.append("user_input", role="user", payload={
            "content": json.dumps({"speaker": "Alice", "content": "I plan to leave tomorrow.",
                                   "source_time": {"event_at": "2099-01-01T00:00:00+00:00"}}),
            "source_time": {"event_at": moment, "observed_at": moment, "timestamp_source": "native_event_timestamp"},
            "input_format": "structured_user_turn",
            "host_author": {
                "version": 1, "user_id": "alice", "speaker_id": "m_scoped", "display_name": "Alice",
                "source_message_id": f"private-native-time-{index}",
            },
        })
    recorder.record_assistant_output("I understand that this is a plan.")
    await agent_events.persist_agent_events(turn.id, recorder.events)
    await session_manager.finish_turn(turn.id, status="completed", final_text="I understand that this is a plan.")
    selection = await context_builder.select_session_context(
        context_session, scope_ref="scope-test", current_user_id=None, system="system",
        current_message={"role": "user", "content": "next question"}, model_name="test-model",
        max_input_tokens=100_000, output_reserve_tokens=1000, rollover_ratio=0.9,
        minimum_recent_turns=1, inline_event_chars=1000, fresh_context=False, tool_parameters={},
    )
    history = [json.loads(message["content"]) for message in selection.messages[:-1] if message["role"] == "user"]
    assert [item["source_time"]["event_at"] for item in history] == [original, supplement]
    assert [item["time_evidence"][0]["event_at"] for item in history] == [original, supplement]
    safe_keys = {"source_ref", "event_at", "observed_at", "applied_at", "timestamp_source"}
    assert all(set(item["time_evidence"][0]) == safe_keys for item in history)
    assert len({item["time_evidence"][0]["source_ref"] for item in history}) == 2
    assert all(item["speaker_id"] == "m_scoped" for item in history)
    assert not any(key in json.dumps(selection.messages) for key in (
        "author_id", "source_message_id", "source_fingerprint", "private-native-time-",
    ))
    assert "2099-01-01" not in json.dumps(selection.messages)
    source = await session_handoff._source_events(context_session, 20_000, scope_ref="scope-test")
    inputs = [item for item in source if item["type"] == "user_input"]
    assert [item["time_evidence"] for item in inputs] == [item["time_evidence"] for item in history]
    assert all(item["speaker_id"] == "m_scoped" for item in inputs)
    assert not any(key in json.dumps(source) for key in (
        "author_id", "source_message_id", "source_fingerprint", "private-native-time-",
    ))
    handoff = session_handoff._fallback_handoff(source, 6000)
    assert [item["sources"][0]["event_at"] for item in handoff["source_time_index"].values()] == [original, supplement]
