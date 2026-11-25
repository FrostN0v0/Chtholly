"""Safe exception summaries for runtime diagnostics."""

from __future__ import annotations

import re
import sqlite3

from sqlalchemy.exc import StatementError

_MAX_CHAIN_DEPTH = 6
_MAX_MESSAGE_LENGTH = 400
_SECRET_PATTERNS = (
    (re.compile(r"(?i)\bBearer\s+[^\s,;]+"), "Bearer [REDACTED]"),
    (re.compile(r"\bsk-[A-Za-z0-9_-]{8,}\b"), "sk-[REDACTED]"),
    (
        re.compile(
            r"(?i)\b(api[_-]?key|access[_-]?token|authorization|token)"
            r"(\s*[:=]\s*)([^\s,;\]}]+)"
        ),
        r"\1\2[REDACTED]",
    ),
    (re.compile(r"(?i)(https?://[^\s?]+)\?[^\s]+"), r"\1?[REDACTED]"),
)
_EMPTY_CHOICES_ERROR = "provider returned a response with no 'choices'"
_MODERATION_RESPONSE_KEY = "moderation"


def is_moderation_empty_choices_error(exc: BaseException) -> bool:
    """Return whether an upstream moderation response omitted completion choices."""

    current: BaseException | None = exc
    seen: set[int] = set()
    while current is not None and id(current) not in seen and len(seen) < _MAX_CHAIN_DEPTH:
        seen.add(id(current))
        message = str(current).casefold()
        if _EMPTY_CHOICES_ERROR in message and _MODERATION_RESPONSE_KEY in message:
            return True
        if current.__cause__ is not None:
            current = current.__cause__
        elif not current.__suppress_context__:
            current = current.__context__
        else:
            current = None
    return False


def _sanitize_message(message: str) -> str:
    sanitized = " ".join(message.split())
    for pattern, replacement in _SECRET_PATTERNS:
        sanitized = pattern.sub(replacement, sanitized)
    if len(sanitized) <= _MAX_MESSAGE_LENGTH:
        return sanitized
    return f"{sanitized[: _MAX_MESSAGE_LENGTH - 3]}..."


def summarize_exception(exc: BaseException) -> str:
    """Render a bounded, redacted exception chain for operational logs."""

    chain: list[BaseException] = []
    current: BaseException | None = exc
    seen: set[int] = set()
    while current is not None and id(current) not in seen and len(chain) < _MAX_CHAIN_DEPTH:
        seen.add(id(current))
        if isinstance(current, StatementError) or isinstance(current, sqlite3.Error):
            # SQLAlchemy formats SQL and bind values into the exception, and
            # even the driver message can quote private values. Keep metadata only.
            driver_error = current.orig if isinstance(current, StatementError) else current
            code = getattr(driver_error, "sqlite_errorname", None) if isinstance(driver_error, sqlite3.Error) else None
            label = f"{type(current).__name__} ({code})" if code else type(current).__name__
            # A wrapper's message may itself embed str(db_error).
            return " <- ".join([*(type(item).__name__ for item in chain), label])
        chain.append(current)
        if current.__cause__ is not None:
            current = current.__cause__
        elif not current.__suppress_context__:
            current = current.__context__
        else:
            current = None
    parts = []
    for item in chain:
        message = _sanitize_message(str(item))
        parts.append(f"{type(item).__name__}: {message}" if message else type(item).__name__)
    return " <- ".join(parts)
