"""Strict host handoff of a committed, life-free contact planning capability."""

from __future__ import annotations

from collections.abc import Mapping

from utils.companion_core import ContactProposal

from .types import CommittedReview

_ORIGIN_FIELDS = frozenset({"scope_id", "persona_key", "policy_revision", "context_revision", "review_ref", "proposal_digest"})


def build_opportunity(origin: CommittedReview, proposal: ContactProposal) -> dict[str, object]:
    payload = {
        "version": 2,
        "origin": {field: getattr(origin, field) for field in _ORIGIN_FIELDS},
        "proposal": proposal.model_dump(mode="json"),
    }
    validate_opportunity(payload)
    return payload


def validate_opportunity(payload: object, *, scope_id: int | None = None) -> tuple[CommittedReview, ContactProposal]:
    if not isinstance(payload, Mapping) or set(payload) != {"version", "origin", "proposal"} or type(payload["version"]) is not int or payload["version"] != 2:
        raise ValueError("Invalid contact opportunity")
    origin = payload["origin"]
    if not isinstance(origin, Mapping) or set(origin) != _ORIGIN_FIELDS:
        raise ValueError("Invalid committed review origin")
    for field in ("scope_id", "policy_revision", "context_revision"):
        if type(origin[field]) is not int or origin[field] < (1 if field == "scope_id" else 0):
            raise ValueError("Invalid contact policy revision")
    for field in ("persona_key", "review_ref"):
        if not isinstance(origin[field], str) or not origin[field].strip() or len(origin[field]) > 200:
            raise ValueError("Invalid committed review identity")
    digest = origin["proposal_digest"]
    if not isinstance(digest, str) or len(digest) != 64 or any(char not in "0123456789abcdef" for char in digest):
        raise ValueError("Invalid committed proposal digest")
    if scope_id is not None and origin["scope_id"] != scope_id:
        raise ValueError("Contact opportunity belongs to another scope")
    return CommittedReview(**dict(origin)), ContactProposal.model_validate(payload["proposal"])
