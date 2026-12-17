"""Model routing and operational observability for llm_chat."""

from __future__ import annotations

from typing import Literal

from pydantic import Field, field_validator

from ..config_base import ConfigSection

ModelTask = Literal["chat", "vision_chat", "vision", "memory", "handoff", "question", "sticker", "finalize", "ambient"]
CURRENT_MODEL = "$current"


class TelemetrySettings(ConfigSection):
    enabled: bool = Field(default=True, title="运行观测", description="记录不含会话内容的调用跟踪和指标。")


class OperationSettings(ConfigSection):
    routes: dict[ModelTask, list[str]] = Field(
        default_factory=dict,
        title="按任务选择模型",
        description="每项按主备顺序填写模型名称或别名。$current 在首位保留原来选用的模型。",
    )
    telemetry: TelemetrySettings = Field(default_factory=TelemetrySettings, title="OpenTelemetry")

    @field_validator("routes")
    @classmethod
    def validate_routes(cls, routes: dict[ModelTask, list[str]]) -> dict[ModelTask, list[str]]:
        for names in routes.values():
            if len(names) > 8 or any(not name or name != name.strip() for name in names) or len(set(names)) != len(names):
                raise ValueError("每项模型路由最多包含八个非空且不重复的名称或别名")
            if CURRENT_MODEL in names[1:]:
                raise ValueError("$current 只能出现在首位")
        return routes


def install_operations(config, *, model_call=None):
    """Install telemetry and the host's optional provider admission boundary."""
    from .telemetry import install_telemetry

    return install_telemetry(config, model_call=model_call)


__all__ = ["ModelTask", "OperationSettings", "install_operations"]
