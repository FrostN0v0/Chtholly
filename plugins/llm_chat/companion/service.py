"""Native, database-owned lifecycle for opt-in autonomous companionship."""

from __future__ import annotations

from copy import deepcopy
import math
from typing import Any
import asyncio
from datetime import UTC, datetime, timedelta
from dataclasses import field, dataclass
from collections.abc import Mapping, Callable, Iterable, Sequence, Awaitable

from satori import Channel, ChannelType
from launart import Launart, Service
from sqlalchemy import select
from arclet.entari import Session
from launart.status import Phase
from arclet.entari.logger import log
from entari_plugin_database import get_session
from arclet.letoderea.context import Contexts

from utils.sqlite_errors import sqlite_error_label
from utils.companion_core import ReflectionProposal, next_review_at

from . import store, dialogue_store
from .types import ReviewClaim, CompanionConflict
from .models import ContactReview, CompanionContact
from ..scope_policy_models import ScopePolicy
from ..config import LLMChatConfig
from ..models import AgentTurn, ChatScope, ContextSession, ScopePersonaSelection
from .context import companion_limits
from .accounts import AccountAvailability
from .internal import settle_owned, run_reflection
from .scope_kinds import bind_scope_channel
from ..personality import persona_scope_lock, resolve_scope_persona
from ..scope_policy_store import rebind_scope_persona
from .participants import current_companion_participants
from .opportunities import build_opportunity
from ..channel_turns import participant_turn_active
from .decision_audit import ContactDecision, persist_review_decision
from ..session_manager import finish_turn, scope_identity
from .dialogue_manager import DialogueBatch, DialogueManager, DialogueOutcome
from .dialogue_session import host_dialogue_session
from ..agent_turn_setup import PreparedAgentTurn
from .dialogue_execution import run_dialogue_batch

_LOGGER = log.wrapper("[llm_chat.companion]")
AccountKey = tuple[str, str]


def _now() -> datetime:
    return datetime.now(UTC)


def _key(account: Any) -> AccountKey:
    return str(account.platform), str(account.self_id)


@dataclass(slots=True)
class _Worker:
    scope: ChatScope
    account: Any
    review: ReviewClaim
    input_revision: int
    task: asyncio.Task[None] | None = None
    members: frozenset[str] = field(default_factory=frozenset)
    snapshot_loaded: bool = False
    review_committing: bool = False
    stopped: bool = False


class CompanionService(Service):
    id = "llm_chat.companion.service"

    def __init__(
        self,
        config: LLMChatConfig,
        tool_schemas: Sequence[Mapping[str, object]] = (),
        *,
        accounts: Callable[[], Iterable[Any]] | None = None,
        reflection: Callable[..., Awaitable[ReflectionProposal]] | None = None,
        runner: Callable[..., Awaitable[str]] | None = None,
        clock: Callable[[], datetime] = _now,
        dialogue_runner: Callable[[DialogueBatch], Awaitable[DialogueOutcome]] | None = None,
        concurrency: int = 2,
    ) -> None:
        super().__init__()
        self.config = config
        self.tool_schemas = tuple(tool_schemas)
        self._accounts_provider = accounts
        self._reflection = reflection or run_reflection
        self._runner = runner
        self._clock = clock
        self._capacity = max(1, min(4, concurrency))
        self._accounts: dict[AccountKey, Any] = {}
        self._availability = AccountAvailability()
        self._workers: dict[int, _Worker] = {}
        self._input_revisions: dict[tuple[str, str, str], int] = {}
        self._wake = asyncio.Event()
        self._loop: asyncio.Task[None] | None = None
        self._startup: asyncio.Task[None] | None = None
        self._started = False
        self._closed = False
        self._start_lock = asyncio.Lock()
        self._close_lock = asyncio.Lock()
        self._claim_lock = asyncio.Lock()
        self.dialogues = DialogueManager(
            config,
            dialogue_runner or self._run_dialogue,
            clock=clock,
            session_factory=lambda: get_session(),
            restore_session=self._restore_dialogue_session,
        )

    async def _run_dialogue(self, batch: DialogueBatch) -> DialogueOutcome:
        if not await self._availability.online(batch.account, fresh=True):
            return DialogueOutcome(status="cancelled")
        return await run_dialogue_batch(
            self.config, batch, tool_schemas=self.tool_schemas, clock=self._clock, runner=self._runner
        )

    async def _restore_dialogue_session(self, scope: ChatScope) -> Session | None:
        self._refresh_accounts()
        account = self._accounts.get((scope.platform, scope.account_id))
        if account is None or not await self._availability.online(account, fresh=True):
            return None
        channel = await account.protocol.channel_get(scope.channel_id)
        if not isinstance(channel, Channel):
            raise ValueError("Companion channel lookup did not return a native channel")
        await bind_scope_channel(scope, channel, session_factory=lambda: get_session())
        return host_dialogue_session(account, scope, channel)

    async def admit_dialogue(self, session: Session, ctx: Contexts, *, directed: bool) -> bool:
        if self._closed:
            return False
        await self.start()
        resolved = await dialogue_store.resolve_scope(scope_identity(session), session_factory=lambda: get_session())
        if resolved is None:
            return False
        self._accounts[_key(session.account)] = session.account
        await bind_scope_channel(resolved[0], session.channel, session_factory=lambda: get_session())
        return await self.dialogues.admit(session, ctx, directed=directed)

    async def revise_dialogue(
        self, session: Session, ctx: Contexts, *, deleted: bool = False, directed: bool = False
    ) -> None:
        await self.dialogues.revise(session, ctx, deleted=deleted, directed=directed)

    @property
    def required(self) -> set[str]:
        return {"database/sqlalchemy"}

    @property
    def stages(self) -> set[Phase]:
        return {"preparing", "blocking", "cleanup"}

    def wake(self) -> None:
        if not self._closed:
            self._wake.set()
            self.dialogues.wake()

    @staticmethod
    def _stop(worker: _Worker) -> None:
        if worker.stopped:
            return
        worker.stopped = True
        if worker.task is not None and not worker.task.done():
            worker.task.cancel()

    def account_update(self, account: Any) -> None:
        if self._closed:
            return
        key = _key(account)
        previous = self._accounts.get(key)
        if previous is not None and previous is not account:
            for worker in tuple(self._workers.values()):
                if worker.account is previous:
                    self._stop(worker)
        self._accounts[key] = account
        self._availability.clear()
        self.wake()

    def interrupt_input(self, session: Session) -> None:
        """Fence review ideas and only the host opportunity, never member FIFO or ask."""
        key = _key(session.account)
        channel_id = str(session.channel.id)
        scope_key = (*key, channel_id)
        self._input_revisions[scope_key] = self._input_revisions.get(scope_key, 0) + 1
        self.dialogues.fence_host_input(scope_key)
        for worker in tuple(self._workers.values()):
            if _key(worker.account) == key and worker.scope.channel_id == channel_id:
                self._stop(worker)

    async def settle_input_fence(self, session: Session) -> None:
        """Drain the fenced opportunity's existing send settlement before real input."""
        await self.dialogues.settle_host_input((*_key(session.account), str(session.channel.id)))

    async def cancel_scope(self, scope_id: int) -> None:
        worker = self._workers.get(scope_id)
        if worker is not None:
            self._stop(worker)
        await self.dialogues.cancel_scope(scope_id)
        # Cancellation is immediate; draining here under a persona lock would deadlock preparation.
        self.wake()

    async def start(self) -> None:
        async with self._start_lock:
            if self._started or self._closed:
                return
            self._startup = asyncio.create_task(self._initialize(), name="companion-startup")
            try:
                await self._startup
            finally:
                self._startup = None

    async def _initialize(self) -> None:
        await store.initialize_store(now=self._clock())
        await self._recover_native_turns()
        await self.dialogues.start()
        if self._closed:
            return
        self._started = True
        self._loop = asyncio.create_task(self._run_loop(), name="companion-wakeup-loop")
        self.wake()

    async def _recover_native_turns(self) -> None:
        """Close abandoned internal audit rows without replaying generation or transport."""
        moment = self._clock().astimezone(UTC).replace(tzinfo=None)
        abandoned: list[int] = []
        async with get_session() as db:
            rows = (
                await db.execute(
                    select(AgentTurn, ContextSession)
                    .join(ContextSession, ContextSession.id == AgentTurn.session_id)
                    .where(
                        AgentTurn.status == "running", ContextSession.purpose.in_(("companion", "companion_reflection"))
                    )
                )
            ).all()
            for turn, context in rows:
                if context.scope_id in self._workers:
                    continue
                if (context.purpose, turn.trigger_kind) == ("companion_reflection", "reflection"):
                    live = await db.scalar(
                        select(ContactReview.lease_token)
                        .where(
                            ContactReview.scope_id == context.scope_id,
                            ContactReview.status == "active",
                            ContactReview.lease_deadline > moment,
                        )
                        .limit(1)
                    )
                elif (context.purpose, turn.trigger_kind) == ("companion", "autonomous"):
                    live = await db.scalar(
                        select(CompanionContact.attempt_ref)
                        .where(
                            CompanionContact.scope_id == context.scope_id,
                            CompanionContact.status == "active",
                            CompanionContact.lease_deadline > moment,
                        )
                        .limit(1)
                    )
                else:
                    continue
                if live is None:
                    abandoned.append(turn.id)
        for turn_id in abandoned:
            await finish_turn(turn_id, status="cancelled")

    async def _repair_personas(self) -> None:
        async with get_session() as db:
            rows = (
                await db.execute(
                    select(ScopePolicy.scope_id, ScopePolicy.persona_key, ScopePersonaSelection.persona_key)
                    .outerjoin(ScopePersonaSelection, ScopePersonaSelection.scope_id == ScopePolicy.scope_id)
                    .where(ScopePolicy.proactive_contact.is_(True))
                )
            ).all()
        for scope_id, previous, selected in rows:
            effective = selected if selected in self.config.persona.personas else self.config.persona.default_persona
            invalid_selection = selected is not None and selected not in self.config.persona.personas
            if previous == effective and not invalid_selection:
                continue
            async with persona_scope_lock(scope_id):
                persona = await resolve_scope_persona(self.config, scope_id)
                policy = await store.get_scope_policy(scope_id, session_factory=get_session)
                async with get_session() as db:
                    selection = await db.get(ScopePersonaSelection, scope_id)
                invalid_selection = selection is not None and selection.persona_key not in self.config.persona.personas
                if policy.persona_key == persona.key and not invalid_selection:
                    continue
                worker = self._workers.get(scope_id)
                if worker is not None:
                    self._stop(worker)
                await rebind_scope_persona(
                    scope_id, persona.key, now=self._clock(), explicit_persona=invalid_selection,
                )

    def _refresh_accounts(self) -> None:
        if self._accounts_provider is None:
            return
        current = {_key(account): account for account in self._accounts_provider()}
        for worker in tuple(self._workers.values()):
            if current.get(_key(worker.account)) is not worker.account:
                self._stop(worker)
        self._accounts = current

    def _owned_current(self, worker: _Worker) -> bool:
        scope = worker.scope
        revision = self._input_revisions.get((scope.platform, scope.account_id, scope.channel_id), 0)
        return not self._closed and not worker.stopped and revision == worker.input_revision

    async def _review_current(self, worker: _Worker) -> bool:
        if not self._owned_current(worker):
            return False
        if worker.review_committing:
            mode = await store.get_scope_policy(worker.scope.id)
            if (mode.proactive_contact, mode.persona_key, mode.revision, mode.context_revision) != (
                True,
                worker.review.persona_key,
                worker.review.policy_revision,
                worker.review.context_revision,
            ):
                return False
            members = await store.read_members(
                worker.scope.id,
                worker.review.persona_key,
                now=self._clock(),
                member_idle_days=companion_limits(self.config).member_idle_days,
            )
            return self._owned_current(worker) and worker.members.issubset({member.member_ref for member in members})
        try:
            snapshot = await store.load_reflection(
                worker.review,
                now=self._clock(),
                member_idle_days=companion_limits(self.config).member_idle_days,
            )
        except CompanionConflict:
            return False
        if worker.snapshot_loaded and not worker.members.issubset({member.member_ref for member in snapshot.members}):
            return False
        return self._owned_current(worker)

    async def _reconcile_workers(self) -> None:
        for worker in tuple(self._workers.values()):
            if worker.stopped or worker.task is None or worker.task.done():
                continue
            valid = await self._review_current(worker)
            if valid:
                valid = await self._availability.online(worker.account)
            if not valid:
                self._stop(worker)

    async def claim_ready(self) -> None:
        """Use native status probes only after discovering an enabled due scope."""
        if self._closed or not self._started:
            return
        async with self._claim_lock:
            await self._repair_personas()
            await self._reconcile_workers()
            capacity = self._capacity - len(self._workers)
            if capacity <= 0 or self._closed:
                return
            due = await store.due_scopes(now=self._clock(), limit=100)
            if not due:
                return
            self._refresh_accounts()
            limits = companion_limits(self.config)
            lease_seconds = max(180, math.ceil(limits.request_timeout) + 120)
            for mode in due:
                if capacity <= 0 or self._closed:
                    break
                if mode.scope_id in self._workers or self.dialogues.active(mode.scope_id):
                    continue
                async with get_session() as db:
                    scope = await db.get(ChatScope, mode.scope_id)
                if scope is None:
                    continue
                account = self._accounts.get((scope.platform, scope.account_id))
                if account is None:
                    continue
                members = await store.read_members(
                    scope.id, mode.persona_key, now=self._clock(), member_idle_days=limits.member_idle_days
                )
                if any(
                    participant_turn_active(scope.platform, scope.account_id, scope.channel_id, member.platform_user_id)
                    for member in members
                ):
                    continue
                if not await self._availability.online(account):
                    continue
                input_revision = self._input_revisions.get((scope.platform, scope.account_id, scope.channel_id), 0)
                claim = await store.claim_review(
                    scope.id,
                    mode.persona_key,
                    now=self._clock(),
                    lease_seconds=lease_seconds,
                    daily_limit=limits.daily_reflections,
                )
                if claim is None:
                    continue
                worker = _Worker(scope, account, claim, input_revision)
                task = asyncio.create_task(self._run_claim(worker), name=f"companion-{scope.id}")
                worker.task = task
                self._workers[scope.id] = worker
                task.add_done_callback(lambda done, owned=worker: self._finished(owned, done))
                capacity -= 1

    def _finished(self, worker: _Worker, task: asyncio.Task[None]) -> None:
        if self._workers.get(worker.scope.id) is worker:
            self._workers.pop(worker.scope.id, None)
        if not task.cancelled():
            try:
                task.result()
            except Exception as exc:
                _LOGGER.warning(f"companion worker failed: {type(exc).__name__}")
        self.wake()

    async def _run_claim(self, worker: _Worker) -> None:
        claim = worker.review
        config = deepcopy(self.config)
        limits = companion_limits(config)
        review_finished = False
        failure = "reflection_failed"
        decision = ContactDecision()
        try:
            snapshot = await store.load_reflection(
                claim,
                now=self._clock(),
                member_idle_days=limits.member_idle_days,
            )
            worker.members = frozenset(member.member_ref for member in snapshot.members)
            worker.snapshot_loaded = True
            if any(
                participant_turn_active(
                    worker.scope.platform,
                    worker.scope.account_id,
                    worker.scope.channel_id,
                    member.platform_user_id,
                )
                for member in snapshot.members
            ):
                failure = "reflection_interrupted"
                decision.set("interrupted", "participant_active", at=self._clock())
                return
            if not await self._review_current(worker):
                decision.set("blocked", "policy_changed", at=self._clock())
                raise CompanionConflict("Companion reflection was revoked before generation")
            if not await self._availability.online(worker.account):
                decision.set("blocked", "account_unavailable", at=self._clock())
                raise CompanionConflict("Companion reflection was revoked before generation")
            native_session = await self._restore_dialogue_session(worker.scope)
            if native_session is None:
                decision.set("blocked", "account_unavailable", at=self._clock())
                return
            proposal = await asyncio.wait_for(
                self._reflection(
                    config=config,
                    scope=worker.scope,
                    claim=claim,
                    snapshot=snapshot,
                    limits=limits,
                    now=self._clock(),
                    tool_schemas=self.tool_schemas,
                    is_private=native_session.channel.type == ChannelType.DIRECT,
                ),
                timeout=limits.request_timeout + 30,
            )
            if not isinstance(proposal, ReflectionProposal):
                raise TypeError("Companion reflection must return a validated ReflectionProposal")
            if not await self._review_current(worker):
                decision.set("blocked", "policy_changed", at=self._clock())
                raise CompanionConflict("Companion reflection changed before state commit")
            committed_at = self._clock()
            worker.review_committing = True
            committed = await store.finish_review(
                claim,
                proposal,
                now=committed_at,
                next_review_at=next_review_at(committed_at, proposal.review_after_minutes, limits=limits),
            )
            review_finished = committed is not None
            if not review_finished:
                decision.set("blocked", "state_not_committed", at=self._clock())
                return
            if self._closed or worker.stopped:
                decision.set("interrupted", "service_stopped", at=self._clock())
                return
            if proposal.contact is None:
                decision.set("not_proposed", "no_contact_proposed", at=self._clock())
                return
            current = await store.get_scope_policy(claim.scope_id)
            if (current.proactive_contact, current.persona_key, current.revision, current.context_revision) != (
                True,
                claim.persona_key,
                claim.policy_revision,
                claim.context_revision,
            ):
                decision.set("blocked", "policy_changed", at=self._clock())
                return
            queued = await self.dialogues.offer_opportunity(
                claim.scope_id,
                build_opportunity(committed, proposal.contact),
                session=native_session,
                key=committed.review_ref,
            )
            decision.set(
                "queued" if queued else "blocked",
                "dialogue_opportunity_queued" if queued else "dialogue_opportunity_pending",
                at=self._clock(),
            )
        except asyncio.CancelledError:
            failure = "reflection_interrupted"
            if decision.status != "queued":
                decision.set("interrupted", "reflection_interrupted", at=self._clock())
            raise
        except Exception as exc:
            failure = type(exc).__name__
            if decision.status == "failed":
                decision.set("failed", failure, at=self._clock())
            _LOGGER.warning(f"companion scope execution failed: {failure}")
        finally:

            async def audit_decision() -> None:
                try:
                    await persist_review_decision(claim, decision, now=self._clock(), session_factory=get_session)
                except Exception as exc:
                    _LOGGER.warning(f"companion decision audit failed: {type(exc).__name__}")

            try:
                if not review_finished:
                    now = self._clock()
                    retry = (
                        now + timedelta(minutes=1)
                        if failure == "reflection_interrupted"
                        else next_review_at(
                            now,
                            limits.reflection_interval_minutes,
                            limits=limits,
                        )
                    )
                    await settle_owned(store.fail_review(claim, now=now, retry_at=retry, reason=failure))
            finally:
                await settle_owned(audit_decision())

    async def record_chat(self, session: Session, prepared: PreparedAgentTurn) -> None:
        """Record completed actual-author evidence under the captured scope policy."""
        access = prepared.agent_access
        participants = current_companion_participants()
        if (
            self._closed
            or not prepared.scope_policy.proactive_contact
            or (access.trigger_kind != "message" and participants is None)
            or not access.turn_id
        ):
            return
        async with persona_scope_lock(access.scope_id):
            current = await store.get_scope_policy(access.scope_id)
            if (current.proactive_contact, current.persona_key, current.revision) != (
                True,
                prepared.persona.key,
                prepared.scope_policy.revision,
            ):
                return
            async with get_session() as db:
                scope = await db.get(ChatScope, access.scope_id)
                turn = await db.get(AgentTurn, access.turn_id)
            if (
                scope is None
                or (scope.platform, scope.account_id, scope.channel_id)
                != (
                    *_key(session.account),
                    str(session.channel.id),
                )
                or turn is None
                or turn.status not in {"completed", "silent", "declined"}
                or turn.finished_at is None
            ):
                return
            if participants is None:
                sources = ((session, access.user_id, str(session.user.name or "")),)
            else:
                sources = tuple(
                    (source, identity.user_id, identity.display_name)
                    for source, identity in participants.evidence_members()
                )
            member = None
            for source, user_id, display_name in sources:
                member = await store.record_chat(
                    access.scope_id,
                    prepared.persona.key,
                    user_id=user_id,
                    platform_user_id=str(source.user.id),
                    display_name=display_name,
                    turn_id=access.turn_id,
                    now=self._clock(),
                    expected_revision=prepared.scope_policy.revision,
                )
        if member is not None:
            current = await store.get_scope_policy(access.scope_id)
            worker = self._workers.get(access.scope_id)
            if worker is not None:
                claim = worker.review
                if (claim.persona_key, claim.policy_revision, claim.context_revision) != (
                    current.persona_key,
                    current.revision,
                    current.context_revision,
                ):
                    self._stop(worker)
            self.wake()

    async def _run_loop(self) -> None:
        while not self._closed:
            await self._wake.wait()
            self._wake.clear()
            try:
                await store.recover_stale(now=self._clock())
                await self._recover_native_turns()
                await self.claim_ready()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                _LOGGER.warning(f"companion wakeup failed: {sqlite_error_label(exc)}")

    async def drain(self) -> None:
        """Wait only for finite work already owned, not the heartbeat loop."""
        tasks = tuple(worker.task for worker in self._workers.values() if worker.task is not None)
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        await self.dialogues.drain()

    async def aclose(self) -> None:
        async with self._close_lock:
            if self._closed:
                return
            self._closed = True
            self._wake.set()
            await self.dialogues.aclose()
            for task in (self._startup, self._loop):
                if task is not None:
                    task.cancel()
                    await settle_owned(asyncio.gather(task, return_exceptions=True))
            for worker in tuple(self._workers.values()):
                self._stop(worker)
            await settle_owned(self.drain())
            self._workers.clear()
            self._accounts.clear()
            self._input_revisions.clear()
            self._availability.clear()

    async def launch(self, manager: Launart) -> None:
        async with self.stage("preparing"):
            database = manager.get_component("database/sqlalchemy")
            if self._accounts_provider is None:
                self._accounts_provider = lambda: manager.get_component("entari.service").accounts.values()
        async with self.stage("blocking"):
            await database.status.wait_for("blocking")
            from ..agent_runtime import initialize_agent_store

            await initialize_agent_store()
            await self.start()
            await manager.status.wait_for_sigexit()
        async with self.stage("cleanup"):
            await self.aclose()
