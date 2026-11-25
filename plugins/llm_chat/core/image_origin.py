"""Small, reader-safe metadata for a single confirmed image."""

from __future__ import annotations

import re
from typing import Literal, NotRequired, TypedDict
from urllib.parse import urlsplit
from collections.abc import Mapping

from .model_audit import sanitize_audit_value
from ..web.policy import WebAccessError, normalize_public_url

ImageOriginKind = Literal["generated", "edited", "web", "original", "native_generated"]
MAX_ORIGIN_PROMPT = 600
MAX_RECEIPT_ORIGIN_BYTES = 24 * 1024
MAX_RECEIPT_IMAGES = 32
_KINDS = ("generated", "edited", "web", "original", "native_generated")
_PROMPT_KINDS = ("generated", "edited")
_HOST = re.compile(r"[a-z0-9-]+(?:\.[a-z0-9-]+)+\Z", re.ASCII)
_PRIVATE_PROMPT = re.compile(
    r"(?ix) (?:[a-z][a-z0-9+.-]*://|\b(?:data|blob|file|mailto|internal):|\bwww\.)"
    r"| \b(?:[a-z0-9-]+\.)+[a-z]{2,}(?=[:/?])"
    r"| \[(?:redacted|omitted)[^\]]*\]"
    r"| \b(?:media|image|resource|attachment|input|output|reference|participant|message|web_ref|page|event|turn|session)_[a-z0-9_-]{8,}\b"
    r"| \b(?:api[_ -]?(?:key|base)|base[_ -]?url|password|credential|authorization|cookie|token|secret)\b\s*[:=]"
    r"| (?:^|\s)(?:[/\\]|\.{1,2}[/\\])\S+"
    r"| \b(?:[a-z0-9_+/=-]{40,}|[a-z0-9+/]{24,}={1,2}|iVBORw0KGgo\S*|/9j/\S*|R0lGOD\S*)"
    r"| [\x00-\x08\x0b\x0c\x0e-\x1f\x7f\u200b-\u200f\u202a-\u202e\u2060-\u206f\ufeff]"
)


class ImageOrigin(TypedDict):
    kind: ImageOriginKind
    site: NotRequired[str]
    prompt: NotRequired[str]
    prompt_truncated: NotRequired[Literal[True]]


def safe_image_prompt(value: object) -> str | None:
    """Return an unchanged provider prompt only if the full text is safe to expose."""
    from ..image_resources.restrictions import forbids_saving

    if not isinstance(value, str) or not value.strip() or len(value) > 32_000:
        return None
    try:
        value.encode("utf-8")
    except UnicodeError:
        return None
    if _PRIVATE_PROMPT.search(value) or forbids_saving(value):
        return None
    return value if sanitize_audit_value(value)["capture_status"] == "complete" else None


def _safe_site(value: object) -> str | None:
    if not isinstance(value, str) or len(value) > 253 or not _HOST.fullmatch(value):
        return None
    try:
        return value if urlsplit(normalize_public_url(f"https://{value}/")).hostname == value else None
    except WebAccessError:
        return None


def image_origin(kind: ImageOriginKind, *, prompt: str | None = None, site: str | None = None) -> ImageOrigin:
    result: ImageOrigin = {"kind": kind}
    if kind == "web" and (safe_site := _safe_site(site)):
        result["site"] = safe_site
    if kind in _PROMPT_KINDS and (safe_prompt := safe_image_prompt(prompt)):
        if len(safe_prompt) > MAX_ORIGIN_PROMPT:
            result["prompt_truncated"] = True
            # Recheck the exact displayed prefix as well as the complete prompt.
            prefix = safe_prompt[:MAX_ORIGIN_PROMPT]
            safe_prompt = safe_image_prompt(prefix) or ""
        if safe_prompt:
            result["prompt"] = safe_prompt
        else:
            result.pop("prompt_truncated", None)
    return result


def read_image_origin(value: object) -> ImageOrigin | None:
    """Do not trust stored keys, including loss markers or unbounded strings."""
    if not isinstance(value, Mapping) or value.get("kind") not in _KINDS:
        return None
    kind = value["kind"]
    result: ImageOrigin = {"kind": kind}
    if kind == "web" and (site := _safe_site(value.get("site"))):
        result["site"] = site
    prompt = value.get("prompt")
    if kind in _PROMPT_KINDS and isinstance(prompt, str) and len(prompt) <= MAX_ORIGIN_PROMPT:
        if safe_prompt := safe_image_prompt(prompt):
            result["prompt"] = safe_prompt
            if value.get("prompt_truncated") is True:
                result["prompt_truncated"] = True
    return result
