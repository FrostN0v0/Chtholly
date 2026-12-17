"""Managed member-local workers for durable fact extraction only."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from datetime import datetime
from typing import TypeVar
from weakref import WeakKeyDictionary

from entari_plugin_database import get_session
from sqlalchemy.exc import OperationalError

from ..config import LLMChatConfig
from ..core.errors import summarize_exception
from ..group_knowledge.privacy import batch_group_scope, batch_sources_current
from ..persona.memory_context import load_evaluator_profile_facts
from ..persona.memory_update import prepare_memory_updates
from .evidence import enqueue_memory_evidence, enqueue_participant_memory_evidence
from .extraction import MemoryExtractionResult, run_memory_extraction
from .provenance import captured_sources
from .recovery import recover_interrupted_extractions, recover_unqueued_memory_evidence
from .sqlite import commit_memory_write, is_sqlite_busy
from .store import claim_memory_extraction, commit_memory_extraction, pending_memory_owners, release_memory_extraction
from .types import MemoryBatch, MemoryClaimDeferred

WarningSink = Callable[[str], object]
OwnerKey = tuple[str, str]
_T = TypeVar("_T")
_RETRY_INITIAL_SECONDS = 0.1
_RETRY_MAX_SECONDS = 5.0
_SHUTDOWN_RELEASE_ATTEMPTS = 2
_PENDING_EXTRACTIONS: set[asyncio.Task[None]] = set()
_WORKERS: dict[OwnerKey, asyncio.Task[None]] = {}
_DIRTY_OWNERS: set[OwnerKey] = set()
_GATES: WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Semaphore] = WeakKeyDictionary()
_DB_GATES: WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Lock] = WeakKeyDictionary()
_STOPPING = False


def _gate() -> asyncio.Semaphore:
    loop = asyncio.get_running_loop()
    gate = _GATES.get(loop)
    if gate is None:
        gate = asyncio.Semaphore(4)
        _GATES[loop] = gate
    return gate


def _db_gate() -> asyncio.Lock:
    # Don't let concurrent owners fill the shared connection pool with writers
    # waiting on the same SQLite file. Chat never acquires this lock.
    loop = asyncio.get_running_loop()
    gate = _DB_GATES.get(loop)
    if gate is None:
        gate = asyncio.Lock()
        _DB_GATES[loop] = gate
    return gate


async def _finish_on_cancel(operation: Awaitable[_T], warn: WarningSink) -> _T:
    """Observe the outcome of an in-flight write before compensating its claim."""
    task = asyncio.ensure_future(operation)
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        while not task.done():
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                continue
            except Exception:
                break
        if not task.cancelled() and (error := task.exception()) is not None:
            if not is_sqlite_busy(error) and not isinstance(error, MemoryClaimDeferred):
                warn(f"memory write failed during cancellation: {summarize_exception(error)}")
        raise


async def _retry_database(
    operation: Callable[[], Awaitable[_T]], warn: WarningSink, *, write: bool = False, attempts: int | None = None,
) -> _T:
    delay = _RETRY_INITIAL_SECONDS
    while True:
        try:
            if write:
                async with _db_gate():
                    return await _finish_on_cancel(operation(), warn)
            return await operation()
        except (OperationalError, MemoryClaimDeferred) as exc:
            if not is_sqlite_busy(exc) and not isinstance(exc, MemoryClaimDeferred):
                raise
            if attempts is not None:
                attempts -= 1
                if not attempts:
                    raise
        # Backoff owns neither a DB session nor the write gate. Keep the work
        # scheduled at a bounded rate even if no further messages arrive.
        await asyncio.sleep(delay)
        delay = min(delay * 2, _RETRY_MAX_SECONDS)


def _track(task: asyncio.Task[None]) -> None:
    _PENDING_EXTRACTIONS.add(task)
    task.add_done_callback(_PENDING_EXTRACTIONS.discard)


async def cancel_pending_extractions() -> None:
    """Cancel and await workers, enqueues and durable claim compensation."""
    global _STOPPING
    _STOPPING = True
    _DIRTY_OWNERS.clear()
    tasks = tuple(task for task in _PENDING_EXTRACTIONS if task is not asyncio.current_task())
    for task in tasks:
        task.cancel()
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)
    _WORKERS.clear()


async def _restore_cancelled(batch: MemoryBatch, warn: WarningSink) -> None:
    try:
        await _finish_on_cancel(_retry_database(
            lambda: release_memory_extraction(batch, "Memory extraction cancelled before commit", cancelled=True),
            warn, write=True, attempts=_SHUTDOWN_RELEASE_ATTEMPTS if _STOPPING else None,
        ), warn)
    except Exception as exc:
        # Disposal must not retry forever if another process keeps the DB locked.
        # Startup recovery can still find the exact durable, running claim.
        warn(f"memory cancellation could not restore claim before recovery: {summarize_exception(exc)}")


def _start_worker(config: LLMChatConfig, key: OwnerKey, warn: WarningSink) -> None:
    if _STOPPING:
        return
    _DIRTY_OWNERS.add(key)
    existing = _WORKERS.get(key)
    if existing is not None and not existing.done():
        return
    task = asyncio.create_task(_extract_pending(config, key, warn), name="llm-chat-memory-extractor")
    _WORKERS[key] = task
    _track(task)


async def _extract_pending(config: LLMChatConfig, key: OwnerKey, warn: WarningSink) -> None:
    batch: MemoryBatch | None = None

    async def claim() -> None:
        nonlocal batch
        batch = await claim_memory_extraction(
            *key, batch_size=config.memory.extraction.batch_size,
            model=config.memory.extraction.model or config.chat.model or "default",
        )

    try:
        await asyncio.sleep(config.memory.extraction.debounce_seconds)
        while not _STOPPING:
            _DIRTY_OWNERS.discard(key)
            await _retry_database(claim, warn, write=True)
            claimed = batch
            if claimed is None:
                if key in _DIRTY_OWNERS:
                    continue
                return

            try:
                async with _gate():
                    sources = captured_sources(claimed.episodes)
                    knowledge = batch_group_scope(sources)

                    async def allowed() -> bool:
                        if knowledge is not None and not config.group_knowledge.enabled:
                            return False
                        async with get_session() as db:
                            return await batch_sources_current(db, claimed.turn_ids, sources)

                    async def discard() -> None:
                        nonlocal batch
                        await commit_memory_extraction(claimed, MemoryExtractionResult(claimed.turn_ids, [], []))
                        batch = None

                    if not await allowed():
                        await _retry_database(discard, warn, write=True)
                        continue
                    facts = [] if knowledge is not None else await _retry_database(
                        lambda: load_evaluator_profile_facts(config, claimed.user_id, claimed.channel_id), warn,
                    )
                    result = await run_memory_extraction(
                        config, claimed.persona_prompt, facts, claimed.episodes, claimed.channel_id,
                    )
                    if result is None:
                        raise ValueError("Extractor returned invalid or incomplete memory evidence")
                    if knowledge is not None and not await allowed():
                        await _retry_database(discard, warn, write=True)
                        continue
                    # Preparation reads the database before it calls the embedding provider.
                    prepared = await _retry_database(
                        lambda: prepare_memory_updates(config, claimed.user_id, claimed.channel_id, result), warn,
                    )

                async def commit() -> None:
                    nonlocal batch
                    await commit_memory_extraction(claimed, result, memory=prepared)
                    batch = None

                # Retry the transaction with the same lease and prepared result,
                # never the external model request that produced it.
                await _retry_database(commit, warn, write=True)
            except Exception as exc:
                error = summarize_exception(exc)
                warn(f"memory extraction failed: {error}")

                async def release() -> None:
                    nonlocal batch
                    await release_memory_extraction(claimed, error)
                    batch = None

                await _retry_database(release, warn, write=True)
                return
    except asyncio.CancelledError:
        if batch is not None:
            await _restore_cancelled(batch, warn)
        raise
    except Exception as exc:
        warn(f"memory evidence processing failed: {summarize_exception(exc)}")
    finally:
        if _WORKERS.get(key) is asyncio.current_task():
            _WORKERS.pop(key, None)
            if key in _DIRTY_OWNERS and not _STOPPING:
                _start_worker(config, key, warn)


def _schedule_evidence(
    config: LLMChatConfig, turn_id: int, persist: Callable[[], Awaitable[bool | int]], warn: WarningSink,
) -> None:
    if _STOPPING:
        return

    async def enqueue() -> None:
        try:
            await _retry_database(persist, warn, write=True)
            for key in await _retry_database(lambda: pending_memory_owners(turn_id=turn_id), warn):
                _start_worker(config, key, warn)
        except Exception as exc:
            warn(f"memory evidence enqueue failed: {summarize_exception(exc)}")

    _track(asyncio.create_task(enqueue(), name="llm-chat-memory-evidence"))


def schedule_memory_extraction(
    config: LLMChatConfig,
    *,
    turn_id: int,
    user_id: str,
    channel_id: str,
    persona_prompt: str,
    warn: WarningSink,
) -> None:
    """Enqueue an immutable finalized interaction without blocking its reply."""
    _schedule_evidence(config, turn_id, lambda: enqueue_memory_evidence(
        turn_id=turn_id, user_id=user_id, channel_id=channel_id,
        persona_prompt=persona_prompt, model=config.memory.extraction.model or config.chat.model or "default",
    ), warn)


def schedule_participant_memory_extraction(
    config: LLMChatConfig,
    *,
    turn_id: int,
    persona_prompt: str,
    warn: WarningSink,
) -> None:
    """Dispatch only eligible real authors of a finalized multi-member turn."""
    _schedule_evidence(config, turn_id, lambda: enqueue_participant_memory_evidence(
        turn_id=turn_id, persona_prompt=persona_prompt, model=config.memory.extraction.model or config.chat.model or "default",
    ), warn)


async def resume_memory_extractions(config: LLMChatConfig, warn: WarningSink) -> None:
    """Startup recovery after the parent has committed the product migration."""
    global _STOPPING
    if any(not task.done() for task in _PENDING_EXTRACTIONS):
        raise RuntimeError("Cannot recover memory claims while extraction workers are active")
    async with get_session() as db:
        await recover_interrupted_extractions(db, datetime.utcnow())
        await commit_memory_write(db)
    await recover_unqueued_memory_evidence(config.memory.extraction.model or config.chat.model or "default")
    _STOPPING = False
    for key in await pending_memory_owners():
        _start_worker(config, key, warn)
