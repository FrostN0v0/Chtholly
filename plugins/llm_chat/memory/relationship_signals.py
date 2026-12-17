"""Accept only small, explicitly cited observations from the memory extractor."""

from __future__ import annotations

from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass

# Models choose a factual signal, never a score, identity, or scope.
SIGNALS = {
    "appreciation": ("affection", 1),
    "direct_hostility": ("affection", -1),
    "accountability": ("trust", 1),
    "boundary_respected": ("trust", 1),
    "boundary_violated": ("trust", -1),
}
_SIGNAL_LIMIT = 32


@dataclass(frozen=True, slots=True)
class RelationshipSignal:
    source_ref: str
    quote: str
    kind: str


def parse_relationship_signals(items: list[object]) -> tuple[RelationshipSignal, ...]:
    result = []
    for item in items[:_SIGNAL_LIMIT]:
        if not isinstance(item, Mapping) or item.keys() != {"source_ref", "quote", "kind"}:
            continue
        ref, quote, kind = item["source_ref"], item["quote"], item["kind"]
        if (
            isinstance(ref, str) and 0 < len(ref) <= 128
            and isinstance(quote, str) and 0 < len(quote) <= 240 and quote.strip() == quote
            and isinstance(kind, str) and kind in SIGNALS
        ):
            result.append(RelationshipSignal(ref, quote, kind))
    return tuple(result)


def relationship_inputs(episodes: Sequence[Mapping[str, object]]) -> Iterator[tuple[int, str, str, Mapping[str, object]]]:
    for episode in episodes:
        turn_id, inputs = episode.get("turn_id"), episode.get("inputs")
        if type(turn_id) is not int or not isinstance(inputs, list):
            continue
        for item in inputs:
            if not isinstance(item, Mapping) or item.get("relationship_eligible") is not True:
                continue
            own_text, time = item.get("text"), item.get("time_evidence")
            if isinstance(own_text, str) and own_text.strip() and isinstance(time, Mapping):
                if isinstance(ref := time.get("source_ref"), str):
                    yield turn_id, ref, own_text, time
