"""Per-participant FIFO admission into cooperative ordinary-chat generations."""

from __future__ import annotations

from typing import Any
import asyncio
from functools import wraps
from contextlib import suppress
from collections import deque
from dataclasses import field, dataclass
from collections.abc import Callable, Coroutine

from arclet.entari import Session
from arclet.letoderea import BLOCK
from arclet.entari.logger import log
from arclet.letoderea.context import Contexts

from .steering import SteeringState, ParticipantScope, steering_scope, participant_scope
from .core.errors import summarize_exception

_LOGGER = log.wrapper("[llm_chat]")
_Handler = Callable[[Session, Contexts], Coroutine[Any, Any, object]]


@dataclass(slots=True)
class _ActiveParticipantTurn:
    task: asyncio.Task[object]
    state: SteeringState
    resume_scope_id: int | None = None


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
_UNLOAD_GENERATION = 0


def participant_turn_active(platform: str, account_id: str, channel_id: str, user_id: str) -> bool:
    active = _ACTIVE_PARTICIPANT_TURNS.get((platform, account_id, channel_id, user_id))
    return active is not None and not active.task.done()

def participant_owner_accepts(session: Session, policy) -> bool:
    active = _ACTIVE_PARTICIPANT_TURNS.get(participant_scope(session))
    if active is None or active.task.done() or active.resume_scope_id is not None:
        return False
    state = active.state
    snapshot = getattr(state, "scope_policy", None)
    return bool(policy.participation != "directed" and state.accepting and not state.closed and not state.input_sealed
                and snapshot is not None and (snapshot.scope_id, snapshot.revision, snapshot.persona_key)
                == (policy.scope_id, policy.revision, policy.persona_key))


def fence_participant_scope(scope_id: int, *, platform_user_id: str | None = None) -> None:
    for active in tuple(_ACTIVE_PARTICIPANT_TURNS.values()):
        snapshot = getattr(active.state, "scope_policy", None)
        if snapshot is not None and snapshot.scope_id == scope_id and (
            platform_user_id is None or active.state.scope[3] == platform_user_id
        ):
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
    queued_callers: set[asyncio.Task[Any]] = set()
    for queue in tuple(_PARTICIPANT_ADMISSIONS.values()):
        for admission in queue.waiting:
            admission.ready.set()
            if admission.caller is not None and admission.caller is not asyncio.current_task():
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
    from .companion.runtime import current_companion_service

    runtime = current_companion_service()
    if runtime is not None:
        await runtime.dialogues.cancel_isolated(scope_id)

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
    """Append addressed input without canceling the owner or another participant."""

    @wraps(handler)
    async def wrapped(session: Session, ctx: Contexts) -> object:
        from .questions.runtime import current_question_resume

        resume = current_question_resume()
        admission_policy = ctx.get("$llm_chat_member_admission")
        resume_scope_id = resume.scope_id if resume is not None else None
        scope = participant_scope(session)
        unload_generation = _UNLOAD_GENERATION
        queue = _PARTICIPANT_ADMISSIONS.setdefault(scope, _ParticipantAdmissionQueue())
        admission = _Admission(caller=asyncio.current_task(), resume_scope_id=resume_scope_id)
        owner: asyncio.Task[object] | None = None
        async with queue.lock:
            queue.waiting.append(admission)
            if queue.waiting[0] is admission:
                admission.ready.set()
        try:
            while True:
                await admission.ready.wait()
                if admission_policy is not None:
                    from .participation_admission import admission_current
                    if not await admission_current(session, admission_policy):
                        return BLOCK
                async with queue.lock:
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
                        state = SteeringState(session, ctx)
                        if admission_policy is not None:
                            state.scope_policy = admission_policy.policy
                        owner = asyncio.create_task(_run_participant_turn(handler, session, ctx, state))
                        _ACTIVE_PARTICIPANT_TURNS[scope] = _ActiveParticipantTurn(owner, state, resume_scope_id)
                        _release_admission(queue, admission)
                        received = False
                    else:
                        received = (
                            resume_scope_id is None
                            and active.resume_scope_id is None
                            and active.state.receive(session, ctx)
                        )
                        if received:
                            _release_admission(queue, admission)
                if owner is not None:
                    return await asyncio.shield(owner)
                assert active is not None
                if received:
                    await active.state.flush()
                    return BLOCK
                # The head retains its place while a sealed/full owner settles.
                # No scope admission lock or unrelated participant is held here.
                await asyncio.wait((active.task,))
        except asyncio.CancelledError:
            if owner is not None and not owner.done():
                owner.cancel()
                await asyncio.gather(owner, return_exceptions=True)
            raise
        finally:
            async with queue.lock:
                _release_admission(queue, admission)
                if not queue.waiting and scope not in _ACTIVE_PARTICIPANT_TURNS:
                    if _PARTICIPANT_ADMISSIONS.get(scope) is queue:
                        _PARTICIPANT_ADMISSIONS.pop(scope, None)

    return wrapped
