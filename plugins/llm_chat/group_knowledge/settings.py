"""Settings for opt-in group knowledge collection."""

from pydantic import Field

from ..config_base import ConfigSection


class GroupKnowledgeSettings(ConfigSection):
    enabled: bool = Field(default=False, title="启用群知识试点", description="仅在管理员于当前公开群启用后收录新发言。")
    use_embeddings: bool = Field(default=False, title="使用现有记忆嵌入服务", description="将已授权群发言发送给已配置的记忆嵌入服务；关闭时仅使用全文检索。")
    retention_days: int = Field(default=90, ge=7, le=365, title="群知识保留天数")
    idle_hours: int = Field(default=12, ge=1, le=168, title="主题空闲关闭时长（小时）")
    archive_days: int = Field(default=14, ge=1, le=90, title="低价值主题归档时间（天）")
    batch_size: int = Field(default=8, ge=1, le=32, title="后台批次上限")
    search_limit: int = Field(default=12, ge=1, le=30, title="单次群知识检索上限")
