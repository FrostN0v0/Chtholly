"""JSON-only continuation facts: no SDK objects or generation-local capabilities."""

from __future__ import annotations

import re
import json
from hashlib import sha256
from collections.abc import Mapping, Sequence

_FORBIDDEN_KEYS = frozenset(
    {
        "image_ref",
        "image_refs",
        "media_ref",
        "media_refs",
        "participant_ref",
        "capability",
        "context_read_grants",
        "api_key",
        "authorization",
        "token",
        "cookie",
        "base64",
        "image_url",
        "url",
        "download_url",
        "attachment_ref",
        "path",
        "absolute_path",
        "session",
        "account",
    }
)
_EPHEMERAL = re.compile(r"\b(?:img|image|media|participant|attachment)_[A-Za-z0-9_-]{6,}\b|data:[^\s]+|https?://[^\s]+")


def safe_value(value: object, *, depth: int = 0) -> object:
    if depth > 12:
        raise ValueError("Question checkpoint exceeds nesting limit")
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, str):
        if len(value) > 32000:
            raise ValueError("Tool result is too large for a question checkpoint")
        return _EPHEMERAL.sub("[reacquire through an authorized durable resource]", value)
    if isinstance(value, Mapping):
        return {
            key: safe_value(item, depth=depth + 1)
            for key, item in value.items()
            if isinstance(key, str) and key.casefold() not in _FORBIDDEN_KEYS
        }
    if isinstance(value, (list, tuple)):
        if len(value) > 256:
            raise ValueError("Question checkpoint collection exceeds limit")
        return [safe_value(item, depth=depth + 1) for item in value]
    raise ValueError("Question checkpoints accept JSON facts, never runtime objects")


def arguments_digest(arguments: object) -> str:
    return sha256(json.dumps(arguments, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


async def canonical_arguments_digest(session, tool_name: str, arguments: Mapping[str, object]) -> str:
    """Fresh authorization precedes hashing; a digest is never a capability."""
    from ..image_inputs import image_reference_identity
    from ..prepared_media import media_reference_identity

    async def canonical(value: object, key: str = "", depth: int = 0) -> object:
        if depth > 12:
            raise ValueError("Replay argument nesting exceeds limit")
        if isinstance(value, str) and key in {"image_ref", "source_image_ref", "reference_image_refs", "image_refs"}:
            if session is None:
                raise ValueError("Image replay identity requires the genuine native Session")
            purpose = "edit" if key == "source_image_ref" else "collect" if tool_name == "tag_image" else "reference"
            return await image_reference_identity(session, value, purpose=purpose)
        if isinstance(value, str) and key in {"media_ref", "media_refs"}:
            return media_reference_identity(session, value)
        if isinstance(value, Mapping):
            return {name: await canonical(item, name, depth + 1) for name, item in value.items()}
        if isinstance(value, (list, tuple)):
            return [await canonical(item, key, depth + 1) for item in value]
        return value

    return arguments_digest(await canonical(arguments))


def build_checkpoint(events: Sequence[object], resources: Sequence[Mapping[str, object]]) -> dict[str, object]:
    effects = []
    for event in events:
        if getattr(event, "tool_name", "") == "ask":
            continue
        effects.append(
            {
                "execution_ref": str(getattr(event, "execution_ref", "")),
                "tool": str(getattr(event, "tool_name", "")),
                "status": str(getattr(event, "status", "unknown")),
                "effect": "unknown"
                if getattr(event, "status", "") in {"failed", "cancelled"}
                and getattr(event, "evidence", {}).get("external_effect_attempted") is True
                else str(getattr(event, "effect", "unknown")),
                "arguments": safe_value(getattr(event, "arguments", {})),
                "arguments_sha256": getattr(event, "evidence", {}).get("checkpoint_arguments_sha256", ""),
                "result": safe_value(getattr(event, "outcome", {})),
            }
        )
    result = {"version": 1, "effects": effects, "resources": safe_value(list(resources))}
    if len(json.dumps(result, ensure_ascii=False)) > 200000:
        raise ValueError("Task continuation exceeds durable checkpoint size")
    return result


def merge_checkpoint(previous: dict[str, object], current: dict[str, object]) -> dict[str, object]:
    effects = {
        item["execution_ref"]: item
        for item in [*previous.get("effects", []), *current.get("effects", [])]
        if isinstance(item, dict) and isinstance(item.get("execution_ref"), str)
    }
    resources = {
        (item["resource_ref"] or "unavailable:" + arguments_digest(item)): item
        for item in [*previous.get("resources", []), *current.get("resources", [])]
        if isinstance(item, dict) and isinstance(item.get("resource_ref"), str)
    }
    result = {"version": 1, "effects": list(effects.values()), "resources": list(resources.values())}
    if len(json.dumps(result, ensure_ascii=False)) > 200000:
        raise ValueError("Task continuation exceeds durable checkpoint size")
    return result
