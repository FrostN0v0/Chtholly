"""One-time llm_chat key migration and startup diagnostics, never runtime aliases."""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from types import MappingProxyType


# Paths cover retained pre-migration fields, including SVG.
# The retired forward-image name is accepted only by the one-time CLI.
FLAT_TO_NESTED: Mapping[str, tuple[str, ...]] = MappingProxyType({
    "default_persona": ("persona", "default_persona"),
    "personas": ("persona", "personas"),
    "model": ("chat", "model"),
    "model_request_timeout": ("chat", "request_timeout"),
    "media_request_timeout": ("chat", "media_request_timeout"),
    "ask_enabled": ("chat", "questions", "enabled"),
    "ask_expiry_hours": ("chat", "questions", "expiry_hours"),
    "max_input_tokens": ("context", "max_input_tokens"),
    "output_reserve_tokens": ("context", "output_reserve_tokens"),
    "context_rollover_ratio": ("context", "rollover_ratio"),
    "context_min_recent_turns": ("context", "min_recent_turns"),
    "context_inline_event_chars": ("context", "inline_event_chars"),
    "session_idle_minutes": ("context", "idle_minutes"),
    "session_max_turns": ("context", "max_turns"),
    "session_handoff_timeout": ("context", "handoff", "timeout"),
    "session_handoff_source_max_chars": ("context", "handoff", "source_max_chars"),
    "session_handoff_max_chars": ("context", "handoff", "max_chars"),
    "archived_session_read_limit": ("context", "archived_session_read_limit"),
    "event_payload_delivery_max_chars": ("context", "event_payload_delivery_max_chars"),
    "channel_context_enabled": ("context", "channel", "enabled"),
    "channel_context_messages": ("context", "channel", "messages"),
    "merged_forward_fetch_timeout": ("context", "forward", "fetch_timeout"),
    "merged_forward_max_messages": ("context", "forward", "max_messages"),
    "merged_forward_max_chars_per_message": ("context", "forward", "max_chars_per_message"),
    "merged_forward_max_total_chars": ("context", "forward", "max_total_chars"),
    "merged_forward_max_images": ("context", "forward", "max_images"),
    "merged_forward_max_described_images": ("context", "forward", "max_images"),
    "eval_model": ("memory", "extraction", "model"),
    "eval_request_timeout": ("memory", "extraction", "request_timeout"),
    "relationship_eval_batch_size": ("memory", "extraction", "batch_size"),
    "relationship_eval_debounce_seconds": ("memory", "extraction", "debounce_seconds"),
    "memory_eval_profile_fact_limit": ("memory", "extraction", "profile_fact_limit"),
    "memory_enabled": ("memory", "enabled"),
    "memory_embedding_model": ("memory", "embedding", "model"),
    "memory_embedding_api_key": ("memory", "embedding", "api_key"),
    "memory_embedding_base_url": ("memory", "embedding", "base_url"),
    "memory_top_profile_facts": ("memory", "top_profile_facts"),
    "memory_top_memories": ("memory", "top_memories"),
    "memory_min_importance": ("memory", "min_importance"),
    "memory_min_similarity": ("memory", "min_similarity"),
    "memory_dedup_similarity": ("memory", "dedup_similarity"),
    "memory_prompt_dedup_similarity": ("memory", "prompt_dedup_similarity"),
    "profile_alias_similarity": ("memory", "profile_alias_similarity"),
    "profile_value_similarity": ("memory", "profile_value_similarity"),
    "profile_fact_min_confidence": ("memory", "profile_fact_min_confidence"),
    "memory_max_records_per_user": ("memory", "max_records_per_user"),
    "image_generation_model": ("media", "images", "generation", "model"),
    "image_generation_svg_model": ("media", "images", "generation", "svg_model"),
    "image_generation_timeout": ("media", "images", "generation", "timeout"),
    "image_generation_quality": ("media", "images", "generation", "quality"),
    "image_generation_output_format": ("media", "images", "generation", "output_format"),
    "image_generation_output_compression": ("media", "images", "generation", "output_compression"),
    "image_understanding_enabled": ("media", "images", "understanding", "enabled"),
    "image_describe_prompt": ("media", "images", "understanding", "describe_prompt"),
    "image_describe_max_per_message": ("media", "images", "understanding", "max_per_message"),
    "image_tags_enabled": ("media", "images", "tagging", "enabled"),
    "image_tag_model": ("media", "images", "tagging", "model"),
    "image_tag_prompt": ("media", "images", "tagging", "prompt"),
    "tag_batch_size": ("media", "images", "tagging", "batch_size"),
    "tag_concurrency": ("media", "images", "tagging", "concurrency"),
    "image_match_min_similarity": ("media", "images", "retrieval", "min_similarity"),
    "image_top_candidates": ("media", "images", "retrieval", "top_candidates"),
    "tts_enabled": ("media", "speech", "enabled"),
    "tts_max_chars": ("media", "speech", "max_chars"),
    "web_search_enabled": ("web", "enabled"),
    "web_search_max_calls_per_generation": ("web", "search_max_calls_per_generation"),
    "web_page_max_calls_per_generation": ("web", "page_max_calls_per_generation"),
    "web_total_max_calls_per_generation": ("web", "total_max_calls_per_generation"),
    "exa_api_key": ("web", "exa", "api_key"),
    "exa_search_type": ("web", "exa", "search_type"),
    "exa_search_category": ("web", "exa", "search_category"),
    "exa_include_domains": ("web", "exa", "include_domains"),
    "exa_exclude_domains": ("web", "exa", "exclude_domains"),
    "exa_start_published_date": ("web", "exa", "start_published_date"),
    "exa_end_published_date": ("web", "exa", "end_published_date"),
    "web_search_max_results": ("web", "search_max_results"),
    "web_search_timeout": ("web", "search_timeout"),
    "web_page_max_chars": ("web", "page_max_chars"),
    "web_artifacts_public_url": ("web", "artifacts", "public_url"),
    "web_artifacts_capture_url": ("web", "artifacts", "capture_url"),
    "web_artifacts_capture_token": ("web", "artifacts", "capture_token"),
    "web_artifacts_ttl_hours": ("web", "artifacts", "ttl_hours"),
    "delivery_min_interval_seconds": ("delivery", "min_interval_seconds"),
    "delivery_default_interval_seconds": ("delivery", "default_interval_seconds"),
    "delivery_max_interval_seconds": ("delivery", "max_interval_seconds"),
    "plugin_workshop_enabled": ("tools", "plugin_workshop_enabled"),
})

NESTED_GROUPS = frozenset(path[0] for path in FLAT_TO_NESTED.values()) | {
    "participation", "group_knowledge", "content", "guardrails", "operations", "qq", "workspaces",
}
RETIRED_FLAT_KEYS = frozenset({
    "allowed_commands",
    "channel_message_max_images",
    "delivery_max_text_messages_per_generation",
    "delivery_max_text_chars_per_message",
    "delivery_max_forward_nodes",
    "delivery_max_forward_chars_per_node",
    "delivery_max_total_text_chars_per_generation",
    "delivery_max_media_messages_per_generation",
    "companion_decision_api_key",
    "companion_speaking_threshold",
    "companion_decision_timeout",
    "companion_model",
    "companion_request_timeout",
    "companion_reflection_interval_minutes",
    "companion_daily_reflections",
    "companion_input_chars",
    "companion_output_tokens",
    "companion_daily_contacts",
    "companion_contact_interval_minutes",
    "companion_member_idle_days",
})
RETIRED_NESTED_KEYS = MappingProxyType({
    "tools": frozenset({"allowed_commands"}),
    "qq": frozenset({"companion_groups"}),
    "context.channel": frozenset({"message_max_images"}),
    "content": frozenset({"file_max_calls"}),
    "content.x": frozenset({"max_calls"}),
    "delivery": frozenset({
        "max_text_messages_per_generation",
        "max_text_chars_per_message",
        "max_forward_nodes",
        "max_forward_chars_per_node",
        "max_total_text_chars_per_generation",
        "max_media_messages_per_generation",
    }),
})
RETIRED_PARTICIPATION_KEYS = frozenset({"decision_api_key", "speaking_threshold", "decision_timeout"})
RETIRED_CONTACT_KEYS = frozenset({"daily_limit", "min_interval_minutes", "member_idle_days", "review"})
RETIRED_REVIEW_KEYS = frozenset({"model", "request_timeout", "interval_minutes", "daily_limit", "input_chars", "output_tokens"})
MIGRATION_COMMAND = "uv run python scripts/migrate_llm_chat_config.py PATH --apply"


def retired_nested_settings(values: Mapping[str, object]) -> Iterator[tuple[Mapping[str, object], str, str]]:
    """Yield the source mapping and path of each retired nested field."""
    for path, keys in RETIRED_NESTED_KEYS.items():
        section = values
        for part in path.split("."):
            child = section.get(part)
            if not isinstance(child, Mapping):
                break
            section = child
        else:
            for key in section:
                if key in keys:
                    yield section, key, f"{path}.{key}"


def legacy_llm_chat_keys(values: Mapping[str, object]) -> tuple[str, ...]:
    """Identify obsolete paths without reading their values into diagnostics."""
    keys = [key for key in values if key in FLAT_TO_NESTED or key in RETIRED_FLAT_KEYS or key == "proactive_contact"]
    keys.extend(path for _, _, path in retired_nested_settings(values))
    participation = values.get("participation")
    if isinstance(participation, Mapping):
        keys.extend(f"participation.{key}" for key in participation if key in RETIRED_PARTICIPATION_KEYS)
    return tuple(keys)


def legacy_config_diagnostic(values: Mapping[str, object]) -> str | None:
    """Explain old configuration without accepting it as a runtime format."""
    keys = legacy_llm_chat_keys(values)
    if not keys:
        return None
    return f"Retired llm_chat settings: {', '.join(keys)}. Run {MIGRATION_COMMAND} (omit --apply for dry-run)."
