"""Opt-in group budget, concurrency and human review settings."""

from typing import Literal

from pydantic import Field

from ..config_base import ConfigSection


class GroupGuardrailSettings(ConfigSection):
    daily_token_limit: int = Field(
        default=0, ge=0, le=10**12, title="每日 Token 限额",
        description="按 UTC 日期累计供应商报告的用量。达到限额后拒绝新的模型请求；0 表示只统计，不限制。",
    )
    group_concurrency: int = Field(default=2, ge=1, le=64, title="群聊并发轮次")
    member_concurrency: int = Field(default=1, ge=1, le=64, title="每位成员的并发轮次")
    queue_capacity: int = Field(default=8, ge=0, le=256, title="群聊等待队列容量", description="按先到先服务；0 表示不排队。")
    review: Literal["off", "images", "all"] = Field(
        default="off", title="发送前人工审核",
        description="关闭、审核包含图片的消息、或审核全部出站消息。没有审核员批准时不发送。",
        json_schema_extra={"x-enum-titles": ["关闭", "图片消息", "所有消息"]},
    )
    review_timeout_seconds: int = Field(default=120, ge=1, le=1800, title="审核有效期（秒）")


class GuardrailSettings(ConfigSection):
    enabled: bool = Field(default=False, title="启用群聊限制与审核")
    groups: dict[str, GroupGuardrailSettings] = Field(
        default_factory=dict, title="各群设置",
        description="按群聊频道 ID 配置；未配置的群不受影响。同一频道 ID 对应的账号单独计数。",
    )
