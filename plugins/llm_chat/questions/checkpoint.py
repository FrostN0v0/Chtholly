"""JSON-only continuation facts: no SDK objects or generation-local capabilities."""

from __future__ import annotations

import re
import json
from hashlib import sha256
from collections.abc import Mapping, Sequence

from ..core.tool_privacy import private_tool_body
from ..core.workshop_records import WORKSHOP_TOOLS

_FORBIDDEN_KEYS = frozenset(
    {
        "image_ref",
        "image_refs",
        "source_image_ref",
        "reference_image_refs",
        "message_ref",
        "reply_to_ref",
        "next_cursor",
        "before_cursor",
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
_EPHEMERAL = re.compile(
    r"\b(?:(?:img|image|media|participant|attachment)_[A-Za-z0-9_-]{6,}|(?:message|page)_[0-9a-f]{32})\b"
    r"|data:[^\s]+|https?://[^\s]+"
)
_CURRENT_READ_REQUIRED = WORKSHOP_TOOLS | {
    "read_channel_messages", "read_agent_event", "read_tool_execution", "read_session_handoff",
    "list_sessions", "list_tool_executions", "list_web_artifacts", "read_web_artifact",
}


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


def build_checkpoint(
    events: Sequence[object],
    resources: Sequence[Mapping[str, object]],
    *,
    media: Sequence[dict[str, object]] = (),
) -> dict[str, object]:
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
    if media:
        result["media"] = list(media)
    if len(json.dumps(result, ensure_ascii=False)) > 200000:
        raise ValueError("Task continuation exceeds durable checkpoint size")
    return result


def checkpoint_media(checkpoint: Mapping[str, object]) -> list[dict[str, object]]:
    media = checkpoint.get("media")
    resources = checkpoint.get("resources")
    items = list(media) if isinstance(media, list) else []
    if not isinstance(resources, list):
        return items
    # A history read can leave scoped assets with no assigned role. They are
    # candidates, not preselected bases. Reauthorization issues their new refs.
    known = {item.get("resource_ref") for item in items}
    for asset in resources:
        if not isinstance(asset, dict):
            continue
        ref = asset.get("resource_ref")
        role = asset.get("required_role")
        if ref and ref in known:
            continue
        if role not in {"source", "reference"}:
            if not ref or asset.get("source") not in {"direct", "quoted", "channel"}:
                continue
            role = "input"
        items.append({**asset, "role": role})
        known.add(ref)
    return items


def visible_checkpoint(checkpoint: Mapping[str, object]) -> dict[str, object]:
    """Prior effects are facts; neither native locators nor previous read access carry over."""
    effects = checkpoint.get("effects", [])
    return {
        "effects": [
            {key: value for key, value in effect.items() if key in {"tool", "status", "effect"}}
            if private_tool_body(name) or name in _CURRENT_READ_REQUIRED
            else effect
            for effect in effects
            if (name := effect.get("tool")) is not None
        ] if isinstance(effects, list) else [],
        "resources": checkpoint.get("resources", []),
        "previous_clarifications": checkpoint.get("previous_clarifications", []),
    }


def _merge_media(previous: Mapping[str, object], current: Mapping[str, object]) -> list[dict[str, object]]:
    # Preserve independently selected sources and ordered references across re-asks.
    selected: dict[tuple[object, ...], dict[str, object]] = {}
    for item in (*checkpoint_media(previous), *checkpoint_media(current)):
        role, record = item["role"], item.get("record")
        if ref := item.get("resource_ref"):
            key = ("asset", ref)
        elif isinstance(record, Mapping):
            key = ("record", record["native_id"], record["revision"], record["index"])
        else:
            key = (role, item.get("digest") or arguments_digest(item))
        if key not in selected or (selected[key]["role"] == "input" and role != "input"):
            selected[key] = item
    return list(selected.values())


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
    if media := _merge_media(previous, current):
        result["media"] = media
    for key in ("input_sources", "previous_clarifications"):
        old, new = previous.get(key), current.get(key)
        if isinstance(old, list) or isinstance(new, list):
            entries = list(old) if isinstance(old, list) else []
            if isinstance(new, list):
                entries.extend(entry for entry in new if entry not in entries)
            result[key] = entries
    if len(json.dumps(result, ensure_ascii=False)) > 200000:
        raise ValueError("Task continuation exceeds durable checkpoint size")
    return result
