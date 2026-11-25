"""Import-safe grounded contact planning and scheduling contracts."""

from .models import (
    AttentionUpdate,
    ContactActionWindow,
    ContactProposal,
    ReflectionProposal,
    ReflectionValidationError,
    parse_reflection,
)
from .policy import (
    USER_QUIET_GRACE_MINUTES,
    CompanionLimits,
    CompanionPolicyError,
    contact_ready,
    next_review_at,
    normalize_limits,
)
from .prompts import build_reflection_prompt, build_reflection_system

__all__ = [
    "AttentionUpdate",
    "CompanionLimits",
    "CompanionPolicyError",
    "ContactProposal",
    "ContactActionWindow",
    "ReflectionProposal",
    "ReflectionValidationError",
    "USER_QUIET_GRACE_MINUTES",
    "build_reflection_prompt",
    "build_reflection_system",
    "contact_ready",
    "next_review_at",
    "normalize_limits",
    "parse_reflection",
]
