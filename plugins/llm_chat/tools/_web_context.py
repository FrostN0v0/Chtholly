"""Shared configuration and lazy client construction for web tools."""

from __future__ import annotations

from typing import TYPE_CHECKING
from typing import Protocol
from dataclasses import dataclass
from collections.abc import Callable

from ..config import LLMChatConfig
from ..web.exa import ExaWebClient
from ..web.policy import WebAccessLimits, normalize_web_access_limits

if TYPE_CHECKING:
    from entari_plugin_browser import PlaywrightService


class WebClientFactory(Protocol):
    def __call__(
        self,
        api_key: str,
        *,
        timeout: float,
        search_type: str,
        category: str | None,
        include_domains: list[str],
        exclude_domains: list[str],
        start_published_date: str | None,
        end_published_date: str | None,
        max_page_chars: int,
    ) -> ExaWebClient: ...


@dataclass
class WebToolContext:
    """Shared administrator limits and lazy Exa client for both web tools."""

    config: LLMChatConfig
    limits: WebAccessLimits
    get_client: Callable[[], ExaWebClient] | None
    log_info: Callable[[str], object]
    get_browser: Callable[[], PlaywrightService] | None = None
    public_read: bool = False


def build_web_tool_context(
    config: LLMChatConfig,
    log_info: Callable[[str], object],
    log_warning: Callable[[str], object],
    *,
    client_factory: WebClientFactory = ExaWebClient,
    get_browser_service: Callable[[], PlaywrightService] | None = None,
) -> WebToolContext | None:
    """Build enabled web-tool dependencies without opening a client eagerly."""

    limits = normalize_web_access_limits(
        config.web.search_max_calls_per_generation,
        config.web.page_max_calls_per_generation,
        config.web.total_max_calls_per_generation,
    )
    if not config.web.enabled:
        log_info("web search tools disabled by configuration")
        return None

    api_key = (config.web.exa.api_key or "").strip()
    if not api_key or "${{" in api_key or "}}" in api_key:
        if get_browser_service is None:
            log_warning("web search tools disabled: web.exa.api_key is required")
            return None
        log_warning("Exa web search is disabled: web.exa.api_key is required")
        return WebToolContext(config, limits, None, log_info, get_browser_service, public_read=True)

    client: ExaWebClient | None = None

    def get_client() -> ExaWebClient:
        nonlocal client
        if client is None:
            client = client_factory(
                api_key,
                timeout=config.web.search_timeout,
                search_type=config.web.exa.search_type,
                category=config.web.exa.search_category,
                include_domains=config.web.exa.include_domains,
                exclude_domains=config.web.exa.exclude_domains,
                start_published_date=config.web.exa.start_published_date,
                end_published_date=config.web.exa.end_published_date,
                max_page_chars=config.web.page_max_chars,
            )
        return client

    return WebToolContext(config, limits, get_client, log_info, get_browser_service, public_read=get_browser_service is not None)
