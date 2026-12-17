"""Distinguish conversational line breaks from intentional document layout."""

from __future__ import annotations

import re

from .media import has_meaningful_text

_STRUCTURED_LINE = re.compile(
    r"^[ \t]*(?:`{3,}|~{3,}|#{1,6}[ \t]+|>|[-+*•◦▪‣][ \t]+|[0-9０-９]+[.)）．][ \t]+"
    r"|[0-9０-９]+[、）．]|[一二三四五六七八九十百]+[、．]|[①-⑳]|[（(][0-9０-９一二三四五六七八九十]+[）)]"
    r"|(?:[-*_][ \t]*){3,}$|={3,}[ \t]*$|\+(?:[-=]+\+)+[ \t]*$"
    r"|[|│┃┌┬┐├┼┤└┴┘─━┏┳┓┣╋┫┗┻┛]|[{}\[\]][ \t]*$)"
)
_TABLE_DIVIDER = re.compile(r"^\s*\|?\s*:?-{3,}:?\s*(?:\|\s*:?-{3,}:?\s*)+\|?\s*$")


def _structured_line(line: str) -> bool:
    return bool(
        (line.startswith(("  ", "\t")) and line.strip())
        or _STRUCTURED_LINE.match(line)
        or _TABLE_DIVIDER.fullmatch(line)
    )


def has_structured_layout(text: str) -> bool:
    """Keep documents, tables, code and other explicitly formatted blocks intact."""
    return any(map(_structured_line, text.splitlines()))


def prose_bubbles(text: str) -> tuple[str, ...]:
    """Split adjacent plain prose beats without moving text across structured blocks."""
    lines = text.splitlines()
    if len(lines) < 2 or any(map(_structured_line, lines)):
        return (text,)

    # Keep punctuation-only lines with nearby prose, not as empty bubbles.
    parts: list[str] = []
    start = 0
    seen_prose = False
    for index, line in enumerate(lines):
        if has_meaningful_text(line):
            if seen_prose:
                parts.append("\n".join(lines[start:index]).strip())
                start = index
            seen_prose = True
    if not parts:
        return (text,)
    parts.append("\n".join(lines[start:]).strip())
    return tuple(parts)
