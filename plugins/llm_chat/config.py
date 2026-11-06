"""Configuration model and built-in prompt scaffold for llm_chat."""

from typing import Literal
from dataclasses import field

from arclet.entari import BasicConfModel

from .core.prompts import (
    DEFAULT_PERSONA,
    DEFAULT_IMAGE_TAG_PROMPT,
    DEFAULT_PERSONA_APPEARANCE,
    DEFAULT_IMAGE_DESCRIBE_PROMPT,
)
from .core.delivery import DEFAULT_DELIVERY_LIMITS
from .core.personality import validate_personas, validate_persona_definition
from .core.image_options import ImageEditOutputFormat


class PersonaConfig(BasicConfModel, extra="forbid"):
    name: str
    """Display name of this persona."""
    prompt: str
    """Identity, personality, speaking style and media preferences only."""
    reference_image: str | None = None
    """Safe relative reference path uploaded to the image model when selected, never through chat descriptions."""
    appearance: str = ""
    """Optional visual appearance used with this persona's reference image."""

    def __post_init__(self) -> None:
        validate_persona_definition(self)
        if self.reference_image is not None:
            from .core.self_reference import resolve_self_reference_image

            if resolve_self_reference_image(self.reference_image) is None:
                raise ValueError("Persona reference image must be an existing safe file below resources/image")


def _default_personas() -> dict[str, PersonaConfig]:
    return {"chtholly": PersonaConfig(name="珂朵莉", prompt=DEFAULT_PERSONA, appearance=DEFAULT_PERSONA_APPEARANCE)}


class LLMChatConfig(BasicConfModel, extra="forbid"):
    default_persona: str = "chtholly"
    """Persona selected when a scope has no valid stored selection."""
    personas: dict[str, PersonaConfig] = field(default_factory=_default_personas)
    """Independent persona profiles and their matching reference images."""

    def __post_init__(self) -> None:
        if (
            isinstance(self.channel_context_messages, bool)
            or not isinstance(self.channel_context_messages, int)
            or not 1 <= self.channel_context_messages <= 50
        ):
            raise ValueError("channel_context_messages must be an integer between 1 and 50")
        validate_personas(self)
        from utils.companion_core import normalize_limits

        normalize_limits(
            {
                "request_timeout": self.companion_request_timeout,
                "reflection_interval_minutes": self.companion_reflection_interval_minutes,
                "daily_reflections": self.companion_daily_reflections,
                "daily_contacts": self.companion_daily_contacts,
                "contact_interval_minutes": self.companion_contact_interval_minutes,
                "member_idle_days": self.companion_member_idle_days,
                "input_chars": self.companion_input_chars,
                "output_tokens": self.companion_output_tokens,
            }
        )
        from utils.companion_core.speech import validate_speech_settings

        validate_speech_settings(self.companion_speaking_threshold, self.companion_decision_timeout)
        if self.companion_decision_api_key is not None and not isinstance(self.companion_decision_api_key, str):
            raise ValueError("companion_decision_api_key must be a string or null")
        if not isinstance(self.ask_enabled, bool):
            raise ValueError("ask_enabled must be a boolean")
        if isinstance(self.ask_expiry_hours, bool) or not isinstance(self.ask_expiry_hours, int):
            raise ValueError("ask_expiry_hours must be an integer between 1 and 168")
        if not 1 <= self.ask_expiry_hours <= 168:
            raise ValueError("ask_expiry_hours must be an integer between 1 and 168")

    companion_decision_api_key: str | None = field(default=None, repr=False)
    """Official OpenAI Decisions credential; use an OPENAI_DECISIONS_API_KEY environment reference."""
    companion_speaking_threshold: float = 75.0
    """Minimum normalized Decisions score for unaddressed companion-group admission, from 0 to 100."""
    companion_decision_timeout: float = 5.0
    """Total seconds allowed for bounded group context and one official Decisions request."""

    companion_model: str | None = None
    """Model for private companion reflection; None uses the current chat model."""
    companion_request_timeout: float = 60.0
    """Single reflection request deadline; automatic provider retries remain disabled."""
    companion_reflection_interval_minutes: int = 60
    """Default internal review interval in explicitly enabled scopes; this is not a sending schedule."""
    companion_daily_reflections: int = 12
    """Durable Shanghai-calendar-day model review budget per enabled scope."""
    companion_daily_contacts: int = 24
    """Daily runaway guard per member and scope; not a sending target. Zero disables autonomous contacts."""
    companion_contact_interval_minutes: int = 5
    """Fixed minimum outbound contact gap in minutes; no-reply backoff is disabled."""
    companion_member_idle_days: int = 14
    """Maximum age of a real member interaction considered for autonomous contact."""
    companion_input_chars: int = 32000
    """Maximum combined reflection input characters, including bounded member evidence."""
    companion_output_tokens: int = 4096
    """Maximum output tokens requested for one structured companion reflection."""

    max_input_tokens: int = 48000
    """Maximum input token budget for one chat model request."""
    output_reserve_tokens: int = 8000
    """Input space reserved for the model's response."""
    context_rollover_ratio: float = 0.75
    """Create a continuation session once retained context reaches this share of the input budget."""
    context_min_recent_turns: int = 4
    """Minimum number of complete recent turns retained when a single turn exceeds the normal budget."""
    context_inline_event_chars: int = 4000
    """Maximum inline JSON characters per tool arguments or result before an event reference is used."""
    session_idle_minutes: int = 360
    """Idle duration that closes the current context session before the next turn."""
    session_max_turns: int = 40
    """Maximum completed turns retained in one context session before continuation rollover."""
    session_handoff_timeout: float = 45.0
    """Maximum duration for one structured continuation handoff generation."""
    session_handoff_source_max_chars: int = 24000
    """Maximum event summary characters exposed to handoff generation."""
    session_handoff_max_chars: int = 6000
    """Maximum serialized characters stored in one structured handoff."""
    archived_session_read_limit: int = 10
    """Maximum archived sessions returned by one model history query."""
    event_payload_delivery_max_chars: int = 12000
    """Maximum stored event payload characters returned by one model history query."""
    ask_enabled: bool = True
    """Allow durable clarification questions during real member conversations."""
    ask_expiry_hours: int = 24
    """Hours before an unanswered clarification expires, from one hour to seven days."""
    web_artifacts_public_url: str = ""
    """Dedicated HTTPS preview origin; empty disables web artifact tools."""
    web_artifacts_capture_url: str = "http://127.0.0.1:8131/internal/capture"
    """Loopback endpoint of the isolated artifact screenshot service."""
    web_artifacts_capture_token: str = ""
    """Private capture credential; inject through an environment reference."""
    web_artifacts_ttl_hours: int = 24
    """Lifetime of each immutable public preview and source download, at most seven days."""
    merged_forward_fetch_timeout: float = 15.0
    """Timeout for one OneBot get_forward_msg request."""
    merged_forward_max_messages: int = 200
    """Maximum forwarded nodes exposed to one chat generation."""
    merged_forward_max_chars_per_message: int = 2000
    """Maximum normalized characters retained from one forwarded node."""
    merged_forward_max_total_chars: int = 32000
    """Maximum combined forwarded-node characters exposed per generation."""
    merged_forward_max_images: int = 12
    """Maximum forwarded images read in one generation, with original references preserved."""
    channel_message_max_images: int = 12
    """Maximum channel-message images exposed as generation-local references per history page."""
    channel_context_enabled: bool = False
    """Preload recent prior messages for ordinary addressed public chat only; disabled by default."""
    channel_context_messages: int = 10
    """Maximum prior messages to preload (1-50); no image recognition, subject to joint character and token budgets."""
    model: str | None = None
    """Model alias for conversation; None uses the llm plugin default."""
    eval_model: str | None = None
    """Model alias for relationship evaluation; None uses the main model."""
    model_request_timeout: float = 90.0
    """Per-completion timeout for the main chat model."""
    media_request_timeout: float = 300.0
    """Per-completion timeout when the latest user explicitly requests media."""
    image_generation_model: str | None = None
    """Dedicated model alias/name for original generation and source-image editing; None disables both tools."""
    image_generation_svg_model: str | None = "gpt-6.1-sol"
    """Official author-model ID for SVG only, on the same image API; None omits model selection."""
    image_generation_timeout: float = 300.0
    """Maximum duration of one image generation or editing request."""
    image_generation_quality: Literal["auto", "low", "medium", "high", "xhigh", "max"] = "auto"
    """Provider quality override; auto omits the parameter and xhigh/max may cost more and take longer."""
    image_generation_output_format: ImageEditOutputFormat = "webp"
    """Shared generation/edit format; SVG is a generation-only per-call option."""
    image_generation_output_compression: int = 90
    """Provider compression percentage for JPEG and WebP output."""
    eval_request_timeout: float = 60.0
    """Per-completion timeout for the relationship evaluator."""
    relationship_eval_batch_size: int = 8
    """Maximum complete, previously unprocessed interactions per evaluator request."""
    relationship_eval_debounce_seconds: float = 2.0
    """Bounded background coalescing window; the first interaction starts the timer."""
    memory_enabled: bool = True
    """Enable long-term profile and semantic memory retrieval."""
    memory_embedding_model: str = "volcengine/doubao-embedding-vision-251215"
    """Embedding model; '-vision-' models use Ark's multimodal endpoint."""
    memory_embedding_api_key: str | None = None
    """Embedding API key; set from env in entari.yml."""
    memory_embedding_base_url: str = "https://ark.cn-beijing.volces.com/api/v3"
    """Embedding API base URL."""
    memory_top_profile_facts: int = 6
    """Max stable profile facts injected into the chat prompt."""
    memory_top_memories: int = 3
    """Max semantically relevant memories injected into the chat prompt."""
    memory_min_importance: float = 0.60
    """Minimum importance for persisted and prompt-visible episodic memories."""
    memory_min_similarity: float = 0.35
    """Minimum cosine similarity for relevant episodic memories."""
    memory_dedup_similarity: float = 0.88
    """Cosine threshold treating a new memory as duplicate of a stored one."""
    memory_prompt_dedup_similarity: float = 0.86
    """Cosine threshold collapsing similar memories only in prompt retrieval."""
    profile_alias_similarity: float = 0.88
    """Cosine threshold grouping same-category profile aliases at read time."""
    memory_eval_profile_fact_limit: int = 50
    """Max grouped profile facts exposed to the relationship evaluator."""
    profile_value_similarity: float = 0.90
    """Cosine threshold treating a patch value as the same fact (reinforce)."""
    profile_fact_min_confidence: float = 0.55
    """Minimum confidence for storing and injecting stable profile facts."""
    memory_max_records_per_user: int = 200
    """Max episodic memory rows kept per user/channel."""
    web_search_enabled: bool = False
    """Register Exa search and content retrieval tools for llm_chat."""
    web_search_max_calls_per_generation: int = 16
    """Maximum web_search calls allowed in one chat generation."""
    web_page_max_calls_per_generation: int = 24
    """Maximum read_web_page and screenshot calls allowed in one chat generation."""
    web_total_max_calls_per_generation: int = 32
    """Maximum combined web tool calls allowed in one chat generation."""
    exa_api_key: str | None = None
    """Exa API key; set from env in entari.yml."""
    exa_search_type: Literal["auto", "fast", "deep-lite", "deep", "deep-reasoning", "neural", "instant"] = "auto"
    """Exa search algorithm used for web_search."""
    exa_search_category: (
        Literal["company", "news", "publication", "personal site", "financial report", "people"] | None
    ) = None
    """Optional Exa data category applied to every search."""
    exa_include_domains: list[str] = field(default_factory=list)
    """Optional domain allowlist passed to Exa search."""
    exa_exclude_domains: list[str] = field(default_factory=list)
    """Optional domain denylist passed to Exa search."""
    exa_start_published_date: str | None = None
    """Optional inclusive lower publication-date filter in ISO 8601 form."""
    exa_end_published_date: str | None = None
    """Optional inclusive upper publication-date filter in ISO 8601 form."""
    web_search_max_results: int = 5
    """Maximum search results returned to the model."""
    web_search_timeout: float = 30.0
    """Per-request Exa timeout, clamped to the provider range."""
    web_page_max_chars: int = 16000
    """Maximum retrieved page characters returned to the model."""
    delivery_min_interval_seconds: float = DEFAULT_DELIVERY_LIMITS.min_interval_seconds
    """Minimum paced interval between delivery attempts."""
    delivery_default_interval_seconds: float = DEFAULT_DELIVERY_LIMITS.default_interval_seconds
    """Default paced interval between delivery attempts."""
    delivery_max_interval_seconds: float = DEFAULT_DELIVERY_LIMITS.max_interval_seconds
    """Maximum model-requested paced interval."""
    delivery_max_text_messages_per_generation: int = DEFAULT_DELIVERY_LIMITS.max_text_messages
    """Maximum text-bearing send_msg calls reserved in one generation."""
    delivery_max_text_chars_per_message: int = DEFAULT_DELIVERY_LIMITS.max_text_chars_per_message
    """Maximum visible characters in one text-bearing send_msg message."""
    delivery_max_forward_nodes: int = DEFAULT_DELIVERY_LIMITS.max_forward_nodes
    """Maximum normalized nodes in one merged forward."""
    delivery_max_forward_chars_per_node: int = DEFAULT_DELIVERY_LIMITS.max_forward_chars_per_node
    """Maximum normalized characters in one merged-forward node."""
    delivery_max_total_text_chars_per_generation: int = DEFAULT_DELIVERY_LIMITS.max_total_text_chars
    """Maximum normalized tool-delivered text characters per generation."""
    delivery_max_media_messages_per_generation: int = DEFAULT_DELIVERY_LIMITS.max_media_messages
    """Maximum media sends reserved before text delivery in one generation."""
    plugin_workshop_enabled: bool = False
    """Register superuser-only workshop tools for separate acceptance and native activation."""
    tts_enabled: bool = True
    """Effective only when the tts_service plugin is installed."""
    tts_max_chars: int = 80
    """synthesize_speech truncates text to this limit at sentence boundaries."""
    image_tags_enabled: bool = True
    """Tag local images with vision keywords on startup."""
    image_tag_model: str | None = None
    """Model alias/name for image tagging; None uses the llm plugin default."""
    image_tag_prompt: str = DEFAULT_IMAGE_TAG_PROMPT
    """Vision system prompt for image tag extraction."""
    image_understanding_enabled: bool = True
    """Enable inbound image understanding; vision-capable chat models receive images directly."""
    image_describe_prompt: str = DEFAULT_IMAGE_DESCRIBE_PROMPT
    """Fallback vision prompt used when the chat model cannot receive images directly."""
    image_describe_max_per_message: int = 3
    """Max inbound images attached or described per message; extras degrade to bare placeholders."""
    tag_batch_size: int = 20
    """Max images tagged per startup pass."""
    tag_concurrency: int = 4
    """Concurrent vision/embedding requests per tagging pass."""
    image_match_min_similarity: float = 0.30
    """Minimum cosine similarity for semantic image retrieval."""
    image_top_candidates: int = 8
    """Random pick pool size among top semantic image matches."""
    allowed_commands: list[str] = field(default_factory=list)
    """Command whitelist for the call_plugin tool."""
