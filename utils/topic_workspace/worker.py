"""Read-only Docker image entry point; never imported or executed by the Bot host."""

from __future__ import annotations

import asyncio
import contextlib
import http.client
import json
import os
import signal
import stat
import sys
from pathlib import Path
from time import time

sys.path.insert(0, os.path.dirname(__file__))  # -I disallows the implicit script directory
from protocol import (  # noqa: E402
    MAX_FILES,
    MAX_HTTP_BYTES,
    MAX_OUTPUT_BYTES,
    MAX_PROMPT_BYTES,
    MAX_RELAY_BYTES,
    MAX_SOURCE_BYTES,
    PYTHON,
    decode,
    encode,
    frame,
    snapshot_limit,
    valid_path,
    validate_files,
)

_ROOT = Path("/work")
_SOCKET = "/tmp/topic-workspace-relay.sock"


def emit(value: dict) -> None:
    sys.stdout.buffer.write(frame(value))
    sys.stdout.buffer.flush()


def restore(files: dict[str, str], capacity: int) -> None:
    for name, content in validate_files(files, capacity).items():
        path = _ROOT / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(decode(content, capacity))


def snapshot(capacity: int) -> dict[str, str]:
    files = {}
    visited = 0
    for directory, children, names, root_fd in os.fwalk(_ROOT, follow_symlinks=False):
        visited += len(children) + len(names)
        if visited > MAX_FILES:
            raise ValueError("Too many workspace files and directories")
        relative = Path(directory).relative_to(_ROOT)
        for name in names:
            key = (relative / name).as_posix()
            if not valid_path(key):
                continue
            try:
                fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=root_fd)
            except OSError:
                continue
            with os.fdopen(fd, "rb") as content:
                info = os.fstat(fd)
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                    continue
                if info.st_size > capacity:
                    raise ValueError("Workspace files exceed the storage limit")
                raw = content.read(capacity + 1)
                if len(raw) > capacity:
                    raise ValueError("Workspace files exceed the storage limit")
                capacity -= len(raw)
                files[key] = encode(raw)
    return files


class Relay:
    def __init__(self, token: str, stdin: asyncio.StreamReader) -> None:
        self.token = token
        self.stdin = stdin
        self.sequence = 0
        self.lock = asyncio.Lock()

    async def request(self, token: str, prompt: str) -> dict:
        if not self.token or token != self.token:
            return {"error": "workspace relay authorization denied"}
        if not isinstance(prompt, str) or not 0 < len(prompt.encode()) <= MAX_PROMPT_BYTES:
            return {"error": "workspace relay prompt exceeds its limit"}
        if self.lock.locked():
            return {"error": "workspace relay is busy"}
        async with self.lock:
            self.sequence += 1
            emit({"type": "relay", "id": self.sequence, "token": token, "prompt": prompt})
            reply = json.loads(await self.stdin.readline())
            if reply.get("id") != self.sequence:
                raise ValueError("mismatched workspace relay reply")
            return reply

    async def serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            async with asyncio.timeout(120):
                request = json.loads(await reader.readline())
                reply = await self.request(request.get("token", ""), request.get("prompt", ""))
                writer.write(frame(reply))
                await writer.drain()
        except (OSError, ValueError, AttributeError, UnicodeError, TimeoutError):
            pass
        finally:
            writer.close()


async def bounded_output(reader: asyncio.StreamReader, target: bytearray) -> None:
    while chunk := await reader.read(8192):
        if len(target) < MAX_OUTPUT_BYTES:
            target.extend(chunk[: MAX_OUTPUT_BYTES - len(target)])


async def run() -> None:
    stdin = asyncio.StreamReader(limit=max(131072, snapshot_limit(8 * 1024 * 1024) + 131072))
    transport, _ = await asyncio.get_running_loop().connect_read_pipe(
        lambda: asyncio.StreamReaderProtocol(stdin), sys.stdin.buffer,
    )
    try:
        job = json.loads(await stdin.readline())
        remaining = job["deadline"] - time()
        if not 0 < remaining <= 3600:
            raise ValueError("workspace deadline elapsed")
        # This PID 1 kills its namespace even if the Bot process vanishes.
        signal.signal(signal.SIGALRM, lambda *_: os._exit(124))
        signal.setitimer(signal.ITIMER_REAL, remaining)
        capacity = job["capacity"]
        restore(job["files"], capacity)
        relay = Relay(job["relay_token"], stdin)
        server = None
        try:
            language, source = job["language"], job["source"]
            if language == "delegate":
                reply = await relay.request(relay.token, source)
                if "error" in reply:
                    emit({"type": "error", "message": "Workspace delegation model is unavailable"})
                    return
                try:
                    code = json.loads(reply["text"])
                    language, source = code["language"], code["source"]
                except (TypeError, KeyError, ValueError):
                    emit({"type": "error", "message": "Workspace delegation did not return a shell or Python program"})
                    return
                relay.token = ""
            if (
                language not in {"sh", "py"} or not isinstance(source, str)
                or not 0 < len(source.encode()) <= MAX_SOURCE_BYTES or "\x00" in source
            ):
                emit({"type": "error", "message": "Invalid workspace program"})
                return
            if relay.token:
                server = await asyncio.start_unix_server(relay.serve, _SOCKET, limit=MAX_PROMPT_BYTES * 6 + 512)
            command = ("/bin/sh", "-c", source) if language == "sh" else (PYTHON, "-I", "-c", source)
            process = await asyncio.create_subprocess_exec(
                *command, cwd=_ROOT, start_new_session=True,
                env={"HOME": "/work", "PATH": "/usr/local/bin:/usr/bin:/bin", "LANG": "C.UTF-8",
                     "WORKSPACE_RELAY_TOKEN": relay.token},
                stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            )
            stdout, stderr = bytearray(), bytearray()
            pumps = [asyncio.create_task(bounded_output(process.stdout, stdout)),
                     asyncio.create_task(bounded_output(process.stderr, stderr))]
            try:
                while process.returncode is None:
                    await asyncio.sleep(0.05)
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(process.pid, signal.SIGKILL)
                await asyncio.wait(pumps, timeout=0.5)
            finally:
                for task in pumps:
                    task.cancel()
                await asyncio.gather(*pumps, return_exceptions=True)
            report = {"type": "result", "exit": process.returncode, "stdout": encode(stdout), "stderr": encode(stderr)}
            try:
                report["files"] = snapshot(capacity)
            except (OSError, ValueError):
                report["snapshot_error"] = True
            emit(report)
        finally:
            if server is not None:
                server.close()
                await server.wait_closed()
    finally:
        transport.close()


def proxy() -> None:
    signal.alarm(4)
    request = json.loads(sys.stdin.buffer.readline(MAX_HTTP_BYTES * 2 + 8192))
    port, method, path = request["port"], request["method"], request["path"]
    if (
        type(port) is not int or not 1024 <= port <= 65535 or method not in {"GET", "HEAD", "POST"}
        or not path.startswith("/") or path.startswith("//") or len(path) > 4096
        or any(ord(char) < 32 or char == "\\" for char in path)
    ):
        raise ValueError("invalid publication request")
    body = decode(request["body"], MAX_HTTP_BYTES)
    content_type = request.get("content_type", "")
    headers = {"Content-Type": content_type} if content_type else {}
    client = http.client.HTTPConnection("127.0.0.1", port, timeout=3)
    try:
        client.request(method, path, body=body if method == "POST" else None, headers=headers)
        response = client.getresponse()
        content = response.read(MAX_HTTP_BYTES + 1)
        if len(content) > MAX_HTTP_BYTES:
            raise ValueError("workspace service response is too large")
        emit({"status": response.status, "content_type": response.getheader("Content-Type", "")[:256],
              "body": encode(content)})
    finally:
        client.close()


if __name__ == "__main__":
    try:
        if sys.argv[1:] == ["proxy"]:
            proxy()
        else:
            asyncio.run(run())
    except (OSError, ValueError, UnicodeError, KeyError, http.client.HTTPException):
        emit({"type": "error", "message": "Workspace image could not process the isolated request"})
