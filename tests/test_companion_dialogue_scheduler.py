"""The existing scope owner handles ambient input/contact, never passive wakeups."""
from __future__ import annotations
import asyncio
import pytest
from arclet.letoderea.context import Contexts
from companion_helpers import NOW, Clock, scope, set_policy, until, config, native_rows
from plugins.llm_chat.companion import dialogue_store
from plugins.llm_chat.companion.dialogue_run_models import DialogueRun
from plugins.llm_chat.companion.dialogue_manager import DialogueManager, DialogueOutcome
from plugins.llm_chat.scope_policy_store import update_scope_policy
from utils.companion_core.speech import SpeechScore, SpeechGateResult
from utils.companion_core.dialogue import DialogueDecision, ambient_deadline

pytest_plugins = ["companion_helpers"]


async def allow_speech(_scope, _policy, _inputs):
    return SpeechGateResult("scored", SpeechScore(4, 1), 75)


async def enable(database, *, channel="companion-group", proactive=False):
    native = await scope(database, channel=channel)
    await set_policy(native.id, "ambient", proactive_contact=proactive)
    return native


async def tick(manager, clock, seconds=2):
    clock.advance(seconds=seconds)
    manager.wake()
    await asyncio.sleep(0.03)


def test_continuation_is_passive_not_an_alarm():
    assert DialogueDecision().action == "listen"
    assert DialogueDecision("end").action == "end"
    with pytest.raises(ValueError):
        DialogueDecision("invalid")
    assert ambient_deadline(NOW, NOW).timestamp() - NOW.timestamp() == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("participation", ["directed", "followup"])
async def test_member_inputs_never_enter_scope_owner(companion_db, native_transport, participation):
    native = await scope(companion_db)
    await set_policy(native.id, participation, proactive_contact=False)
    calls = []
    async def runner(batch):
        calls.append(batch)
        return DialogueOutcome()
    manager = DialogueManager(config(), runner, session_factory=companion_db.factory, speech_gate=allow_speech)
    try:
        assert not await manager.admit(native_transport.session(), Contexts(), directed=True)
        assert not await manager.admit(native_transport.session(), Contexts(), directed=False)
        assert not manager.active(native.id)
        assert not calls
        assert await native_rows(companion_db, DialogueRun) == []
    finally:
        await manager.aclose()


@pytest.mark.asyncio
async def test_ambient_burst_has_actual_author_context_and_no_idle_poll(companion_db, native_transport):
    native = await enable(companion_db)
    clock, calls, scored = Clock(), [], []
    async def gate(_scope, policy, inputs):
        scored.append(tuple(item.session.user.id for item in inputs))
        return await allow_speech(_scope, policy, inputs)
    async def runner(batch):
        calls.append(batch)
        return DialogueOutcome(confirmed_deliveries=1)
    manager = DialogueManager(config(), runner, clock=clock, session_factory=companion_db.factory, speech_gate=gate)
    alice = native_transport.session(message="alice")
    bob = native_transport.session(message="bob", user="platform-bob")
    contexts = [Contexts({"$event": item.event}) for item in (alice, bob)]
    try:
        for item, ctx in zip((alice, bob), contexts):
            assert await manager.admit(item, ctx, directed=False)
            ctx.clear()
        await tick(manager, clock)
        await until(lambda: len(calls) == 1 and not manager.active(native.id))
        assert [item.session for item in calls[0].inputs] == [alice, bob]
        assert [item.ctx["$event"] for item in calls[0].inputs] == [alice.event, bob.event]
        assert scored == [("platform-alice", "platform-bob")]
        for _ in range(3):
            await tick(manager, clock, 3600)
        assert len(calls) == 1
        assert (await native_rows(companion_db, DialogueRun))[0].status == "idle"
    finally:
        await manager.aclose()


@pytest.mark.asyncio
async def test_live_admission_and_exact_defer_never_duplicate(companion_db, native_transport):
    native = await enable(companion_db)
    clock = Clock()
    entered, release = asyncio.Event(), asyncio.Event()
    batches, applied = [], []
    async def runner(batch):
        batches.append(batch)
        applied.extend(item.session.event.message.id for item in batch.inputs)
        if len(batches) == 1:
            def receive(item):
                assert batch.defer_input(item.session) is False  # transfer is recorded after callback
                applied.append(item.session.event.message.id)
                return True
            batch.bind_admitter(receive)
            entered.set()
            await release.wait()
        return DialogueOutcome(DialogueDecision("end"), confirmed_deliveries=1)
    manager = DialogueManager(config(), runner, clock=clock, session_factory=companion_db.factory, speech_gate=allow_speech)
    try:
        await manager.admit(native_transport.session(message="root"), Contexts(), directed=False)
        await tick(manager, clock)
        await asyncio.wait_for(entered.wait(), 5)
        supplement = native_transport.session(message="supplement", user="platform-bob")
        await manager.admit(supplement, Contexts(), directed=False)
        await tick(manager, clock)
        await until(lambda: applied == ["root", "supplement"])
        assert batches[0].defer_input(supplement)
        assert not batches[0].defer_input(supplement)
        release.set()
        await tick(manager, clock)
        await until(lambda: len(batches) == 2 and not manager.active(native.id))
        assert [item.session for item in batches[1].inputs] == [supplement]
        assert await batches[0].admit_live() == ()
        assert not await batches[0].valid()
    finally:
        release.set()
        await manager.aclose()


@pytest.mark.asyncio
async def test_real_input_fences_only_host_and_drains_its_settlement(companion_db, native_transport):
    native = await enable(companion_db, proactive=True)
    clock = Clock()
    entered, settling, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
    batches = []
    async def runner(batch):
        batches.append(batch)
        if batch.trigger == "opportunity":
            assert not batch.inputs
            entered.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                settling.set()
                await release.wait()
                raise
        return DialogueOutcome(confirmed_deliveries=1)
    manager = DialogueManager(config(), runner, clock=clock, session_factory=companion_db.factory, speech_gate=allow_speech)
    try:
        assert await manager.offer_opportunity(native.id, {"topic": "A real topic"},
            session=native_transport.session(), key="stable-review")
        await asyncio.wait_for(entered.wait(), 5)
        key = (native.platform, native.account_id, native.channel_id)
        manager.fence_host_input(key)
        assert not await batches[0].valid()
        draining = asyncio.create_task(manager.settle_host_input(key))
        await asyncio.wait_for(settling.wait(), 5)
        await asyncio.sleep(0)
        assert not draining.done()
        release.set()
        await draining
        assert not await manager.offer_opportunity(native.id, {"topic": "Same"}, key="stable-review")
        await manager.admit(native_transport.session(message="actual-input"), Contexts(), directed=False)
        await tick(manager, clock)
        await until(lambda: len(batches) == 2 and not manager.active(native.id))
        assert batches[1].trigger == "input"
    finally:
        release.set()
        await manager.aclose()


@pytest.mark.asyncio
async def test_host_fence_does_not_cancel_ambient_or_question_owner(companion_db, native_transport):
    native = await enable(companion_db, proactive=True)
    clock = Clock()
    entered, release = asyncio.Event(), asyncio.Event()
    batches = []
    async def runner(batch):
        batches.append(batch)
        entered.set()
        await release.wait()
        return DialogueOutcome()
    manager = DialogueManager(config(), runner, clock=clock, session_factory=companion_db.factory, speech_gate=allow_speech)
    try:
        await manager.admit(native_transport.session(), Contexts(), directed=False)
        await tick(manager, clock)
        await asyncio.wait_for(entered.wait(), 5)
        manager.fence_host_input((native.platform, native.account_id, native.channel_id))
        await manager.settle_host_input((native.platform, native.account_id, native.channel_id))
        assert await batches[0].valid()
        assert manager.active(native.id)
    finally:
        release.set()
        await manager.aclose()


@pytest.mark.asyncio
async def test_running_claim_recovers_unknown_and_never_replays(companion_db, native_transport):
    native = await enable(companion_db, proactive=True)
    from plugins.llm_chat.companion.store import get_scope_policy
    policy = await get_scope_policy(native.id)
    await dialogue_store.begin(policy, now=NOW, session_factory=companion_db.factory)
    calls = []
    async def runner(batch):
        calls.append(batch)
        return DialogueOutcome()
    manager = DialogueManager(config(), runner, clock=Clock(), session_factory=companion_db.factory, speech_gate=allow_speech)
    try:
        await manager.start()
        await manager.drain()
        assert not calls
        assert (await native_rows(companion_db, DialogueRun))[0].status == "unknown"
    finally:
        await manager.aclose()


@pytest.mark.asyncio
async def test_claim_contention_and_policy_revocation(companion_db):
    native = await enable(companion_db, proactive=True)
    from plugins.llm_chat.companion.store import get_scope_policy
    policy = await get_scope_policy(native.id)
    tokens = await asyncio.gather(*(dialogue_store.begin(policy, now=NOW,
        session_factory=companion_db.factory) for _ in range(2)))
    assert sum(value is not None for value in tokens) == 1
    await update_scope_policy(native.id, expected_revision=policy.revision, participation="directed",
        proactive_contact=False, persona_key="alpha", now=NOW, session_factory=companion_db.factory)
    assert not await dialogue_store.valid(policy, session_factory=companion_db.factory)
    assert await dialogue_store.begin(policy, now=NOW, session_factory=companion_db.factory) is None


@pytest.mark.asyncio
async def test_real_input_also_drains_replaced_host_predecessor(companion_db, native_transport):
    native = await enable(companion_db, proactive=True)
    clock = Clock()
    entered, settling, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
    batches = []
    async def runner(batch):
        batches.append(batch)
        entered.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            settling.set()
            await release.wait()
            raise
    manager = DialogueManager(config(), runner, clock=clock,
        session_factory=companion_db.factory, speech_gate=allow_speech)
    try:
        await manager.offer_opportunity(native.id, {"topic": "First"}, session=native_transport.session(), key="first")
        await asyncio.wait_for(entered.wait(), 5)
        policy = batches[0].policy
        await update_scope_policy(native.id, expected_revision=policy.revision, participation="followup",
            proactive_contact=True, persona_key="alpha", now=NOW, session_factory=companion_db.factory)
        assert await manager.offer_opportunity(native.id, {"topic": "Replacement"},
            session=native_transport.session(), key="replacement")
        await asyncio.wait_for(settling.wait(), 5)
        key = (native.platform, native.account_id, native.channel_id)
        manager.fence_host_input(key)
        draining = asyncio.create_task(manager.settle_host_input(key))
        await asyncio.sleep(0)
        assert not draining.done()
        release.set()
        await draining
        await manager.drain()
        assert len(batches) == 1
    finally:
        release.set()
        await manager.aclose()
