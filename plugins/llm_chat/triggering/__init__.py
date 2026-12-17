"""Evaluate only additional group triggers; native addressing keeps priority."""
from __future__ import annotations

import time
from typing import Literal
from dataclasses import dataclass
from collections.abc import Callable

from pydantic import Field
from satori import ChannelType

from ..config_base import ConfigSection
from .config import TriggerSettings


class TriggerProbe(ConfigSection):
    platform: str = Field(min_length=1, max_length=128)
    account_id: str = Field(min_length=1, max_length=128)
    channel_id: str = Field(min_length=1, max_length=128)
    guild_id: str = Field(default="", max_length=128)
    user_id: str = Field(min_length=1, max_length=128)
    text: str = Field(max_length=16384)
    is_bot: bool | None = None
    is_operator: bool = False
    platform_roles: list[str] = Field(default_factory=list, max_length=100)


@dataclass(frozen=True, slots=True)
class TriggerDecision:
    status: Literal["matched", "cooldown", "unmatched"]
    rule: str | None = None
    retry_after_seconds: float = 0.0


class TriggerRuntime:
    def __init__(self, clock: Callable[[], float] = time.monotonic):
        self._clock = clock
        self._until: dict[tuple[str, str, str, str, str], float] = {}
        self._prune_at = 0.0

    def evaluate(self, settings: TriggerSettings, probe: TriggerProbe, *, dry_run: bool) -> TriggerDecision:
        """A probe uses the same priority and live cooldown but never changes them."""
        if probe.user_id == probe.account_id or probe.user_id in settings.ignored_bot_ids or not probe.text.strip():
            return TriggerDecision("unmatched")
        folded = probe.text.casefold()
        roles = {f"native:{role}" for role in probe.platform_roles}
        if probe.is_bot is not True:
            roles.add("member")
        if probe.is_operator:
            roles.add("operator")
        match = None
        for rule in settings.rules:
            if match is not None and rule.priority <= match.priority:
                continue
            if rule.platform and probe.platform != rule.platform:
                continue
            if rule.account_ids and probe.account_id not in rule.account_ids:
                continue
            if ((rule.channel_ids and probe.channel_id not in rule.channel_ids)
                    or (rule.guild_ids and probe.guild_id not in rule.guild_ids)):
                continue
            if probe.is_bot is True and probe.user_id not in rule.trusted_bot_ids:
                continue
            if rule.roles and roles.isdisjoint(rule.roles):
                continue
            if rule.keywords and not any(keyword.casefold() in folded for keyword in rule.keywords):
                continue
            if rule.matches_pattern(probe.text):
                match = rule
        if match is None:
            return TriggerDecision("unmatched")
        key = (probe.platform, probe.account_id, probe.channel_id, probe.user_id, match.name)
        now = self._clock()
        until = self._until.get(key, now)
        if until > now:
            return TriggerDecision("cooldown", match.name, until - now)
        if not dry_run and match.cooldown_seconds > 0:
            if now >= self._prune_at:
                self._until = {key: expiry for key, expiry in self._until.items() if expiry > now}
                self._prune_at = now + 60
            self._until[key] = now + match.cooldown_seconds
        return TriggerDecision("matched", match.name)


trigger_runtime = TriggerRuntime()


def sender_marked_as_bot(session) -> bool:
    event = getattr(session, "event", None)
    user = getattr(event, "user", None) or session.user
    member_user = getattr(getattr(event, "member", None), "user", None)
    for candidate in (user, member_user):
        if candidate is None or candidate.id != user.id:
            continue
        if getattr(candidate, "is_bot", None) is True:
            return True
    return False


async def match_additional_trigger(session, settings: TriggerSettings) -> TriggerDecision:
    if not settings.rules or session.channel.type != ChannelType.TEXT:
        return TriggerDecision("unmatched")
    from ..questions.runtime import own_input
    from ..chat_handler import _is_operator

    event = session.event
    user = getattr(event, "user", None)
    if user is None:
        return TriggerDecision("unmatched")
    text = own_input(session)[0]
    if not text or len(text) > 16384:
        return TriggerDecision("unmatched")
    member = getattr(event, "member", None)
    member_user = getattr(member, "user", None)
    native_roles = getattr(member, "roles", ()) if member_user is None or member_user.id == user.id else ()
    platform_roles = [role.id for role in native_roles]
    is_bot = sender_marked_as_bot(session)
    probe = TriggerProbe.model_construct(
        platform=str(session.account.platform), account_id=str(session.account.self_id),
        channel_id=str(session.channel.id), guild_id=str(getattr(getattr(event, "guild", None), "id", "")),
        user_id=str(user.id), text=text, is_bot=is_bot, platform_roles=platform_roles,
        is_operator=any("operator" in rule.roles for rule in settings.rules) and await _is_operator(session),
    )
    return trigger_runtime.evaluate(settings, probe, dry_run=False)
