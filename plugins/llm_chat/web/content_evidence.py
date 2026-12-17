"""Record source locators only for content the reader actually returned."""

from __future__ import annotations

from typing import Any

from .policy import normalize_public_url
from ..core.types import JSONType
from ..core.tool_trace import record_tool_evidence


def cite_web_page(data: dict[str, Any]) -> dict[str, JSONType]:
    if not data["content"].strip():
        return data
    citation: dict[str, JSONType] = {"url": normalize_public_url(data["url"]), "kind": data["source_type"]}
    transcript = data.get("transcript")
    locations = []
    if transcript:
        cues = transcript["cues"]
        locations = [
            {"from_seconds": cue["start_seconds"], "to_seconds": cue["end_seconds"]} for cue in cues
        ]
        if "part" in transcript:
            citation["part"] = transcript["part"]
        if transcript.get("language"):
            citation["language"] = transcript["language"]
    record_tool_evidence({"sources": [{**citation, "locations": locations} if locations else citation]})
    return {**data, "citation": citation}
