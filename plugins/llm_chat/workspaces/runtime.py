"""Own isolated execution, per-job capabilities and origin-only completion delivery."""

from __future__ import annotations

import asyncio
import sqlite3
from contextvars import Context
from dataclasses import dataclass, field
from pathlib import Path
from time import monotonic, time
from typing import Any
from collections.abc import Awaitable, Callable

from utils.topic_workspace.docker import DockerLimits, DockerWorkspace, WorkspaceCleanupError
from utils.topic_workspace.protocol import (
    JOB_REF, MAX_OUTPUT_BYTES, MAX_PROMPT_BYTES, MAX_SOURCE_BYTES, WorkspaceError, decode, valid_path, validate_files,
)
from utils.topic_workspace.publication import PublicationGateway
from utils.topic_workspace.relay_grant import RelayGrant
from utils.topic_workspace.store import Job, WorkspaceKey, WorkspaceStore

from .settings import WorkspaceSettings

Complete = Callable[[Job, str, list[str]], Awaitable[str]]
BeforeNotice = Callable[[], Awaitable[None]]
SendNotice = Callable[[BeforeNotice], Awaitable[bool]]
PrepareNotice = Callable[[Job], Awaitable[SendNotice | None]]


@dataclass(slots=True)
class _Running:
    port: int
    stop: asyncio.Event = field(default_factory=asyncio.Event)
    live: bool = False
    prevent_notice: bool = False


class WorkspaceRuntime:
    def __init__(self, settings: WorkspaceSettings, root: Path, complete: Complete, warn: Callable[[str], object]) -> None:
        self.settings = settings
        self.capacity = settings.data_mb * 1024 * 1024
        self.store = WorkspaceStore(root, self.capacity, settings.retention_days)
        self.gateway = PublicationGateway(settings.publish_domain, settings.publish_ports)
        self.complete = complete
        self.warn = warn
        self.backend: DockerWorkspace | None = None
        self.backend_error = "The Linux workspace backend is unavailable"
        self.ready = False
        self.closed = False
        self.lock = asyncio.Lock()
        self.admission = asyncio.Lock()
        self.wake = asyncio.Event()
        self.loop: asyncio.Task[None] | None = None
        self.work: dict[str, tuple[_Running, asyncio.Task[None]]] = {}
        self.notice_preparers: dict[str, PrepareNotice] = {}
        self.notices: dict[str, asyncio.Task[None]] = {}
        self.withdrawn: dict[tuple[str, str, str, str], None] = {}

    async def _db(self, fn: Callable[..., Any], *args: object) -> Any:
        try:
            return await asyncio.to_thread(fn, *args)
        except sqlite3.Error as error:
            self.warn(f"workspace database operation failed: {type(error).__name__}")
            raise WorkspaceError("The workspace state database is unavailable") from None

    async def start(self) -> None:
        async with self.lock:
            if self.ready or self.closed:
                return
            try:
                self.store.acquire()
            except (OSError, sqlite3.Error):
                raise WorkspaceError("The workspace state directory is unavailable") from None
            try:
                namespace = await self._db(self.store.initialize)
                await self._db(self.store.recover)
                limits = DockerLimits(self.settings.image, self.settings.runtime, self.settings.memory_mb,
                                      self.settings.cpus, self.capacity)
                backend = DockerWorkspace(limits, namespace, socket_path=self.settings.docker_socket)
                try:
                    if not limits.image:
                        raise WorkspaceError("No local Docker workspace image is configured")
                    await backend.cleanup()
                    await backend.probe()
                except (WorkspaceError, OSError, ValueError) as error:
                    self.backend_error = str(error) if isinstance(error, WorkspaceError) else "The workspace backend is unavailable"
                    self.warn(self.backend_error)
                else:
                    self.backend = backend
                    if self.settings.publish_domain:
                        try:
                            await self.gateway.open(self.settings.publish_bind, self.settings.publish_port, self._proxy)
                        except WorkspaceError as error:
                            self.warn(str(error))
                self.ready = True
                self.loop = asyncio.create_task(self._supervise(), name="llm-chat-workspaces", context=Context())
            except BaseException:
                self.store.release()
                raise

    async def _ensure(self, *, executable: bool = False) -> None:
        await self.start()
        if self.closed:
            raise WorkspaceError("The workspace service is closed")
        if executable and self.backend is None:
            raise WorkspaceError(self.backend_error)

    async def submit(
        self, owner: WorkspaceKey, source: str, language: str, port: int, relay: bool, timeout_seconds: int,
        native_message: str, notice: PrepareNotice | None, *, source_messages: tuple[str, ...] = (),
    ) -> dict[str, Any]:
        await self._ensure(executable=True)
        limits = self.settings
        cap = limits.max_service_seconds if port else limits.job_timeout_seconds
        max_source = MAX_PROMPT_BYTES if language == "delegate" else MAX_SOURCE_BYTES
        if language not in {"sh", "py", "delegate"} or not source.strip() or len(source.encode("utf-8", "replace")) > max_source or "\x00" in source:
            raise WorkspaceError("Workspace source or delegated task is empty or exceeds its limit")
        if type(port) is not int or port < 0 or (port and port not in self.gateway.ports):
            raise WorkspaceError("That TCP port is not authorized for workspace publication")
        if port and self.gateway.runner is None:
            raise WorkspaceError("The separate workspace publication gateway is unavailable")
        if type(timeout_seconds) is not int or not 0 <= timeout_seconds <= cap:
            raise WorkspaceError(f"Workspace deadline cannot exceed {cap} seconds")
        if (relay or language == "delegate") and not limits.relay_model:
            raise WorkspaceError("No server-side model is authorized for workspace relay or delegation")
        origin = owner.platform, owner.account, owner.channel
        sources = (native_message, *source_messages)
        async with self.admission:
            if self.closed or any((*origin, message) in self.withdrawn for message in sources):
                raise WorkspaceError("The original workspace request is no longer active")
            enqueue = asyncio.create_task(self._db(
                self.store.submit, owner, language, source, port, relay or language == "delegate",
                timeout_seconds or cap, native_message, notice is not None, limits.max_pending_jobs,
                source_messages,
            ))
            try:
                ref = await asyncio.shield(enqueue)
            except asyncio.CancelledError:
                # The SQLite request may already have committed, but cannot be claimed under this lock.
                [committed] = await asyncio.gather(enqueue, return_exceptions=True)
                if isinstance(committed, str):
                    await self._db(self.store.cancel, owner, committed)
                raise
            if self.closed or any((*origin, message) in self.withdrawn for message in sources):
                await self._db(self.store.cancel, owner, ref)
                raise WorkspaceError("The original workspace request is no longer active")
            if notice is not None:
                self.notice_preparers[ref] = notice
            self.wake.set()
            return {"job_ref": ref, "status": "queued"}

    async def upload(self, owner: WorkspaceKey, path: str, data: bytes) -> None:
        await self._ensure(executable=True)
        if len(data) > self.capacity or not valid_path(path):
            raise WorkspaceError("Use an ordinary relative filename within the workspace storage limit")
        await self._db(self.store.upload, owner, path, data)

    async def status(self, owner: WorkspaceKey, ref: str) -> dict[str, Any]:
        await self._ensure()
        if not ref:
            return {"jobs": await self._db(self.store.recent, owner)}
        self._validate_ref(ref)
        return await self._db(self.store.status, owner, ref)

    async def source_files(self, owner: WorkspaceKey, paths: list[str]) -> dict[str, Any]:
        await self._ensure()
        if not 1 <= len(paths) <= 8 or not all(valid_path(path) for path in paths) or len(set(paths)) != len(paths):
            raise WorkspaceError("Select one to eight unique workspace filenames")
        return {"source_files": await self._db(self.store.source_files, owner, paths)}

    @staticmethod
    def _validate_ref(ref: str) -> None:
        if not JOB_REF.fullmatch(ref):
            raise WorkspaceError("This workspace job is unavailable in your current topic")

    def _stop(self, ref: str, *, quiet: bool = False) -> None:
        self.gateway.revoke(ref, finished=True)
        if quiet:
            self.notice_preparers.pop(ref, None)
        if quiet and (notice := self.notices.get(ref)) is not None:
            notice.cancel()
        if ref in self.work:
            running, _ = self.work[ref]
            running.live = False
            running.prevent_notice = running.prevent_notice or quiet
            running.stop.set()

    async def cancel(self, owner: WorkspaceKey, ref: str) -> dict[str, Any]:
        await self._ensure()
        self._validate_ref(ref)
        status = await self._db(self.store.cancel, owner, ref)
        if status == "cancelled":
            self._stop(ref, quiet=True)
        elif status == "timed_out":
            self._stop(ref)
            self._schedule_notice(ref)
        self.wake.set()
        return {"job_ref": ref, "status": status}

    async def withdraw(self, platform: str, account: str, channel: str, native_message: str) -> None:
        if self.closed or not self.ready:
            return
        origin = platform, account, channel, native_message
        self.withdrawn[origin] = None
        if len(self.withdrawn) > 1024:
            del self.withdrawn[next(iter(self.withdrawn))]
        for ref in await self._db(self.store.withdraw, *origin):
            self._stop(ref, quiet=True)

    async def publish(self, owner: WorkspaceKey, ref: str, ttl: int) -> dict[str, Any]:
        await self._ensure(executable=True)
        self._validate_ref(ref)
        job = await self._db(self.store.owned_job, owner, ref)
        if type(ttl) is not int or not 5 <= ttl <= 600:
            raise WorkspaceError("Workspace publication duration must be between 5 and 600 seconds")
        run = self.work.get(ref)
        if job.status != "running" or run is None or not run[0].live:
            raise WorkspaceError("Only your live workspace service can be published")
        remaining = min(ttl, job.deadline - time())
        url = self.gateway.publish(ref, job.port, remaining)
        try:
            await self._db(self.store.event, ref, "published")
        except BaseException:
            self.gateway.revoke(ref)
            raise
        if not run[0].live or ref not in self.gateway.by_job:
            raise WorkspaceError("This workspace job has already stopped")
        return {"job_ref": ref, "url": url, "expires_in_seconds": int(remaining)}

    async def revoke(self, owner: WorkspaceKey, ref: str) -> dict[str, Any]:
        await self._ensure()
        self._validate_ref(ref)
        await self._db(self.store.owned_job, owner, ref)
        revoked = self.gateway.revoke(ref)
        if revoked:
            await self._db(self.store.event, ref, "publication_revoked")
        return {"job_ref": ref, "revoked": revoked}

    async def _proxy(self, ref: str, payload: dict[str, Any], deadline: float) -> dict[str, Any]:
        run = self.work.get(ref)
        backend = self.backend
        if backend is None or run is None or not run[0].live:
            raise WorkspaceError("This workspace service is unavailable")
        if payload.get("port") != run[0].port or run[0].port not in self.gateway.ports:
            raise WorkspaceError("That TCP port is not authorized for this running job")
        return await backend.proxy(ref, payload, deadline)

    async def _supervise(self) -> None:
        prune_at = monotonic()
        while not self.closed:
            try:
                self.wake.clear()
                if monotonic() >= prune_at:
                    await self._db(self.store.prune)
                    prune_at = monotonic() + 3600
                for ref in await self._db(self.store.expired):
                    self._schedule_notice(ref)
                while self.backend is not None and len(self.work) < self.settings.max_parallel_jobs and not self.closed:
                    async with self.admission:
                        if self.closed:
                            break
                        claimed = await self._db(self.store.claim)
                        if claimed is None:
                            break
                        job, files = claimed
                        running = _Running(job.port)
                        task = asyncio.create_task(self._run(job, files, running), name=f"workspace-{job.ref}")
                        self.work[job.ref] = running, task
            except WorkspaceError as error:
                self.warn(str(error))
            try:
                await asyncio.wait_for(self.wake.wait(), 0.5)
            except TimeoutError:
                pass

    async def _run(self, job: Job, files: dict[str, str], running: _Running) -> None:
        backend = self.backend
        status, report, output_files = "interrupted", {}, None
        grant: RelayGrant | None = None
        try:
            validate_files(files, self.capacity)
            if backend is None:
                return
            if running.stop.is_set():
                return
            if job.relay:
                grant = RelayGrant(job.ref, job.owner, min(self.settings.relay_seconds, job.deadline - time()), self.settings.relay_calls)
            file_names = list(files) if job.language == "delegate" else []

            async def started() -> None:
                if running.stop.is_set() or not await self._db(self.store.started, job.ref):
                    raise WorkspaceError("Workspace start was cancelled")
                if running.stop.is_set():
                    raise WorkspaceError("Workspace start was cancelled")
                running.live = True

            async def relay(message: dict[str, Any]) -> dict[str, Any]:
                sequence = message.get("id")
                if type(sequence) is not int or not 1 <= sequence <= 2**31:
                    raise WorkspaceError("Malformed workspace relay sequence")
                if grant is None or not running.live:
                    return {"id": sequence, "error": "Model relay is not enabled for this job"}

                async def use() -> None:
                    await self._db(self.store.event, job.ref, "relay_used")

                reply = await grant.request(job.ref, job.owner, message.get("token"), message.get("prompt"),
                                            lambda prompt: self.complete(job, prompt, file_names), use)
                return {"id": sequence, **reply}

            command = {"language": job.language, "source": job.source, "files": files, "capacity": self.capacity,
                       "deadline": job.deadline, "relay_token": grant.token if grant is not None else ""}
            sandbox = asyncio.create_task(backend.run(job.ref, command, started, relay))
            stop = asyncio.create_task(running.stop.wait())
            try:
                finished, _ = await asyncio.wait((sandbox, stop), timeout=max(0, job.deadline - time()),
                                                 return_when=asyncio.FIRST_COMPLETED)
                running.live = False
                self.gateway.revoke(job.ref, finished=True)
                if sandbox in finished and not running.stop.is_set():
                    raw = sandbox.result()
                    report, output_files = self._result(raw)
                    status = "succeeded" if report["exit_code"] == 0 and not raw.get("snapshot_error") else "failed"
                elif stop not in finished:
                    status = "timed_out"
            finally:
                stop.cancel()
                if grant is not None:
                    grant.closed = True
                if not sandbox.done():
                    sandbox.cancel()
                _, cleanup = await asyncio.gather(stop, sandbox, return_exceptions=True)
                if isinstance(cleanup, WorkspaceCleanupError):
                    raise cleanup
        except WorkspaceCleanupError as error:
            status, report, output_files = "failed", {"error": str(error)}, None
            self.backend = None
            self.backend_error = str(error)
            self.warn(self.backend_error)
            for other in self.work:
                self.gateway.revoke(other, finished=True)
        except (WorkspaceError, ValueError, KeyError) as error:
            status, report, output_files = "failed", {
                "error": str(error) if isinstance(error, WorkspaceError) else "The workspace result exceeded its limits",
            }, None
        finally:
            running.live = False
            self.gateway.revoke(job.ref, finished=True)
            try:
                await self._db(self.store.settle, job.ref, status, report, output_files)
                if not running.prevent_notice and not self.closed:
                    self._schedule_notice(job.ref)
            except WorkspaceError as error:
                self.warn(str(error))
            finally:
                self.work.pop(job.ref, None)
                self.wake.set()

    def _result(self, raw: dict[str, Any]) -> tuple[dict[str, Any], dict[str, str] | None]:
        if type(raw.get("exit")) is not int or not -255 <= raw["exit"] <= 255:
            raise ValueError("invalid workspace exit code")
        report = {"exit_code": raw["exit"], "stdout": decode(raw["stdout"], MAX_OUTPUT_BYTES).decode("utf-8", "replace"),
                  "stderr": decode(raw["stderr"], MAX_OUTPUT_BYTES).decode("utf-8", "replace")}
        if raw.get("snapshot_error"):
            report["error"] = "Workspace changes exceeded the snapshot limits; the previous files were kept"
            return report, None
        files = validate_files(raw["files"], self.capacity)
        report["files"] = sorted(files)
        return report, files

    def _schedule_notice(self, ref: str) -> None:
        prepare = self.notice_preparers.pop(ref, None)
        if prepare is not None:
            allow = len(self.notices) < 8 and not self.closed
            self.notices[ref] = asyncio.create_task(self._notify(ref, prepare if allow else None), name=f"workspace-notice-{ref}")

    async def _notify(self, ref: str, prepare: PrepareNotice | None) -> None:
        started = False
        try:
            job = await self._db(self.store.notice_job, ref)
            if job is None:
                return
            send = None
            if prepare is not None:
                async with asyncio.timeout(5):
                    send = await prepare(job)
            if send is None or self.closed:
                await self._db(self.store.notice, ref, "pending", "suppressed")
                return
            async def before_start() -> None:
                nonlocal started
                origin = job.owner.platform, job.owner.account, job.owner.channel
                if (
                    self.closed or any((*origin, message) in self.withdrawn for message in job.source_messages)
                    or not await self._db(self.store.notice, ref, "pending", "started")
                ):
                    raise WorkspaceError("The original workspace completion is no longer authorized")
                started = True

            async with asyncio.timeout(12):
                confirmed = await send(before_start)
            if started:
                await self._db(self.store.notice, ref, "started", "confirmed" if confirmed else "unknown")
            else:
                await self._db(self.store.notice, ref, "pending", "suppressed")
        except (Exception, asyncio.CancelledError):
            # Reconcile a cancellation racing the durable attempted-send fence.
            if not started:
                await self._db(self.store.notice, ref, "pending", "suppressed")
            await self._db(self.store.notice, ref, "started", "unknown")
        finally:
            self.notices.pop(ref, None)

    async def close(self) -> None:
        async with self.lock:
            if self.closed:
                return
            self.closed = True
        if self.loop is not None:
            self.wake.set()
            await self.loop
        try:
            await self.gateway.close()
            for running, _ in self.work.values():
                running.prevent_notice = True
                running.stop.set()
            if self.work:
                await asyncio.gather(*(task for _, task in self.work.values()), return_exceptions=True)
            for task in self.notices.values():
                task.cancel()
            await asyncio.gather(*self.notices.values(), return_exceptions=True)
            if self.ready:
                await self._db(self.store.recover)
        finally:
            self.notice_preparers.clear()
            self.store.release()
