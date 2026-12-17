"""Config and registration for native QQ group tools."""

from __future__ import annotations

from typing import TYPE_CHECKING

from pydantic import Field

from ..config_base import ConfigSection

if TYPE_CHECKING:
    from arclet.entari.plugin.model import PluginDispatcher

    from ..core.types import JSONType


class QQSettings(ConfigSection):
    enabled: bool = Field(
        default=False, title="群 QQ 工具", description="允许读取当前 QQ 群的公告、精华、成员和文件列表。"
    )
    allow_file_transfer: bool = Field(
        default=False, title="授权群文件传输", description="应本群群主或管理员请求，分享当前群文件链接或上传文本文件。"
    )
    allow_recall: bool = Field(
        default=False, title="授权撤回机器人回复", description="应本群群主或管理员请求，撤回当前消息引用的、有真实回执的机器人回复。"
    )
    allow_interactions: bool = Field(
        default=False, title="授权消息互动", description="仅按当前发言者的明确请求戳其本人，或给其当前消息点赞。"
    )


def register_qq_tools(dispatcher: PluginDispatcher[JSONType], config: QQSettings) -> None:
    if config.enabled:
        from .tools import register_qq_tools as register

        register(dispatcher, config)


__all__ = ["QQSettings", "register_qq_tools"]
