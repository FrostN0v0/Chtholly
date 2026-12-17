"""Opt-in, scope-bound group trigger configuration."""
from __future__ import annotations

from functools import lru_cache

from pydantic import Field, model_validator
from pydantic_core import SchemaError, SchemaValidator, core_schema

from ..config_base import ConfigSection


@lru_cache(maxsize=128)
def _compile_pattern(pattern: str) -> SchemaValidator:
    # The default Rust engine bounds matching time for untrusted group input.
    return SchemaValidator(core_schema.str_schema(pattern=pattern))


class TriggerRule(ConfigSection):
    name: str = Field(min_length=1, max_length=64, title="规则名称")
    platform: str = Field(default="", title="平台", description="留空时不限制平台。")
    account_ids: list[str] = Field(default_factory=list, title="接收 Bot 账号 ID")
    channel_ids: list[str] = Field(default_factory=list, title="频道 ID")
    guild_ids: list[str] = Field(default_factory=list, title="群组 ID")
    keywords: list[str] = Field(default_factory=list, max_length=64, title="关键词（任一命中）")
    pattern: str = Field(default="", max_length=512, title="正则表达式", description="有关键词时，两项都必须匹配。")
    roles: list[str] = Field(
        default_factory=list, title="发送者角色", description="member、operator 或 native:<平台角色 ID>；留空不限制。",
    )
    trusted_bot_ids: list[str] = Field(
        default_factory=list, title="允许触发的 Bot ID", description="这些 Bot 也只在本规则实际命中时触发。",
    )
    priority: int = Field(default=0, title="优先级", description="数值越大越先匹配，同级按配置顺序。")
    cooldown_seconds: float = Field(default=30.0, title="成员冷却（秒）", description="同群同规则按成员独立冷却；非正数关闭。")

    @model_validator(mode="after")
    def _validate_rule(self) -> TriggerRule:
        if not (self.channel_ids or self.guild_ids):
            raise ValueError("A group trigger requires explicit channel_ids or guild_ids")
        if not (self.keywords or self.pattern):
            raise ValueError("A group trigger requires keywords or pattern")
        if any(not value.strip() for values in (self.keywords, self.account_ids, self.channel_ids,
                                                self.guild_ids, self.trusted_bot_ids) for value in values):
            raise ValueError("Trigger keywords and IDs cannot be blank")
        if any(role not in {"member", "operator"} and not (role.startswith("native:") and role[7:].strip())
               for role in self.roles):
            raise ValueError("Trigger roles are member, operator, or native:<role ID>")
        try:
            if self.pattern:
                _compile_pattern(self.pattern)
        except SchemaError:
            raise ValueError("Invalid trigger regular expression") from None
        return self

    def matches_pattern(self, text: str) -> bool:
        return not self.pattern or _compile_pattern(self.pattern).isinstance_python(text)


class TriggerSettings(ConfigSection):
    rules: list[TriggerRule] = Field(default_factory=list, max_length=100, title="群聊触发规则")
    ignored_bot_ids: list[str] = Field(default_factory=list, title="忽略账号 ID", description="不会因任何群聊规则或点名触发。")

    @model_validator(mode="after")
    def _unique_names(self) -> TriggerSettings:
        if len({rule.name for rule in self.rules}) != len(self.rules):
            raise ValueError("Trigger rule names must be unique")
        return self
