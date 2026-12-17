"""Opt-in settings for group-scoped reaction images."""

from pydantic import Field

from ..config_base import ConfigSection


class GroupStickerSettings(ConfigSection):
    collect: bool = Field(default=False, title="收集群表情")
    drop: bool = Field(default=False, title="偶尔投放表情")
    max_entries: int = Field(default=200, title="群表情数量上限")
    max_bytes: int = Field(default=1_048_576, title="单张表情字节上限")
    min_active_members: int = Field(default=3, title="活跃成员门槛")
    min_activity_messages: int = Field(default=12, title="活跃消息门槛")
    daily_drops: int = Field(default=3, title="每日投放上限")
    interval_seconds: int = Field(default=1800, title="最小间隔秒数")
    fit_threshold: float = Field(default=0.8, title="话题适配阈值")
    probability: float = Field(default=0.2, title="通过判断后的投放概率")


class StickerSettings(ConfigSection):
    groups: dict[str, GroupStickerSettings] = Field(
        default_factory=dict,
        title="启用表情的群",
        description="键为 platform:account_id:channel_id。只收集平台明确标记的自定义表情；默认不投放。",
    )
