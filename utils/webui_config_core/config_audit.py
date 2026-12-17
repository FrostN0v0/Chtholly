"""Value-free, durable audit for each real native configuration file-set change."""

from __future__ import annotations

from getpass import getuser
from typing import TYPE_CHECKING
from pathlib import Path
from datetime import datetime, timezone
from contextlib import contextmanager
from contextvars import ContextVar
from collections.abc import Iterator, Mapping

if TYPE_CHECKING:
    from .file_set import ConfigSetSnapshot

_ACTOR: ContextVar[str | None] = ContextVar("config_audit_actor", default=None)
# Config may contain arbitrary user data even as map keys; only known structural
# fields are safe to name. Neither environment references nor values are copied.
_FIELDS = frozenset({
    "entari", "basic", "plugins", "$files", "$prelude", "$filter", "$disable", "network", "log",
    "llm", "entari_plugin_llm", "llm_chat", "entari_plugin_webui", "channel_perception", "database",
    "chat", "context", "delivery", "guardrails", "memory", "operations", "routes", "telemetry",
    "models", "name", "alias", "provider", "vision", "base_url", "extra", "skills", "prompt",
    "media", "tools", "persona", "model", "enabled", "password", "token", "api_key", "secret",
    "authorization", "client_secret", "private_key", "refresh_token", "access_token",
    "retention_days", "request_timeout", "max_messages_per_channel",
})
_MISSING = object()


@contextmanager
def config_actor(actor: str) -> Iterator[None]:
    token = _ACTOR.set(actor)
    try:
        yield
    finally:
        _ACTOR.reset(token)


def _changes(before: object, after: object) -> list[dict[str, object]]:
    changes: dict[tuple[str, str], int] = {}

    def visit(left: object, right: object, path: str) -> None:
        if left is right:
            return
        if isinstance(left, Mapping) and isinstance(right, Mapping):
            for key in left.keys() | right.keys():
                label = key if isinstance(key, str) and key in _FIELDS else "<field>"
                visit(left.get(key, _MISSING), right.get(key, _MISSING), f"{path}.{label}")
            return
        if isinstance(left, list) and isinstance(right, list):
            for index in range(max(len(left), len(right))):
                visit(
                    left[index] if index < len(left) else _MISSING,
                    right[index] if index < len(right) else _MISSING,
                    f"{path}[{index}]",
                )
            return
        if type(left) is type(right) and left == right:
            return
        action = "added" if left is _MISSING else "removed" if right is _MISSING else "changed"
        changes[path, action] = changes.get((path, action), 0) + 1

    visit(before, after, "$")
    return [
        {"path": path, "action": action, "count": count}
        for (path, action), count in sorted(changes.items())
    ]


def begin_config_audit(state_dir: Path, ref: str, before: ConfigSetSnapshot, after: ConfigSetSnapshot) -> None:
    from .file_set import ConfigSetError, _private_directory, _write_json

    audit_dir = state_dir / "audit"
    try:
        _private_directory(audit_dir)
        _write_json(audit_dir / f"{ref}.json", {
            "ref": ref,
            "actor": _ACTOR.get() or f"process:{getuser()}",
            "started_at": datetime.now(timezone.utc).isoformat(),
            "before_version": before.digest,
            "after_version": after.digest,
            "diff": _changes(before.effective, after.effective),
            "outcome": "pending",
        })
    except OSError:
        raise ConfigSetError("Configuration audit is unavailable", code="config_audit_unavailable") from None


def finish_config_audit(state_dir: Path, ref: str, outcome: str) -> None:
    from .file_set import ConfigSetRecoveryError, _read_json, _write_json

    path = state_dir / "audit" / f"{ref}.json"
    try:
        entry = _read_json(path)
        if entry.get("ref") != ref:
            raise ConfigSetRecoveryError("Configuration audit entry is missing")
        entry.update(outcome=outcome, finished_at=datetime.now(timezone.utc).isoformat())
        _write_json(path, entry)
    except OSError:
        raise ConfigSetRecoveryError("Configuration audit cannot settle the write") from None
