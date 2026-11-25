"""Source provenance stored in the same transaction as fact writes and evidence consumption."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence

from sqlalchemy import select, tuple_

from .models import MemoryProvenance
from ..temporal import model_time_evidence


def captured_sources(episodes: Sequence[Mapping[str, object]]) -> tuple[dict[str, object], ...]:
    sources: dict[str, dict[str, object]] = {}
    for episode in episodes:
        inputs = episode.get("inputs")
        if not isinstance(inputs, list):
            continue
        for item in inputs:
            if not isinstance(item, Mapping):
                continue
            evidence = item.get("time_evidence")
            if not isinstance(evidence, Mapping) or not isinstance(evidence.get("source_ref"), str):
                continue
            source = dict(evidence)
            source["turn_id"] = episode.get("turn_id")
            sources.setdefault(str(evidence["source_ref"]), source)
    return tuple(sources.values())


def item_sources(source_refs: Sequence[str], sources: Sequence[Mapping[str, object]]) -> list[dict[str, object]]:
    index = {str(source["source_ref"]): source for source in sources if isinstance(source.get("source_ref"), str)}
    if any(reference not in index for reference in source_refs):
        raise ValueError("Memory extraction cites a source outside its captured member evidence")
    # Missing old extraction references never establish an origin date.
    return [dict(index[reference]) for reference in dict.fromkeys(source_refs)]


def _sources(raw: str) -> list[dict[str, object]]:
    value = json.loads(raw)
    if not isinstance(value, list) or any(not isinstance(item, dict) for item in value):
        raise ValueError("Stored memory provenance is invalid")
    return value


async def write_provenance(
    db, record_kind: str, record_id: int, *, temporal_kind: str,
    sources: Sequence[Mapping[str, object]], replace_origin: bool, new_record: bool = False,
) -> None:
    row = await db.get(MemoryProvenance, (record_kind, record_id))
    captured = [dict(source) for source in sources]
    if row is None:
        row = MemoryProvenance(
            record_kind=record_kind, record_id=record_id,
            temporal_kind=temporal_kind if new_record or replace_origin else "unknown",
            origin_json=json.dumps(captured if new_record or replace_origin else [], ensure_ascii=False),
            support_json="[]",
        )
        db.add(row)
    elif replace_origin or new_record:
        row.temporal_kind = temporal_kind
        row.origin_json = json.dumps(captured, ensure_ascii=False)
        row.support_json = "[]"
    if not new_record and not replace_origin:
        support = {str(item.get("source_ref")): item for item in _sources(row.support_json)}
        for item in captured:
            support.setdefault(str(item.get("source_ref")), item)
        # Reinforcement is new support, never a replacement date for the old event.
        row.support_json = json.dumps(list(support.values())[-64:], ensure_ascii=False)


async def read_provenance(db, keys: Sequence[tuple[str, int]]) -> dict[tuple[str, int], dict[str, object]]:
    result = {}
    for offset in range(0, len(keys), 100):
        rows = (await db.scalars(select(MemoryProvenance).where(
            tuple_(MemoryProvenance.record_kind, MemoryProvenance.record_id).in_(keys[offset : offset + 100])
        ))).all()
        for row in rows:
            result[(row.record_kind, row.record_id)] = {
                "temporal_kind": row.temporal_kind,
                "source_evidence": _sources(row.origin_json),
                "supporting_evidence": _sources(row.support_json),
            }
    return result


def unknown_provenance() -> dict[str, object]:
    return {"temporal_kind": "unknown", "source_evidence": [], "supporting_evidence": []}


def model_provenance(provenance: Mapping[str, object]) -> dict[str, object]:
    """Keep full provenance host-side while projecting only source chronology into prompts."""
    result: dict[str, object] = {"temporal_kind": provenance.get("temporal_kind", "unknown")}
    for key in ("source_evidence", "supporting_evidence"):
        sources = provenance.get(key)
        result[key] = [model_time_evidence(source) for source in sources if isinstance(source, Mapping)] \
            if isinstance(sources, Sequence) else []
    return result


def prompt_memory(text: str, provenance: Mapping[str, object]) -> str:
    """Keep existing string-list consumers while making chronology explicit data."""
    return json.dumps({"text": text, **model_provenance(provenance)}, ensure_ascii=False, separators=(",", ":"))
