"""Cross-boundary behavior of real inbound messages, member queues and model waits."""
from __future__ import annotations

import sys
from types import SimpleNamespace
import asyncio

import pytest
from arclet.letoderea import BLOCK, Contexts
from native_chat_helpers import scope, config, set_policy

from plugins.llm_chat import guardrails, channel_turns
from plugins.llm_chat.steering import SteeringState, steering_scope, current_steering
from plugins.llm_chat.triggering import sender_marked_as_bot
from plugins.llm_chat.steer_model import invoke_with_steering
from plugins.llm_chat.core.tool_trace import ToolTraceRecorder, llm_chat_tool_trace_scope
from plugins.llm_chat.participation_admission import MemberAdmission, resolve_member_admission

pytest_plugins = ["native_chat_helpers"]
pytestmark = pytest.mark.asyncio


def _context(admission):
    return Contexts({"$llm_chat_member_admission": admission})


@pytest.fixture
async def guarded_group(chat_db, monkeypatch):
    async def initialized():
        return None  # chat_db has already performed the product cutover.

    store = SimpleNamespace(initialize_agent_store=initialized)
    monkeypatch.setitem(sys.modules, "plugins.llm_chat.agent_runtime", store)
    group = await scope(chat_db)
    settings = config(guardrails={"enabled": True, "groups": {group.channel_id: {
        "group_concurrency": 1, "member_concurrency": 1, "queue_capacity": 1,
    }}})
    dispose = guardrails.install_guardrails(settings, session_factory=chat_db.factory)
    try:
        yield group, settings
    finally:
        await channel_turns.cancel_active_participant_turns()
        await dispose()


async def test_keyword_owner_receives_at_and_plain_before_releasing_its_single_slot(guarded_group, native_transport):
    group, settings = guarded_group
    policy = await set_policy(group.id, "directed")
    ready, done = asyncio.Event(), asyncio.Event()

    @channel_turns.steer_participant_turn
    async def run(_session, _ctx):
        state = current_steering()
        ready.set()
        await done.wait()
        return [entry.session.event.message.id for entry in state.inputs]

    root = native_transport.session(message="original")
    task = asyncio.create_task(run(root, _context(MemberAdmission(policy, True, trigger_rule="name"))))
    async with asyncio.timeout(4):
        await ready.wait()
        for index, addressed in enumerate((True, False)):
            session = native_transport.session(message=f"change-{index}", content="改成横版")
            admission = await resolve_member_admission(session, directed=addressed, config=settings)
            assert admission is not None
            assert await run(session, _context(admission)) is BLOCK
        done.set()
        assert await task == ["original", "change-0", "change-1"]
    assert await resolve_member_admission(root, directed=False, config=settings) is None


@pytest.mark.parametrize("confirmed", [True, False])
async def test_late_supplement_waits_for_exact_owner_settlement(guarded_group, native_transport, confirmed):
    group, settings = guarded_group
    policy = await set_policy(group.id)
    sealed, finish = asyncio.Event(), asyncio.Event()
    calls = []

    @channel_turns.steer_participant_turn
    async def run(session, _ctx):
        state = current_steering()
        calls.append(session.event.message.id)
        if len(calls) == 1:
            assert state.seal_input()
            sealed.set()
            await finish.wait()
            state.continuation.confirmed = confirmed

    root = native_transport.session(message="first")
    next_input = native_transport.session(message="late")
    async with asyncio.timeout(4):
        owner = asyncio.create_task(run(root, _context(MemberAdmission(policy, True))))
        await sealed.wait()
        late = await resolve_member_admission(next_input, directed=False, config=settings)
        assert late is not None
        finish.set()
        await owner
        await run(next_input, _context(late))
    assert calls == (["first", "late"] if confirmed else ["first"])


async def test_only_native_reply_to_live_member_input_joins_the_topic(guarded_group, native_transport):
    group, settings = guarded_group
    policy = await set_policy(group.id, "followup")
    started, finish = asyncio.Event(), asyncio.Event()

    @channel_turns.steer_participant_turn
    async def run(_session, _ctx):
        state = current_steering()
        started.set()
        await finish.wait()
        return [(item.session.user.id, item.collaborator, state.owns(item.session)) for item in state.inputs]

    alice = native_transport.session(message="original")
    bob = native_transport.session(user="bob", message="addition", content='<quote id="original"/>还有雪景')
    unrelated = native_transport.session(user="bob", message="aside", content="普通群聊")
    async with asyncio.timeout(4):
        task = asyncio.create_task(run(alice, _context(MemberAdmission(policy, True))))
        await started.wait()
        assert await resolve_member_admission(unrelated, directed=False, config=settings) is None
        admission = await resolve_member_admission(bob, directed=False, config=settings)
        assert admission is not None
        assert await run(bob, _context(admission)) is BLOCK
        finish.set()
        assert await task == [("platform-alice", False, True), ("bob", True, False)]


async def test_new_request_preempts_only_the_waiting_model(native_transport):
    session = native_transport.session(message="first")
    state = SteeringState(session, Contexts())
    started, cancelled = asyncio.Event(), asyncio.Event()
    calls = []

    async def process(item):
        return {"role": "user", "content": item.session.elements.extract_plain_text()}

    async def invoke(messages):
        calls.append([m.content for m in messages])
        if len(calls) == 1:
            started.set()
            try:
                await asyncio.Future()
            finally:
                cancelled.set()
        return "revised"

    state.processor = process
    with steering_scope(state), llm_chat_tool_trace_scope(ToolTraceRecorder()):
        async with asyncio.timeout(3):
            owner = asyncio.create_task(invoke_with_steering(invoke, []))
            await started.wait()
            assert state.receive(native_transport.session(message="new", content="改成周六"), Contexts())
            assert await owner == "revised"
    assert cancelled.is_set()
    assert calls == [[], ["改成周六"]]


async def test_nickname_is_not_platform_bot_identity(native_transport):
    session = native_transport.session()
    session.event.user.name = "[bot] Alice"
    assert not sender_marked_as_bot(session)
    session.event.user.is_bot = True
    assert sender_marked_as_bot(session)
