"""One audited, bounded model request for a host-owned internal reflection."""

from __future__ import annotations

from copy import deepcopy
from collections.abc import Mapping

from entari_plugin_llm.config import get_model_config
from entari_plugin_llm.exception import ModelNotFoundError

from utils.companion_core import CompanionLimits, ReflectionProposal, parse_reflection
from utils.llm_model_core.completion import strict_completion

from ..config import LLMChatConfig
from ..core.agent_trace import AgentTurnRecorder
from ..model_audit_runtime import model_audit_scope
from ..provider_boundary import configure_audited_model




def reflection_model(config: LLMChatConfig, channel_id: str):
    try:
        return get_model_config(config.proactive_contact.review.model or config.chat.model, channel_id)
    except ModelNotFoundError:
        return get_model_config(config.proactive_contact.review.model or config.chat.model)


async def request_reflection(
    model,
    *,
    system: str,
    prompt: str,
    limits: CompanionLimits,
    member_turn_ids: Mapping[str, tuple[int, ...]],
    recorder: AgentTurnRecorder,
    allow_channel: bool = False,
) -> ReflectionProposal:
    if len(system) + len(prompt) > limits.input_chars:
        raise ValueError("Companion reflection input exceeds the configured character budget")
    excluded = {
        "tools",
        "tool_choice",
        "response_format",
        "timeout",
        "max_retries",
        "stream",
        "max_tokens",
        "max_completion_tokens",
        "temperature",
        "parallel_tool_calls",
        "n",
    }
    snapshot = deepcopy(model)
    snapshot.extra = {key: value for key, value in model.extra.items() if key not in excluded}
    nested = snapshot.extra.get("request_params")
    if isinstance(nested, dict):
        snapshot.extra["request_params"] = {key: value for key, value in nested.items() if key not in excluded}
    # Do not inherit a chat model's expensive deep reasoning for host review.
    request_params = snapshot.extra.get("request_params")
    effort = request_params.get("reasoning_effort") if isinstance(request_params, dict) else None
    if effort is None:
        effort = snapshot.extra.get("reasoning_effort")
    parameters = {"reasoning_effort": "low"} if effort not in (None, "none", "minimal", "low") else {}
    with model_audit_scope(recorder):
        content = await strict_completion(
            snapshot,
            messages=[{"role": "system", "content": system}, {"role": "user", "content": prompt}],
            timeout=limits.request_timeout,
            max_tokens=limits.output_tokens,
            parameters=parameters,
            configure_model=configure_audited_model,
        )
    if not content:
        raise ValueError("Companion reflection returned no structured decision")
    return parse_reflection(
        content,
        member_refs=set(member_turn_ids),
        turn_ids={turn_id for values in member_turn_ids.values() for turn_id in values},
        member_turn_ids=member_turn_ids,
        allow_channel=allow_channel,
    )
