"""Linux Docker backend. Only trusted host code talks to the daemon."""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import re
from dataclasses import dataclass
from time import monotonic
from collections.abc import Awaitable, Callable
from typing import Any

from .protocol import MAX_HTTP_BYTES, PYTHON, WORKER, WorkspaceError, frame, snapshot_limit


class WorkspaceCleanupError(WorkspaceError):
    """Container removal is uncertain; fail closed until a clean recovery."""


@dataclass(frozen=True, slots=True)
class DockerLimits:
    image: str
    runtime: str
    memory_mb: int
    cpus: float
    data_bytes: int


class DockerWorkspace:
    def __init__(self, limits: DockerLimits, namespace: str, *, socket_path: str = "") -> None:
        self.limits = limits
        self.label = f"io.chtholly.topic-workspace={namespace}"
        self.image = ""
        # Ignore Docker context overrides and remote socket environment variables.
        self.host = (f"unix://{socket_path}" if socket_path else
                     "npipe:////./pipe/docker_engine" if os.name == "nt" else "unix:///var/run/docker.sock")
        self.env = {key: value for key, value in os.environ.items() if not key.upper().startswith("DOCKER_")}

    async def _spawn(self, *args: str, limit: int = 65536) -> asyncio.subprocess.Process:
        try:
            return await asyncio.create_subprocess_exec(
                "docker", "--host", self.host, *args, env=self.env, limit=limit,
                stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
            )
        except (FileNotFoundError, NotImplementedError, OSError):
            raise WorkspaceError("The local Docker Linux workspace backend is unavailable") from None

    @staticmethod
    async def _kill(process: asyncio.subprocess.Process) -> None:
        if process.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                process.kill()
        if process.stdin is not None:
            process.stdin.close()
        if process.stdout is not None:
            # asyncio's process wait cannot settle a paused, full output pipe.
            while await process.stdout.read(65536):
                pass
        await process.wait()

    async def _cli(self, *args: str, data: bytes = b"", limit: int = 65536, timeout: float = 8) -> bytes:
        process = await self._spawn(*args, limit=limit + 1)
        try:
            async with asyncio.timeout(timeout):
                process.stdin.write(data)
                await process.stdin.drain()
                process.stdin.close()
                buffer = bytearray()
                while chunk := await process.stdout.read(min(65536, limit + 1 - len(buffer))):
                    buffer.extend(chunk)
                    if len(buffer) > limit:
                        raise WorkspaceError("Docker workspace returned an oversized response")
                if await process.wait() != 0:
                    raise WorkspaceError("The local Docker workspace operation failed")
                return bytes(buffer)
        except (TimeoutError, BrokenPipeError, ConnectionResetError):
            raise WorkspaceError("The local Docker workspace operation did not respond") from None
        finally:
            await self._kill(process)

    async def probe(self) -> None:
        if not self.limits.image:
            raise WorkspaceError("No local Docker workspace image is configured")
        info = json.loads(await self._cli("info", "--format", "{{json .}}"))
        if info.get("OSType") != "linux":
            raise WorkspaceError("Workspaces require a Linux Docker daemon")
        if not all(info.get(feature) is True for feature in ("MemoryLimit", "SwapLimit", "PidsLimit", "CpuCfsQuota")):
            raise WorkspaceError("Docker must enforce workspace memory, swap, process and CPU limits")
        if self.limits.runtime:
            runtimes = info.get("Runtimes") or {}
            if self.limits.runtime not in runtimes:
                raise WorkspaceError("The configured Docker workspace runtime is not installed")
        try:
            raw = await self._cli("image", "inspect", "--format", "{{json .Id}} {{json .Config}}", self.limits.image)
        except WorkspaceError:
            raise WorkspaceError("The configured workspace image is not installed locally") from None
        image, config = raw.strip().split(maxsplit=1)
        image_id = json.loads(image)
        if not re.fullmatch(r"sha256:[0-9a-f]{64}", image_id) or json.loads(config).get("Volumes"):
            raise WorkspaceError("Workspace image IDs must be immutable and images must not declare volumes")
        self.image = image_id

    async def _containers(self, name: str = "") -> list[str]:
        args = ["ps", "--all", "--quiet", "--no-trunc", "--filter", f"label={self.label}"]
        if name:
            args.extend(("--filter", f"name=^/{name}$"))
        refs = (await self._cli(*args)).decode("ascii").split()
        if any(not re.fullmatch(r"[0-9a-f]{64}", ref) for ref in refs):
            raise WorkspaceError("Docker returned invalid workspace container identifiers")
        return refs

    async def cleanup(self, name: str = "") -> None:
        for ref in await self._containers(name):
            try:
                await self._cli("rm", "--force", ref)
            except WorkspaceError:
                if ref in await self._containers(name):
                    raise

    async def run(
        self,
        name: str,
        request: dict[str, Any],
        started: Callable[[], Awaitable[None]],
        relay: Callable[[dict[str, Any]], Awaitable[dict[str, Any]]],
    ) -> dict[str, Any]:
        limits = self.limits
        scratch_mb = max(16, 4 * (limits.data_bytes // (1024 * 1024)))
        args = [
            "create", "--pull=never", "--interactive", "--name", name, "--label", self.label,
            "--network=none", "--ipc=private", "--shm-size=8m", "--read-only", "--user=10001:10001",
            "--workdir=/work", "--cap-drop=ALL", "--security-opt=no-new-privileges", "--pids-limit=64",
            "--ulimit", "nofile=128:128", "--ulimit", "core=0:0", "--memory", f"{limits.memory_mb}m",
            "--memory-swap", f"{limits.memory_mb}m", "--cpus", str(limits.cpus), "--log-driver=none",
            "--restart=no", "--tmpfs", f"/work:rw,nodev,nosuid,noexec,uid=10001,gid=10001,mode=0700,size={scratch_mb}m",
            "--tmpfs", "/tmp:rw,nodev,nosuid,noexec,mode=1777,size=8m", "--entrypoint", PYTHON,
        ]
        if limits.runtime:
            args.extend(("--runtime", limits.runtime))
        # Allow `create` to settle if cancellation arrived mid-request, then remove it.
        creation = asyncio.create_task(self._cli(*args, self.image, "-I", WORKER))
        try:
            try:
                await asyncio.shield(creation)
            except asyncio.CancelledError:
                await asyncio.gather(creation, return_exceptions=True)
                raise
            process = await self._spawn(
                "start", "--attach", "--interactive", name,
                limit=snapshot_limit(limits.data_bytes) + 3 * 1024 * 1024,
            )
            try:
                await started()
                process.stdin.write(frame(request))
                await process.stdin.drain()
                while line := await process.stdout.readline():
                    message = json.loads(line)
                    if not isinstance(message, dict):
                        break
                    if message.get("type") == "relay":
                        process.stdin.write(frame(await relay(message)))
                        await process.stdin.drain()
                    elif message.get("type") == "result":
                        return message
                    elif message.get("type") == "error":
                        raise WorkspaceError("The isolated workspace worker could not complete this job")
                    else:
                        break
                raise WorkspaceError("The isolated workspace stopped without returning a result")
            except (ValueError, BrokenPipeError, ConnectionResetError):
                raise WorkspaceError("The isolated workspace returned an invalid result") from None
            finally:
                await self._kill(process)
        finally:
            try:
                await self.cleanup(name)
            except WorkspaceError:
                raise WorkspaceCleanupError("Workspace container cleanup could not be confirmed") from None

    async def proxy(self, name: str, request: dict[str, Any], deadline: float) -> dict[str, Any]:
        remaining = deadline - monotonic()
        if remaining <= 0:
            raise WorkspaceError("The workspace publication expired")
        try:
            raw = await self._cli("exec", "--interactive", name, PYTHON, "-I", WORKER, "proxy",
                                  data=frame(request), limit=MAX_HTTP_BYTES * 2, timeout=min(4.0, remaining))
            result = json.loads(raw)
            if not isinstance(result, dict):
                raise ValueError("invalid proxy response")
            return result
        except (UnicodeError, ValueError):
            raise WorkspaceError("The workspace service did not return an HTTP response") from None
