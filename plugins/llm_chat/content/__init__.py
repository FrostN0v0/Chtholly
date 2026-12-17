"""Read-only access to content actually posted or published."""

from __future__ import annotations

from typing import TYPE_CHECKING
from collections.abc import Callable

from pydantic import Field

from ..config_base import ConfigSection

if TYPE_CHECKING:
    from arclet.entari.plugin.model import PluginDispatcher
    from entari_plugin_browser import PlaywrightService

    from ..config import LLMChatConfig
    from ..core.types import JSONType


class XSettings(ConfigSection):
    bearer_token: str | None = Field(
        default=None, title="X Bearer Token", description="留空时不启用 X 专用读取和搜索。",
        repr=False, json_schema_extra={"format": "password", "writeOnly": True},
    )
    max_results: int = Field(default=5, ge=1, le=10, title="X 搜索结果上限")


class ContentSettings(ConfigSection):
    files_enabled: bool = Field(
        default=True, title="读取同频道附件", description="读取本轮消息、引用消息或可读频道历史中的有效附件。",
    )
    file_max_bytes: int = Field(default=8 * 1024 * 1024, ge=1, le=24 * 1024 * 1024, title="附件下载字节上限")
    file_max_chars: int = Field(default=12000, ge=1, le=48000, title="附件正文字符上限")
    file_max_pages: int = Field(default=16, ge=1, le=64, title="附件单次读取页数上限")
    file_scan_pages: int = Field(default=2, ge=0, le=4, title="单次扫描页视觉识别上限")
    file_timeout: float = Field(default=20.0, gt=0, le=60, title="附件读取超时（秒）")
    http_max_bytes: int = Field(default=2 * 1024 * 1024, ge=1024, le=8 * 1024 * 1024, title="网页下载字节上限")
    browser_fallback: bool = Field(default=True, title="允许渲染后读取公开网页")
    x: XSettings = Field(default_factory=XSettings, title="X 读取与搜索")


def register_content_tools(
    dispatcher: PluginDispatcher[JSONType],
    config: LLMChatConfig,
    get_browser_service: Callable[[], PlaywrightService],
) -> tuple[str, ...]:
    from ..tools.web import register_web_access_tools
    from .tools import register_message_file_tool

    names = register_web_access_tools(dispatcher, config, get_browser_service=get_browser_service)
    if config.content.files_enabled:
        register_message_file_tool(dispatcher, config)
        return (*names, "read_message_file")
    return names
