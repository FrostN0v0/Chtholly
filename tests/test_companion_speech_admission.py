"""Ambient speaking admission through real SQLite scopes and native Sessions."""

from __future__ import annotations

import asyncio
from dataclasses import field, dataclass

import pytest
from satori import ChannelType
from arclet.letoderea import Contexts
from companion_helpers import NOW, Clock, scope, until, config, native_rows

from plugins.llm_chat.models import ScopePersonaSelection
from plugins.llm_chat.companion import store
from utils.companion_core.speech import SpeechScore, SpeechGateResult
from utils.companion_core.dialogue import DialogueDecision
from plugins.llm_chat.companion.dialogue_models import CompanionDialogue
from plugins.llm_chat.companion.dialogue_manager import DialogueManager, DialogueOutcome

pytest_plugins = ["companion_helpers"]


def scored(raw_score=3, *, context=""):
    return SpeechGateResult("scored", SpeechScore(raw_score, 0.01), 75, context)


async def enable(database, *, channel="companion-group"):
    native_scope = await scope(database, channel=channel)
    await store.set_mode(native_scope.id, "companion", persona_key="alpha", now=NOW)
    return native_scope


async def settle(manager):
    await asyncio.wait_for(manager.drain(), 5)


@dataclass
class Assessment:
    scope_id: int
    mode: object
    inputs: tuple
    result: SpeechGateResult = field(default_factory=scored)
    release: asyncio.Event = field(default_factory=asyncio.Event)
    cancelled: asyncio.Event = field(default_factory=asyncio.Event)
    finished: asyncio.Event = field(default_factory=asyncio.Event)


class ControlledGate:
    """Expose assessment boundaries without retaining config or credential data."""

    def __init__(self, *, ignore_cancellation=False):
        self.ignore_cancellation = ignore_cancellation
        self.calls = []
        self.pending = asyncio.Queue()
        self.closed = False

    async def __call__(self, native_scope, mode, inputs):
        call = Assessment(native_scope.id, mode, inputs)
        self.calls.append(call)
        self.pending.put_nowait(call)
        try:
            while not call.release.is_set():
                try:
                    await call.release.wait()
                except asyncio.CancelledError:
                    call.cancelled.set()
                    if not self.ignore_cancellation:
                        raise
            return call.result
        finally:
            call.finished.set()

    async def next(self):
        return await asyncio.wait_for(self.pending.get(), 5)

    async def aclose(self):
        self.closed = True

    def release_all(self):
        for call in self.calls:
            call.release.set()


@pytest.mark.asyncio
@pytest.mark.parametrize(("raw_score", "allowed"), [(2.999, False), (3, True)])
async def test_threshold_is_inclusive_after_quiet_batch_without_duplicate_delivery(
    companion_db, native_transport, raw_score, allowed
):
    native_scope = await enable(companion_db)
    clock, assessments, batches = Clock(), [], []
    result = scored(raw_score, context='{"prior_group_fact":"Two members are waiting."}')

    async def gate(actual_scope, mode, inputs):
        assessments.append((actual_scope.id, mode, inputs))
        return result

    async def runner(batch):
        batches.append(batch)
        receipts = await batch.session.send("One admitted contribution")
        return DialogueOutcome(DialogueDecision("end"), confirmed_deliveries=len(receipts))

    manager = DialogueManager(config(), runner, clock=clock, session_factory=companion_db.factory, speech_gate=gate)
    alice = native_transport.session(message="threshold-alice")
    bob = native_transport.session(user="platform-bob", message="threshold-bob")
    alice_ctx, bob_ctx = Contexts({"$event": alice.event}), Contexts({"$event": bob.event})
    try:
        assert await manager.admit(alice, alice_ctx, directed=False)
        clock.advance(seconds=1)
        assert await manager.admit(bob, bob_ctx, directed=False)
        alice_ctx.clear()
        bob_ctx.clear()
        clock.advance(seconds=1)
        await settle(manager)
        assert assessments == []
        assert batches == []
        clock.advance(seconds=1)
        await settle(manager)
        assert not manager.active(native_scope.id)
        assert len(assessments) == 1
        assessed_scope, mode, inputs = assessments[0]
        assert assessed_scope == native_scope.id
        assert mode.mode == "companion"
        assert [item.session for item in inputs] == [alice, bob]
        assert [item.ctx["$event"] for item in inputs] == [alice.event, bob.event]
        assert len(batches) == int(allowed)
        assert len(native_transport.network.wire) == int(allowed)
        assert len(native_transport.network.receipts) == int(allowed)
        if allowed:
            assert [item.session for item in batches[0].inputs] == [alice, bob]
            assert all(item.speech is not None and item.speech.allowed for item in batches[0].inputs)
            assert batches[0].inputs[0].speech is result
            assert batches[0].inputs[1].speech.context == ""
            row = (await native_rows(companion_db, CompanionDialogue))[0]
            assert row.confirmed_deliveries == 1
        clock.advance(hours=1)
        await settle(manager)
        assert len(assessments) == 1
        assert len(batches) == int(allowed)
        assert len(native_transport.network.wire) == int(allowed)
    finally:
        await manager.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["refused", "unavailable"])
async def test_failed_assessment_consumes_batch_and_requires_fresh_input(companion_db, native_transport, status):
    native_scope = await enable(companion_db)
    clock, assessments, batches = Clock(), [], []

    async def gate(_scope, _mode, inputs):
        assessments.append(inputs)
        return SpeechGateResult(status, None, 75) if len(assessments) == 1 else scored()

    async def runner(batch):
        batches.append(batch)
        return DialogueOutcome(DialogueDecision("end"))

    manager = DialogueManager(config(), runner, clock=clock, session_factory=companion_db.factory, speech_gate=gate)
    try:
        original = native_transport.session(message="consumed-ambient")
        assert await manager.admit(original, Contexts(), directed=False)
        clock.advance(seconds=2)
        await settle(manager)
        assert len(assessments) == 1
        assert batches == []
        assert not manager.active(native_scope.id)
        for _ in range(2):
            clock.advance(hours=1)
            await settle(manager)
        assert await manager.admit(original, Contexts(), directed=False)
        await settle(manager)
        assert len(assessments) == 1
        assert batches == []
        fresh = native_transport.session(message="fresh-ambient")
        assert await manager.admit(fresh, Contexts(), directed=False)
        clock.advance(seconds=2)
        await settle(manager)
        assert len(assessments) == 2
        assert [item.session for item in assessments[1]] == [fresh]
        assert len(batches) == 1
        assert [item.session for item in batches[0].inputs] == [fresh]
        assert native_transport.network.wire == []
    finally:
        await manager.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("private", [False, True])
async def test_directed_group_and_private_input_bypass_unavailable_gate(companion_db, native_transport, private):
    channel = "private:platform-bob" if private else "companion-group"
    native_scope = await enable(companion_db, channel=channel)
    clock, assessments, batches = Clock(), [], []

    async def gate(_scope, _mode, inputs):
        assessments.append(inputs)
        return SpeechGateResult("unavailable", None, 75)

    async def runner(batch):
        batches.append(batch)
        return DialogueOutcome(DialogueDecision("end"))

    manager = DialogueManager(config(), runner, clock=clock, session_factory=companion_db.factory, speech_gate=gate)
    session = native_transport.session(
        channel=channel,
        user="platform-bob" if private else "platform-alice",
        message="bypassed-input",
        channel_type=ChannelType.DIRECT if private else ChannelType.TEXT,
    )
    try:
        assert await manager.admit(session, Contexts({"$event": session.event}), directed=not private)
        clock.advance(seconds=2)
        await settle(manager)
        assert assessments == []
        assert len(batches) == 1
        assert batches[0].scope.id == native_scope.id
        assert batches[0].inputs[0].session is session
        assert batches[0].inputs[0].speech is None
        assert batches[0].inputs[0].ctx["$event"] is session.event
    finally:
        await manager.aclose()


@pytest.mark.asyncio
async def test_delayed_scope_gate_cannot_block_urgent_input_or_another_group(companion_db, native_transport):
    stalled_scope = await enable(companion_db)
    other_scope = await enable(companion_db, channel="other-group")
    clock, batches, assessed = Clock(), [], []
    held = ControlledGate(ignore_cancellation=True)

    async def gate(actual_scope, mode, inputs):
        assessed.append((actual_scope.id, inputs))
        if actual_scope.id == other_scope.id:
            return scored()
        if len([entry for entry in assessed if entry[0] == stalled_scope.id]) == 1:
            return await held(actual_scope, mode, inputs)
        return scored(0)

    async def runner(batch):
        batches.append(batch)
        return DialogueOutcome(DialogueDecision("end"))

    manager = DialogueManager(config(), runner, clock=clock, session_factory=companion_db.factory, speech_gate=gate)
    try:
        ambient = native_transport.session(message="stalled-ambient")
        await manager.admit(ambient, Contexts(), directed=False)
        clock.advance(seconds=2)
        manager.wake()
        first = await held.next()
        urgent = native_transport.session(message="urgent-directed")
        other = native_transport.session(channel="other-group", message="independent-ambient")
        assert await manager.admit(urgent, Contexts(), directed=True)
        assert await manager.admit(other, Contexts(), directed=False)
        clock.advance(seconds=2)
        manager.wake()
        await until(lambda: len(batches) == 2)
        assert not first.release.is_set()
        assert {batch.scope.id for batch in batches} == {stalled_scope.id, other_scope.id}
        assert {id(item.session) for batch in batches for item in batch.inputs} == {id(urgent), id(other)}
        first.release.set()
        await settle(manager)
        assert len(batches) == 2
        assert native_transport.network.wire == []
    finally:
        held.release_all()
        await manager.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("allowed", [False, True])
async def test_live_supplement_needs_approval_for_push_and_pull_paths(companion_db, native_transport, allowed):
    native_scope = await enable(companion_db)
    clock, batches, accepted = Clock(), [], []
    entered, release_runner = asyncio.Event(), asyncio.Event()
    gate = ControlledGate()

    async def runner(batch):
        batches.append(batch)
        if len(batches) == 1:
            batch.bind_admitter(lambda item: accepted.append(item) is None)
            entered.set()
            await release_runner.wait()
        return DialogueOutcome(DialogueDecision("end"))

    manager = DialogueManager(
        config(),
        runner,
        clock=clock,
        session_factory=companion_db.factory,
        speech_gate=gate,
        max_pending_inputs=1,
    )
    probe_task = None
    try:
        root = native_transport.session(message="directed-live-root")
        await manager.admit(root, Contexts(), directed=True)
        await asyncio.wait_for(entered.wait(), 5)
        live = native_transport.session(user="platform-bob", message="ambient-live-supplement")
        original_ctx = Contexts({"$event": live.event})
        await manager.admit(live, original_ctx, directed=False)
        original_ctx.clear()
        assert accepted == []
        clock.advance(seconds=2)
        manager.wake()
        call = await gate.next()
        assert call.scope_id == native_scope.id
        assert [item.session for item in call.inputs] == [live]
        assert await batches[0].admit_live() == ()
        assert accepted == []
        call.result = scored(3 if allowed else 2, context='{"prior_group_fact":"A short pause."}')
        if not allowed:
            probe = native_transport.session(message="rejection-capacity-probe")
            probe_task = asyncio.create_task(manager.admit(probe, Contexts(), directed=False))
        call.release.set()
        if allowed:
            await until(lambda: len(accepted) == 1)
            assert accepted[0].session is live
            assert accepted[0].ctx["$event"] is live.event
            assert accepted[0].speech is call.result
            assert await batches[0].admit_live() == ()
        else:
            # A full ambient slot can only reopen after the rejected source is
            # consumed. Remove this unread probe before closing the generation.
            assert await asyncio.wait_for(probe_task, 5)
            await manager.revise(probe, Contexts(), deleted=True)
        release_runner.set()
        await settle(manager)
        assert len(batches) == 1
        assert len(accepted) == int(allowed)
        assert len(gate.calls) == 1
        assert not manager.active(native_scope.id)
        assert native_transport.network.wire == []
    finally:
        gate.release_all()
        release_runner.set()
        await manager.aclose()
        if probe_task is not None:
            await asyncio.gather(probe_task, return_exceptions=True)
        assert not gate.closed


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["incoming", "edit"])
async def test_incoming_or_edit_invalidates_a_late_positive_assessment(companion_db, native_transport, change):
    native_scope = await enable(companion_db)
    clock, batches = Clock(), []
    gate = ControlledGate(ignore_cancellation=True)

    async def runner(batch):
        batches.append(batch)
        return DialogueOutcome(DialogueDecision("end"))

    manager = DialogueManager(config(), runner, clock=clock, session_factory=companion_db.factory, speech_gate=gate)
    try:
        original = native_transport.session(message="changing-input", content="Original group fact")
        await manager.admit(original, Contexts(), directed=False)
        clock.advance(seconds=2)
        manager.wake()
        first = await gate.next()
        if change == "incoming":
            changed = native_transport.session(message="new-input", content="A later group fact")
            assert await manager.admit(changed, Contexts(), directed=False)
        else:
            changed = native_transport.session(message="changing-input", content="Corrected group fact")
            await manager.revise(changed, Contexts({"$event": changed.event}), directed=False)
        clock.advance(seconds=2)
        manager.wake()
        first.release.set()
        second = await gate.next()
        assert batches == []
        expected = [original, changed] if change == "incoming" else [changed]
        assert [item.session for item in second.inputs] == expected
        if change == "edit":
            assert second.inputs[0].ctx["$event"] is changed.event
        second.result = scored(0)
        second.release.set()
        await settle(manager)
        assert len(gate.calls) == 2
        assert batches == []
        assert not manager.active(native_scope.id)
        assert native_transport.network.wire == []
    finally:
        gate.release_all()
        await manager.aclose()


@pytest.mark.asyncio
async def test_generation_boundary_invalidates_late_live_assessment(companion_db, native_transport):
    native_scope = await enable(companion_db)
    clock, batches, accepted = Clock(), [], []
    entered, release_runner = asyncio.Event(), asyncio.Event()
    gate = ControlledGate(ignore_cancellation=True)

    async def runner(batch):
        batches.append(batch)
        if len(batches) == 1:
            batch.bind_admitter(lambda item: accepted.append(item) is None)
            entered.set()
            await release_runner.wait()
        return DialogueOutcome(DialogueDecision("end"))

    manager = DialogueManager(config(), runner, clock=clock, session_factory=companion_db.factory, speech_gate=gate)
    try:
        await manager.admit(native_transport.session(message="boundary-root"), Contexts(), directed=True)
        await asyncio.wait_for(entered.wait(), 5)
        supplement = native_transport.session(message="boundary-ambient")
        await manager.admit(supplement, Contexts(), directed=False)
        clock.advance(seconds=2)
        manager.wake()
        first = await gate.next()
        release_runner.set()
        async with asyncio.timeout(5):
            while await batches[0].valid():
                await asyncio.sleep(0)
        first.release.set()
        second = await gate.next()
        assert len(batches) == 1
        assert accepted == []
        assert [item.session for item in second.inputs] == [supplement]
        second.result = scored(0)
        second.release.set()
        await settle(manager)
        assert len(batches) == 1
        assert len(gate.calls) == 2
        assert not manager.active(native_scope.id)
        assert not await batches[0].valid()
    finally:
        gate.release_all()
        release_runner.set()
        await manager.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["mode", "persona", "unload"])
async def test_mode_persona_and_unload_cancel_assessments_and_drain_shutdown(companion_db, native_transport, change):
    native_scope = await enable(companion_db)
    clock, batches = Clock(), []
    gate = ControlledGate(ignore_cancellation=True)
    stopping = None

    async def runner(batch):
        batches.append(batch)
        return DialogueOutcome(DialogueDecision("end"))

    manager = DialogueManager(config(), runner, clock=clock, session_factory=companion_db.factory, speech_gate=gate)
    try:
        await manager.admit(native_transport.session(message="cancelled-assessment"), Contexts(), directed=False)
        clock.advance(seconds=2)
        manager.wake()
        call = await gate.next()
        if change == "unload":
            stopping = asyncio.create_task(manager.aclose())
        else:
            if change == "mode":
                await store.set_mode(native_scope.id, "normal", persona_key="alpha", now=clock())
            else:
                async with companion_db.factory() as db, db.begin():
                    selection = await db.get(ScopePersonaSelection, native_scope.id)
                    selection.persona_key = "beta"
                await store.set_mode(native_scope.id, "companion", persona_key="beta", now=clock())
            stopping = asyncio.create_task(manager.cancel_scope(native_scope.id))
        await asyncio.wait_for(call.cancelled.wait(), 5)
        assert not stopping.done()
        assert batches == []
        call.release.set()
        await asyncio.wait_for(stopping, 5)
        if change != "unload":
            await settle(manager)
        assert call.finished.is_set()
        assert batches == []
        assert not manager.active(native_scope.id)
        assert native_transport.network.wire == []
        rows = await native_rows(companion_db, CompanionDialogue)
        assert all(row.run_token is None and row.status != "running" for row in rows)
    finally:
        gate.release_all()
        if stopping is not None:
            await asyncio.gather(stopping, return_exceptions=True)
        await manager.aclose()
        assert not gate.closed


@pytest.mark.asyncio
async def test_approved_ambient_unknown_delivery_is_never_replayed_on_wakeup(companion_db, native_transport):
    native_scope = await enable(companion_db)
    clock, assessments, batches = Clock(), [], []
    native_transport.network.outcome = "unknown"

    async def gate(_scope, _mode, inputs):
        assessments.append(inputs)
        return scored()

    async def runner(batch):
        batches.append(batch)
        with pytest.raises(TimeoutError):
            await batch.session.send("A delivery with an unknown receipt")
        return DialogueOutcome(DialogueDecision("end"), status="unknown")

    manager = DialogueManager(config(), runner, clock=clock, session_factory=companion_db.factory, speech_gate=gate)
    try:
        source = native_transport.session(message="ambient-unknown-delivery")
        assert await manager.admit(source, Contexts(), directed=False)
        clock.advance(seconds=2)
        await settle(manager)
        row = (await native_rows(companion_db, CompanionDialogue))[0]
        assert row.status == "unknown"
        assert row.confirmed_deliveries == 0
        assert row.run_token is None
        assert len(native_transport.network.wire) == 1
        assert native_transport.network.receipts == []
        assert await manager.admit(source, Contexts(), directed=False)
        clock.advance(hours=1)
        await settle(manager)
        assert len(assessments) == 1
        assert len(batches) == 1
        assert len(native_transport.network.wire) == 1
        assert not manager.active(native_scope.id)
    finally:
        await manager.aclose()
