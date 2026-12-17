"""Pure text rules shared by recent perception and opt-in group knowledge."""

from __future__ import annotations

import re
from collections.abc import Sequence


def clean_text(value: object) -> str:
    return str(value).strip() if value is not None else ""


def display_name(group_card: object, platform_nickname: object, fallback: object) -> str:
    return clean_text(group_card) or clean_text(platform_nickname) or clean_text(fallback)


def is_prefixed_command(text: str, prefixes: Sequence[str], nickname: str) -> bool:
    stripped = text.lstrip()
    if any(prefix and stripped.startswith(prefix) for prefix in prefixes):
        return True
    name = nickname.strip()
    return bool(name and re.match(rf"^@?{re.escape(name)}[，,:\s]+", stripped))
