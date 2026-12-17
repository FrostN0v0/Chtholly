"""Per-participant FIFO admission into cooperative ordinary-chat generations."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any
import asyncio
from functools import wraps
from contextlib import AsyncExitStack, suppress, contextmanager
from collections import deque
from dataclasses import field, dataclass
from collections.abc import Callable, Iterator, Coroutine

from arclet.entari import Session
from arclet.letoderea import BLOCK
from arclet.entari.logger import log
from arclet.letoderea.context import Contexts

from .steering import Continuation, SteeringState, ParticipantScope, steering_scope, participant_scope
from .core.errors import summarize_exception

if TYPE_CHECKING:
    from .scope_policy_store import ScopePolicySnapshot

_LOGGER = log.wrapper("[llm_chat]")
_Handler = Callable[[Session, Contexts], Coroutine[Any, Any, object]]


@dataclass(slots=True)
class _ActiveParticipantTurn:
    task: asyncio.Task[object]
    state: SteeringState
    resume_scope_id: int | None = None
    isolated: bool = False
    source_revoked: bool = False


@dataclass(slots=True)
class _NativeSource:
    watchers: int = 0
    revoked: bool = False
    queued: set[asyncio.Task[Any]] = field(default_factory=set)

    @contextmanager
    def track_caller(self) -> Iterator[asyncio.Task[Any]]:
        caller = asyncio.current_task()
        assert caller is not None
        self.queued.add(caller)
        try:
            yield caller
        finally:
            self.queued.discard(caller)


@dataclass(slots=True, eq=False)
class _Admission:
    caller: asyncio.Task[Any] | None = None
    ready: asyncio.Event = field(default_factory=asyncio.Event)
    resume_scope_id: int | None = None


@dataclass(slots=True)
class _ParticipantAdmissionQueue:
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    waiting: deque[_Admission] = field(default_factory=deque)


_ACTIVE_PARTICIPANT_TURNS: dict[ParticipantScope, _ActiveParticipantTurn] = {}
_PARTICIPANT_ADMISSIONS: dict[ParticipantScope, _ParticipantAdmissionQueue] = {}
_SOURCES: dict[tuple[str, str, str, str], _NativeSource] = {}
_UNLOAD_GENERATION = 0


def _native_id(event) -> str:
    return str(getattr(getattr(event, "message", None), "id", "") or "")


@contextmanager
def watch_source_message(session: Session) -> Iterator[_NativeSource]:
    """Keep revocation observable during admission, queueing and the owned generation."""
    native_id = _native_id(session.event)
    if not native_id:
        yield _NativeSource()
        return
    key = (*participant_scope(session)[:3], native_id)
    source = _SOURCES.get(key)
    if source is None:
        source = _SOURCES[key] = _NativeSource()
    source.watchers += 1
    try:
        yield source
    finally:
        source.watchers -= 1
        if not source.watchers:
            _SOURCES.pop(key, None)


def revoke_source_message(event) -> None:
    """A native mutation identifies the input by account, channel and ID, never actor."""
    native_id = _native_id(event)
    channel = getattr(event, "channel", None)
    if not native_id or channel is None:
        return
    account_scope = (str(event.account.platform), str(event.account.self_id), str(channel.id))
    source = _SOURCES.get((*account_scope, native_id))
    if source is not None:
        source.revoked = True
        for caller in source.queued:
            caller.cancel()
    for scope, active in _ACTIVE_PARTICIPANT_TURNS.items():
        if scope[:3] != account_scope or active.task.done() or active.source_revoked:
            continue
        if any(_native_id(item.session.event) == native_id for item in active.state.inputs):
            active.source_revoked = True
            active.state.accepting = False
            active.state.closed = True  # Existing local and group native-send guards see this immediately.
            active.task.cancel()


def participant_turn_active(platform: str, account_id: str, channel_id: str, user_id: str) -> bool:
    active = _ACTIVE_PARTICIPANT_TURNS.get((platform, account_id, channel_id, user_id))
    return active is not None and not active.task.done()


def inflight_continuation(session: Session) -> Continuation | None:
    active = _ACTIVE_PARTICIPANT_TURNS.get(participant_scope(session))
    if active is None or active.task.done() or active.isolated or active.state.closed:
        return None
    return active.state.continuation


def participant_owner_accepts(session: Session, policy: ScopePolicySnapshot) -> bool:
    active = _ACTIVE_PARTICIPANT_TURNS.get(participant_scope(session))
    if active is None or active.task.done() or active.isolated:
        return False
    state = active.state
    return state.accepting and not state.closed and not state.input_sealed and state.scope_policy == policy


def contribution_owner(session: Session, policy: ScopePolicySnapshot, target_id: str) -> SteeringState | None:
    """Resolve a native group reply, never a nickname or the most recent busy member."""
    scope = participant_scope(session)
    for peer, active in _ACTIVE_PARTICIPANT_TURNS.items():
        if peer[:3] != scope[:3] or peer == scope or active.isolated or active.task.done():
            continue
        state = active.state
        if not state.accepting or state.closed or state.input_sealed or state.scope_policy != policy:
            continue
        if any(not item.collaborator and _native_id(item.session.event) == target_id for item in state.inputs):
            return state
    return None


def fence_participant_scope(scope_id: int) -> None:
    for active in _ACTIVE_PARTICIPANT_TURNS.values():
        snapshot = active.state.scope_policy
        if snapshot is not None and snapshot.scope_id == scope_id:
            active.state.accepting = False
            active.state.closed = True


async def _run_participant_turn(handler: _Handler, session: Session, ctx: Contexts, state: SteeringState) -> object:
    with steering_scope(state):
        try:
            return await handler(session, ctx)
        finally:
            try:
                await state.aclose()
            except Exception as exc:
                _LOGGER.warning(f"participant steering cleanup failed: {summarize_exception(exc)}")
            finally:
                active = _ACTIVE_PARTICIPANT_TURNS.get(state.scope)
                if active is not None and active.state is state:
                    _ACTIVE_PARTICIPANT_TURNS.pop(state.scope, None)


async def cancel_active_participant_turns() -> None:
    """Invalidate inherited scopes, then cancel and settle every unload-owned task."""
    global _UNLOAD_GENERATION
    _UNLOAD_GENERATION += 1
    active_turns = tuple(_ACTIVE_PARTICIPANT_TURNS.values())
    current_task = asyncio.current_task()
    queued_callers = {task for source in _SOURCES.values() for task in source.queued if task is not current_task}
    for queue in tuple(_PARTICIPANT_ADMISSIONS.values()):
        for admission in queue.waiting:
            admission.ready.set()
            if admission.caller is not None and admission.caller is not current_task:
                queued_callers.add(admission.caller)
    for active in active_turns:
        active.state.closed = True
        active.state.accepting = False
        if not active.task.done():
            active.task.cancel()
    for caller in queued_callers:
        caller.cancel()
    settling = {active.task for active in active_turns} | queued_callers
    if settling:
        await asyncio.gather(*settling, return_exceptions=True)


async def cancel_resumed_participant_turns(scope_id: int) -> None:
    """Cancel only this scope's isolated continuations and waiting answers."""
    from .steering import current_steering

    inherited = current_steering()
    caller = asyncio.current_task()
    owned = [active for active in tuple(_ACTIVE_PARTICIPANT_TURNS.values()) if active.resume_scope_id == scope_id]
    tasks = {active.task for active in owned if active.task is not caller}
    self_owned = {active.task for active in owned if active.state is inherited}
    for queue in tuple(_PARTICIPANT_ADMISSIONS.values()):
        tasks.update(
            item.caller
            for item in tuple(queue.waiting)
            if item.resume_scope_id == scope_id and item.caller is not None and item.caller is not caller
        )
    for active in owned:
        active.state.accepting = False
        active.state.closed = True
    for task in tasks - self_owned:
        if not task.done():
            task.cancel()
    settling = tasks - self_owned
    if settling:
        await asyncio.gather(*settling, return_exceptions=True)


def _release_admission(queue: _ParticipantAdmissionQueue, admission: _Admission) -> None:
    with suppress(ValueError):
        queue.waiting.remove(admission)
    if queue.waiting:
        queue.waiting[0].ready.set()


def steer_participant_turn(handler: _Handler) -> _Handler:
    """Merge eligible supplements before reserving a second group slot for a new turn."""

    @wraps(handler)
    async def wrapped(session: Session, ctx: Contexts) -> object:
        with watch_source_message(session) as source:
            if source.revoked:
                return BLOCK
            try:
                with source.track_caller() as caller:
                    async with AsyncExitStack() as slots:
                        return await enqueue(session, ctx, source, caller, slots)
            except asyncio.CancelledError:
                if source.revoked:
                    return BLOCK
                raise

    async def enqueue(
        session: Session, ctx: Contexts, source: _NativeSource, caller: asyncio.Task[Any], slots: AsyncExitStack,
    ) -> object:
        from .guardrails import guardrail_turn
        from .questions.runtime import current_question_resume

        resume = current_question_resume()
        admission_policy = ctx.get("$llm_chat_member_admission")
        resume_scope_id = resume.scope_id if resume is not None else None
        isolated = resume is not None or bool(
            admission_policy and (admission_policy.quoted_message_id or admission_policy.bot_rule),
        )
        scope = participant_scope(session)
        unload_generation = _UNLOAD_GENERATION
        queue = _PARTICIPANT_ADMISSIONS.setdefault(scope, _ParticipantAdmissionQueue())
        admission = _Admission(caller=caller, resume_scope_id=resume_scope_id)
        owned: _ActiveParticipantTurn | None = None
        reserved = False
        async with queue.lock:
            queue.waiting.append(admission)
            if queue.waiting[0] is admission:
                admission.ready.set()
        try:
            while True:
                await admission.ready.wait()
                if source.revoked:
                    return BLOCK
                if admission_policy is not None:
                    from .participation_admission import admission_current
                    if not await admission_current(session, admission_policy):
                        return BLOCK
                    if target_id := admission_policy.contribution_to:
                        peer = contribution_owner(session, admission_policy.policy, target_id)
                        if peer is not None and peer.receive_contribution(session, ctx, target_id=target_id):
                            await peer.flush()
                            return BLOCK
                        if not admission_policy.directed:
                            return BLOCK
                # The FIFO head stays reserved while waiting for group capacity.
                # A supplement never reserves a slot or bypasses an earlier isolated answer.
                if not reserved and scope not in _ACTIVE_PARTICIPANT_TURNS:
                    if not await slots.enter_async_context(guardrail_turn(session)):
                        return BLOCK
                    reserved = True
                    continue  # Policy and revocation can change while a slot is queued.
                async with queue.lock:
                    if source.revoked:
                        return BLOCK
                    if unload_generation != _UNLOAD_GENERATION:
                        raise asyncio.CancelledError("Participant steering plugin unloaded")
                    if queue.waiting[0] is not admission:
                        admission.ready.clear()
                        continue
                    active = _ACTIVE_PARTICIPANT_TURNS.get(scope)
                    if active is not None and active.task.done():
                        _ACTIVE_PARTICIPANT_TURNS.pop(scope, None)
                        active = None
                    if active is None:
                        if not reserved:
                            continue
                        state = SteeringState(session, ctx)
                        if admission_policy is not None:
                            state.scope_policy = admission_policy.policy
                        owner = asyncio.create_task(_run_participant_turn(handler, session, ctx, state))
                        owned = _ACTIVE_PARTICIPANT_TURNS[scope] = _ActiveParticipantTurn(
                            owner, state, resume_scope_id, isolated,
                        )
                        source.queued.discard(caller)
                        _release_admission(queue, admission)
                        received = False
                    else:
                        received = (
                            not isolated
                            and not active.isolated
                            and (admission_policy is None or active.state.scope_policy == admission_policy.policy)
                            and active.state.receive(session, ctx)
                        )
                        if received:
                            _release_admission(queue, admission)
                if owned is not None:
                    return await asyncio.shield(owned.task)
                assert active is not None
                if received:
                    await active.state.flush()
                    return BLOCK
                # The head retains its place while a sealed/full owner settles.
                # No scope admission lock or unrelated participant is held here.
                await asyncio.wait((active.task,))
        except asyncio.CancelledError:
            if owned is not None:
                if not owned.task.done():
                    owned.task.cancel()
                    await asyncio.gather(owned.task, return_exceptions=True)
                if owned.source_revoked:
                    return BLOCK
            raise
        finally:
            async with queue.lock:
                _release_admission(queue, admission)
                if not queue.waiting and scope not in _ACTIVE_PARTICIPANT_TURNS:
                    if _PARTICIPANT_ADMISSIONS.get(scope) is queue:
                        _PARTICIPANT_ADMISSIONS.pop(scope, None)

    return wrapped
