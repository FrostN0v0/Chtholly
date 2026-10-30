"""Optional official Decisions assessment, distinct from native scope eligibility."""

from __future__ import annotations

from time import monotonic
from typing import TYPE_CHECKING, Any
import asyncio
from collections.abc import Callable

from satori import ChannelType
from arclet.entari.config import EntariConfig

from utils.companion_core.speech import (
    DEFAULT_DECISION_TIMEOUT,
    DEFAULT_SPEAKING_THRESHOLD,
    SpeechScore,
    SpeechPersona,
    SpeechGateResult,
    SpeechDecisionError,
    validate_speech_settings,
)

from ..perception import PerceptionProvider, get_channel_perception
from .speech_context import build_speech_evidence
from .decisions_client import DecisionsClient
from ..core.personality import resolve_persona

if TYPE_CHECKING:
    from .types import ModeSnapshot
    from ..models import ChatScope
    from .dialogue_manager import DialogueInput


def _same_group_scope(scope: ChatScope, session: Any) -> bool:
    guild = getattr(session.event, "guild", None)
    return (
        getattr(session.channel, "type", None) is not None
        and session.channel.type != ChannelType.DIRECT
        and session.account.platform == scope.platform
        and session.account.self_id == scope.account_id
        and session.channel.id == scope.channel_id
        and (not scope.guild_id or getattr(guild, "id", "") == scope.guild_id)
    )


def _speech_persona(config: Any, key: str, session: Any) -> SpeechPersona:
    if not isinstance(key, str):
        raise ValueError("Invalid selected companion speech persona")
    selected = resolve_persona(config, key)
    basic = getattr(getattr(EntariConfig, "instance", None), "basic", None)
    user = getattr(getattr(session.account, "self_info", None), "user", None)
    identifiers = {session.account.self_id, getattr(user, "id", None)}
    aliases: list[str] = []
    seen: set[str] = set()
    for candidate in (
        selected.name,
        getattr(basic, "nickname", None),
        getattr(user, "nick", None),
        getattr(user, "name", None),
    ):
        if not isinstance(candidate, str):
            continue
        alias = candidate.strip()
        if not alias or alias in identifiers or len(alias) > 256 or alias.casefold() in seen:
            continue
        seen.add(alias.casefold())
        aliases.append(alias)
    return SpeechPersona(
        name=selected.name,
        prompt=selected.prompt,
        aliases=tuple(aliases),
        appearance=selected.appearance,
    )


class CompanionSpeechGate:
    """One reusable Decisions client, with independent evidence on every invocation."""

    def __init__(
        self,
        config: Any,
        *,
        client: DecisionsClient | None = None,
        perception_provider: PerceptionProvider | None = None,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self._threshold, self._timeout = validate_speech_settings(
            getattr(config, "companion_speaking_threshold", DEFAULT_SPEAKING_THRESHOLD),
            getattr(config, "companion_decision_timeout", DEFAULT_DECISION_TIMEOUT),
        )
        self._config = config
        self._client = client if client is not None else DecisionsClient()
        self._owns_client = client is None
        self._perception_provider = perception_provider if perception_provider is not None else get_channel_perception
        self._clock = clock if clock is not None else monotonic
        self._closed = False

    async def __call__(
        self, scope: ChatScope, mode: ModeSnapshot, inputs: tuple[DialogueInput, ...]
    ) -> SpeechGateResult:
        ineligible = SpeechGateResult("ineligible", None, self._threshold)
        if self._closed or not inputs or mode.mode != "companion" or mode.scope_id != scope.id:
            return ineligible
        try:
            if any(item.directed or not _same_group_scope(scope, item.session) for item in inputs):
                return ineligible
        except Exception:
            return ineligible
        unavailable = SpeechGateResult("unavailable", None, self._threshold)
        try:
            api_key = getattr(self._config, "companion_decision_api_key", None)
            if not isinstance(api_key, str) or not api_key.strip():
                return unavailable
            persona = _speech_persona(self._config, mode.persona_key, inputs[0].session)
            deadline = self._clock() + self._timeout
            async with asyncio.timeout(self._timeout):
                try:
                    perception = self._perception_provider()
                except Exception:
                    perception = None
                prepared = await build_speech_evidence(
                    scope,
                    inputs,
                    perception=perception,
                    api_key=api_key,
                    history_status="available" if perception is not None else "unavailable",
                    history_reason="" if perception is not None else "perception_service_unavailable",
                )
                remaining = deadline - self._clock()
                if remaining <= 0:
                    return unavailable
                score = await self._client.evaluate(
                    api_key=api_key,
                    evidence=prepared.evidence,
                    persona=persona,
                    timeout=min(self._timeout, remaining),
                )
                if not isinstance(score, SpeechScore):
                    return unavailable
                return SpeechGateResult("scored", score, self._threshold, prepared.context)
        except asyncio.CancelledError:
            raise
        except SpeechDecisionError as exc:
            if exc.code == "refused":
                return SpeechGateResult("refused", None, self._threshold)
            return unavailable
        except Exception:
            return unavailable

    async def aclose(self) -> None:
        if self._closed:
            return
        self._closed = True
        if self._owns_client:
            await self._client.aclose()
