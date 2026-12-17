"""Shared limits and serialization for the host and workspace image."""

from __future__ import annotations

import base64
import json
import re
from typing import Any

MAX_SOURCE_BYTES = 16 * 1024
MAX_OUTPUT_BYTES = 12 * 1024
MAX_FILES = 256
MAX_PROMPT_BYTES = 12 * 1024
MAX_RELAY_BYTES = 16 * 1024
MAX_HTTP_BYTES = 1024 * 1024
WORKER = "/opt/topic_workspace/worker.py"
PYTHON = "/usr/local/bin/python"
_PART = re.compile(r"[A-Za-z0-9_.-]{1,120}\Z")
JOB_REF = re.compile(r"job_[0-9a-f]{32}\Z")
TOKEN = re.compile(r"[0-9a-f]{48}\Z")


class WorkspaceError(RuntimeError):
    """A safe error suitable for a current workspace member."""


def valid_path(value: str) -> bool:
    return 0 < len(value) <= 480 and all(
        part not in {".", ".."} and _PART.fullmatch(part) for part in value.split("/")
    )


def encode(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


def decode(value: str, limit: int) -> bytes:
    if not isinstance(value, str) or len(value) > ((limit + 2) // 3) * 4:
        raise ValueError("encoded data is too large")
    data = base64.b64decode(value, validate=True)
    if len(data) > limit:
        raise ValueError("decoded data is too large")
    return data


def frame(value: dict[str, Any]) -> bytes:
    return json.dumps(value, ensure_ascii=True, separators=(",", ":")).encode("ascii") + b"\n"


def snapshot_limit(capacity: int) -> int:
    return 4 * ((capacity + 2) // 3) + MAX_FILES * 520 + 1024


def validate_files(value: Any, capacity: int) -> dict[str, str]:
    if not isinstance(value, dict) or len(value) > MAX_FILES:
        raise ValueError("invalid workspace files")
    names = set(value)
    for name, data in value.items():
        if not isinstance(name, str) or not valid_path(name):
            raise ValueError("invalid workspace filename")
        if any(name[:offset] in names for offset, char in enumerate(name) if char == "/"):
            raise ValueError("workspace file conflicts with a directory")
        capacity -= len(decode(data, capacity))
    return value
