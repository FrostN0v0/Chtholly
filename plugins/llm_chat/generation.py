"""Chat generation orchestration with bounded final-response recovery."""

from __future__ import annotations

import json
import time
from typing import Any, cast
import asyncio
from contextlib import AsyncExitStack, nullcontext
from collections.abc import Callable, Awaitable

import litellm
from agno.media import Image as AgnoImage
from arclet.entari import Session
from arclet.letoderea import Contexts
from entari_plugin_llm import GenericResponse, llm  # entari: plugin
from agno.models.message import Message as AgnoMessage
from arclet.entari.logger import log
from entari_plugin_llm.config import ScopedModel, get_model_config

from utils.turn_resolution_core import (
    TurnResolution,
    turn_resolution_scope,
    current_turn_resolution,
)
from utils.llm_model_core.snapshot import current_main_model

from .steering import SteerPending, current_steering
from .core.media import has_meaningful_text, strip_internal_media_records
from .core.types import ChatMessage
from .web.policy import WebAccessLimits, llm_chat_web_access_scope
from .agno_compat import (
    agno_delivery_tool_scope,
    agno_tool_call_limit_scope,
    recommended_tool_call_limit,
)
from .core.errors import is_moderation_empty_choices_error
from .image_inputs import ImageInputs, image_inputs_scope, current_image_inputs
from .agent_context import AgentAccessContext, agent_access_scope, current_agent_access
from .core.delivery import (
    DeliveryState,
    llm_chat_delivery_scope,
    strip_trailing_end_of_response,
)
from .prepared_media import list_prepared_media, prepared_media_scope
from .core.tool_trace import ToolTraceRecorder, llm_chat_tool_trace_scope
from .runtime_context import llm_chat_context_scope
from .core.agent_trace import AgentTurnRecorder
from .core.model_audit import sanitize_audit_value
from .core.reply_pacing import ReplyPacing
from .core.native_images import extract_native_images
from .core.media_delivery import (
    MediaIntent,
    MediaDeliveryRequirements,
    build_media_intent,
    media_intent_scope,
    is_media_unavailable_reply,
    latest_user_requests_media,
    strip_media_unavailable_marker,
    requests_contextual_media_delivery,
)
from .model_audit_runtime import model_audit_scope, capture_completion
from .channel_message_refs import ChannelMessageReferences, channel_message_scope
from .core.artifact_access import is_artifact_request
from .core.prose_linebreaks import prose_layout_error
from .native_image_delivery import capture_native_images_scope
from .core.tool_trace_safety import sanitize_json

GenerationResponse = GenericResponse[None] | litellm.ModelResponse


_TOOL_LOOP_EXHAUSTED = "LLM completion did not return a response"
_FINALIZATION_FAILED = "LLM finalization did not return a response"
_MEDIA_RECOVERY_FAILED = "LLM media recovery did not confirm delivery or report unavailability"
_MEDIA_RECOVERY_TOOL_CALL_LIMIT = 8
_FINALIZATION_SUFFIX = (
    "工具调用轮次已结束。不得再调用任何工具；请仅依据本轮已返回的工具结果和已有对话直接给出最终答复。"
    "若证据不足，明确说明未核实或无法确认的部分，不得编造搜索、读取或执行结果。"
    "本轮没有确认发送成功，不得承诺让用户下一轮重复请求即可完成本轮未完成的发送，也不得声称届时无需重新检索。"
    "仅给出有依据的答复，否则只返回 [END_OF_RESPONSE]。"
)
_VISIBLE_RETRY_SUFFIX = (
    "上一条候选回复不可发送：它为空、只包含空白或标点、只包含结束控制标记，或复述了历史中的媒体发送记录。"
    "本轮没有发生任何发送尝试。不得再调用工具，不得输出媒体发送记录或 [END_OF_RESPONSE]，"
    "也不得声称已经发送媒体；请直接给出一条自然、可见且符合当前对话的最终回复。"
)
_LAYOUT_RETRY_SUFFIX = (
    "The candidate final response was not sent because its decoded prose layout is invalid. "
    "Correct only this unsent reply. Use send_msg separately for each natural beat, retaining deliberate "
    "structured formatting and any single-beat text/image chain. Do not flatten paragraphs to evade validation. "
    "All tools remain available, but continue from completed results: never replay earlier tools, writes, "
    "confirmed sends or unknown delivery attempts. Reuse prepared media; never regenerate it for this correction. "
    "After confirmed send_msg output, finish with [END_OF_RESPONSE] or finish_turn(delivered), not duplicate final "
    "text. If only one short beat is needed, one valid final reply is allowed."
)
_MEDIA_RECOVERY_SUFFIX = (
    "The user requested media but none was confirmed. Prepare the needed resource if absent, then call send_msg "
    "with its media_ref. You choose whether text belongs in that same chain or in separate calls. Prepared is not "
    "sent. Reuse existing prepared resources instead of regenerating. If delivery remains unavailable, return honest "
    "final text starting with [MEDIA_UNAVAILABLE], never claim an attachment was sent."
)
_REFERENCE_GENERATION_RECOVERY_SUFFIX = (
    "This turn requires actual matched web reference pixels. Obtain authorized references through "
    "capture_web_reference and pass their image_refs to generate_image for a new creation, or to edit_image "
    "with the required source_image_ref when editing a source. Confirm the prepared result through send_msg. "
    "Reuse an already prepared matching result. Native or unreferenced images cannot satisfy this request. "
    "If unavailable, return honest final text starting with [MEDIA_UNAVAILABLE]."
)
_IMAGE_EDIT_RECOVERY_SUFFIX = (
    "This turn requires editing the provided source image. Prepare it with edit_image, then send its media_ref "
    "through send_msg, alone or with your explanation. Use already prepared results rather than regenerating. "
    "Native or unrelated generated images cannot replace the edit. If unavailable, return honest final text "
    "starting with [MEDIA_UNAVAILABLE]."
)
_MODERATION_RECOVERY_SUFFIX = (
    "上一次请求没有返回可用候选。此次恢复只包含最新用户轮次，历史对话、画像、记忆、会话交接和图片像素均未提供。"
    "只依据当前仍可见的文字、系统生成的图片描述和实际工具结果行动，不得推测或复述被移除内容。"
    "若用户明确要求收藏当前图片，且现有描述足以确认它是可复用的表情包、反应图或贴纸，可以调用 tag_image；"
    "描述不足或图片不适合收藏时不得调用，并自然说明本轮无法确认。任何收藏结果仍以工具返回为准。"
)
_RUNTIME_CONTEXT_OPEN = "<runtime_context>\n"
_RUNTIME_CONTEXT_CLOSE = "\n</runtime_context>"
_LOGGER = log.wrapper("[llm_chat]")


def response_content(response: object) -> str:
    content = getattr(response, "content", None)
    if isinstance(content, str):
        return content
    choices = getattr(response, "choices", None)
    if not isinstance(choices, list) or not choices:
        return ""
    message = getattr(choices[0], "message", None)
    content = getattr(message, "content", None)
    return content if isinstance(content, str) else ""


def response_images(response: object) -> tuple[AgnoImage, ...]:
    """Return safely normalized native images from one model response."""

    return extract_native_images(response)


def _suppress_native_images(response: object) -> None:
    """Prevent unverified provider-native images from reaching delivery."""

    try:
        setattr(response, "_llm_chat_native_images", ())
    except Exception:
        return


def _final_reply_text(response: object) -> str:
    visible = strip_media_unavailable_marker(strip_internal_media_records(response_content(response))).strip()
    return strip_trailing_end_of_response(visible)


def has_visible_reply(response: object) -> bool:
    return has_meaningful_text(_final_reply_text(response))


def _requires_visible_reply(delivery_state: DeliveryState) -> bool:
    return delivery_state.delivery_attempts == 0


def _agno_messages(response: object) -> list[AgnoMessage]:
    messages = getattr(response, "messages", None)
    if not isinstance(messages, list):
        return []
    return [message for message in messages if isinstance(message, AgnoMessage)]


def _tool_call_limit_hit(response: object) -> bool:
    return any(
        message.role == "tool"
        and message.tool_call_error is True
        and isinstance(message.content, str)
        and message.content.startswith("Tool call limit reached.")
        for message in _agno_messages(response)
    )


def _response_transcript(response: object, fallback: list[ChatMessage]) -> list[ChatMessage]:
    transcript: list[dict[str, Any]] = []
    for message in _agno_messages(response):
        if message.role == "system":
            continue
        if message.role == "user" and isinstance(message.content, (str, list)):
            item: dict[str, Any] = {"role": "user", "content": message.content}
            if message.name:
                item["name"] = message.name
            transcript.append(item)
            continue
        if message.role == "assistant":
            item = {"role": "assistant", "content": message.content if isinstance(message.content, str) else None}
            if message.tool_calls:
                item["tool_calls"] = message.tool_calls
            if message.reasoning_content:
                item["reasoning_content"] = message.reasoning_content
            transcript.append(item)
            continue
        if message.role == "tool" and isinstance(message.content, str) and message.tool_call_id:
            item = {"role": "tool", "content": message.content, "tool_call_id": message.tool_call_id}
            name = message.name or message.tool_name
            if name:
                item["name"] = name
            transcript.append(item)
    return cast(list[ChatMessage], transcript) if transcript else fallback


def _without_invalid_tail(messages: list[ChatMessage]) -> list[ChatMessage]:
    if not messages:
        return messages
    last = messages[-1]
    if last.get("role") == "assistant" and not last.get("tool_calls"):
        return messages[:-1]
    return messages


def _isolated_latest_user_turn(messages: list[ChatMessage]) -> list[ChatMessage]:
    """Keep only the latest user turn and remove image bytes for one safe retry."""

    for message in reversed(messages):
        if message.get("role") != "user":
            continue
        content = message.get("content")
        if isinstance(content, str):
            isolated_content: str | list[dict[str, Any]] = content
        elif isinstance(content, list):
            text_parts = [
                {"type": "text", "text": text}
                for part in content
                if isinstance(part, dict)
                and part.get("type") == "text"
                and isinstance((text := part.get("text")), str)
                and text
            ]
            isolated_content = text_parts or "[Image pixels unavailable in isolated retry]"
        else:
            continue
        isolated: dict[str, Any] = {"role": "user", "content": isolated_content}
        name = message.get("name")
        if isinstance(name, str) and name:
            isolated["name"] = name
        return [cast(ChatMessage, isolated)]
    raise RuntimeError("LLM isolated recovery has no current user turn")


def _moderation_recovery_system(system: str) -> str:
    """Remove user-derived runtime context while retaining trusted tool rules."""

    prefix, opening, remainder = system.partition(_RUNTIME_CONTEXT_OPEN)
    if not opening:
        return f"{system}\n\n{_MODERATION_RECOVERY_SUFFIX}"
    _, closing, suffix = remainder.partition(_RUNTIME_CONTEXT_CLOSE)
    if not closing:
        return f"{system}\n\n{_MODERATION_RECOVERY_SUFFIX}"
    safe_context = {
        "current_state": {},
        "current_speaker": "current user",
        "current_participant_ref": "",
        "relationship": {},
        "user_profile": {},
        "relevant_memories": [],
        "agent_session": {},
    }
    serialized = json.dumps(safe_context, ensure_ascii=False, separators=(",", ":"))
    return (
        f"{prefix}{_RUNTIME_CONTEXT_OPEN}{serialized}{_RUNTIME_CONTEXT_CLOSE}{suffix}\n\n{_MODERATION_RECOVERY_SUFFIX}"
    )


async def _recover_moderation_empty_choices(
    isolated_messages: list[ChatMessage],
    *,
    system: str,
    model: str | None,
    request_timeout: float,
    agent_events: AgentTurnRecorder | None,
    tool_trace: ToolTraceRecorder,
) -> GenericResponse[None]:
    """Retry one moderation-empty response without historical or binary context."""

    _LOGGER.warning("provider moderation returned no choices; retrying isolated current turn once")
    return cast(
        GenericResponse[None],
        await _record_model_attempt(
            lambda: _generate_with_tools(
                isolated_messages,
                system=_moderation_recovery_system(system),
                model=model,
                request_timeout=request_timeout,
                max_retries=0,
                parallel_tool_calls=False,
            ),
            recorder=agent_events,
            tool_trace=tool_trace,
            model_name=model or "default",
        ),
    )


async def _generate_with_tools(
    messages: list[ChatMessage],
    *,
    system: str,
    model: str | None,
    request_timeout: float,
    max_retries: int | None = None,
    parallel_tool_calls: bool | None = None,
) -> GenericResponse[None]:
    request_options: dict[str, Any] = {"timeout": request_timeout}
    if max_retries is not None:
        request_options["max_retries"] = max_retries
    if parallel_tool_calls is not None:
        request_options["parallel_tool_calls"] = parallel_tool_calls
    with capture_native_images_scope() as native_images:
        response = cast(
            GenericResponse[None],
            await llm.generate(
                cast(list[Any], messages),
                system=system,
                model=model,
                **request_options,
            ),
        )
        await native_images.complete(response)
        return response


def _response_metrics(response: object) -> object:
    metrics = getattr(response, "metrics", None) or getattr(response, "usage", None)
    if metrics is not None and hasattr(metrics, "model_dump"):
        metrics = metrics.model_dump()
    elif metrics is not None and hasattr(metrics, "dict"):
        metrics = metrics.dict()
    return sanitize_json(metrics, max_text=2000)


async def _record_model_attempt(
    run: Callable[[], Awaitable[object]],
    *,
    recorder: AgentTurnRecorder | None,
    tool_trace: ToolTraceRecorder,
    model_name: str,
) -> object:
    attempt = recorder.next_attempt() if recorder is not None else tool_trace.attempt
    tool_trace.set_attempt(attempt)
    started = time.monotonic()
    try:
        with model_audit_scope(recorder):
            response = await run()
    except asyncio.CancelledError:
        if recorder is not None:
            recorder.record_model_attempt(
                attempt=attempt,
                model_name=model_name,
                status="cancelled",
                duration_ms=round((time.monotonic() - started) * 1000),
            )
        raise
    except Exception as exc:
        if recorder is not None:
            recorder.record_model_attempt(
                attempt=attempt,
                model_name=model_name,
                status="failed",
                duration_ms=round((time.monotonic() - started) * 1000),
                error=str(sanitize_audit_value(f"{type(exc).__name__}: {exc}")["data"]),
            )
        raise
    if recorder is not None:
        recorder.record_model_attempt(
            attempt=attempt,
            model_name=model_name,
            status="succeeded",
            duration_ms=round((time.monotonic() - started) * 1000),
            content=str(sanitize_audit_value(response_content(response))["data"]),
            metrics=_response_metrics(response),
        )
    return response


def _requested_media_confirmed(state: DeliveryState, requirements: MediaDeliveryRequirements) -> bool:
    steering = current_steering()
    baseline = steering.media_confirmation_baseline if steering is not None else 0
    return state.confirmed_media_deliveries > baseline and (
        not requirements.intent.requires_provenance or requirements.confirmed
    )


async def _recover_requested_media(
    messages: list[ChatMessage],
    *,
    system: str,
    model: str | None,
    delivery_state: DeliveryState,
    media_requirements: MediaDeliveryRequirements,
    request_timeout: float,
    max_retries: int | None,
    agent_events: AgentTurnRecorder | None,
    tool_trace: ToolTraceRecorder,
) -> GenericResponse[None]:
    if delivery_state.delivery_attempts > delivery_state.confirmed_deliveries:
        raise RuntimeError("Media delivery outcome is unknown; do not replay the send attempt")
    reference_required = media_requirements.intent.requires_web_reference
    edit_required = media_requirements.intent.requires_source_edit
    if reference_required:
        warning = "required web-reference image was not confirmed; retrying once with tools"
        recovery_suffix = _REFERENCE_GENERATION_RECOVERY_SUFFIX
        if edit_required:
            recovery_suffix += " " + _IMAGE_EDIT_RECOVERY_SUFFIX
    elif edit_required:
        warning = "required source image edit was not confirmed; retrying once with tools"
        recovery_suffix = _IMAGE_EDIT_RECOVERY_SUFFIX
    else:
        warning = "requested media was not confirmed; retrying once with tools"
        recovery_suffix = _MEDIA_RECOVERY_SUFFIX
    _LOGGER.warning(warning)
    prepared = list_prepared_media()
    if prepared:
        recovery_suffix += "\nPrepared resources (not sent): " + json.dumps(prepared, ensure_ascii=False)
    try:
        with agno_tool_call_limit_scope(_MEDIA_RECOVERY_TOOL_CALL_LIMIT):
            response = cast(
                GenericResponse[None],
                await _record_model_attempt(
                    lambda: _generate_with_tools(
                        messages,
                        system=f"{system}\n\n{recovery_suffix}",
                        model=model,
                        request_timeout=request_timeout,
                        max_retries=max_retries,
                        parallel_tool_calls=False,
                    ),
                    recorder=agent_events,
                    tool_trace=tool_trace,
                    model_name=model or "default",
                ),
            )
    except RuntimeError as exc:
        if str(exc) == _TOOL_LOOP_EXHAUSTED:
            raise RuntimeError(_MEDIA_RECOVERY_FAILED) from exc
        raise
    resolution = current_turn_resolution()
    if resolution is not None and resolution.explicit:
        _suppress_native_images(response)
        return response
    steering = current_steering()
    if steering is not None and not steering.media_requested:
        return response
    if _requested_media_confirmed(delivery_state, media_requirements):
        _suppress_native_images(response)
        return response
    if is_media_unavailable_reply(response_content(response)):
        return response
    raise RuntimeError(_MEDIA_RECOVERY_FAILED)


async def _recover_reply_layout(
    messages: list[ChatMessage],
    *,
    system: str,
    model: str | None,
    delivery_state: DeliveryState,
    guidance: str,
    request_timeout: float,
    agent_events: AgentTurnRecorder | None,
    tool_trace: ToolTraceRecorder,
) -> GenericResponse[None]:
    """Continue an unsent invalid reply once, preserving real tool results and resources."""

    if delivery_state.delivery_attempts > delivery_state.confirmed_deliveries:
        raise RuntimeError("Delivery outcome is unknown; do not correct or replay the send attempt")
    suffix = f"{guidance}\n{_LAYOUT_RETRY_SUFFIX}"
    prepared = list_prepared_media()
    if prepared:
        suffix += "\nPrepared resources (not sent): " + json.dumps(prepared, ensure_ascii=False)
    _LOGGER.warning("unsent final response has invalid prose layout; correcting once with tools")
    with agno_tool_call_limit_scope(_MEDIA_RECOVERY_TOOL_CALL_LIMIT):
        response = cast(
            GenericResponse[None],
            await _record_model_attempt(
                lambda: _generate_with_tools(
                    messages,
                    system=f"{system}\n\n{suffix}",
                    model=model,
                    request_timeout=request_timeout,
                    max_retries=0,
                    parallel_tool_calls=False,
                ),
                recorder=agent_events,
                tool_trace=tool_trace,
                model_name=model or "default",
            ),
        )
    resolution = current_turn_resolution()
    if resolution is not None and resolution.explicit:
        _suppress_native_images(response)
        return response
    if delivery_state.confirmed_deliveries or delivery_state.delivery_attempts:
        return response
    if error := prose_layout_error(_final_reply_text(response)):
        raise RuntimeError(error)
    if not has_visible_reply(response):
        raise RuntimeError(_FINALIZATION_FAILED)
    return response


async def generate_chat_response(
    messages: list[ChatMessage],
    *,
    system: str,
    model: str | None,
    channel_id: str,
    ctx: Contexts | None,
    web_limits: WebAccessLimits,
    delivery_state: DeliveryState,
    image_inputs: ImageInputs | None = None,
    media_intent: MediaIntent | None = None,
    request_timeout: float = 90.0,
    media_request_timeout: float = 300.0,
    tool_trace: ToolTraceRecorder | None = None,
    agent_events: AgentTurnRecorder | None = None,
    agent_access: AgentAccessContext | None = None,
    resolution: TurnResolution | None = None,
    complete: Callable[[GenerationResponse], Awaitable[None]] | None = None,
    native_session: Session | None = None,
) -> GenerationResponse:
    """Generate with a longer single-attempt timeout for explicit media requests."""

    tool_call_limit = recommended_tool_call_limit(
        web_limits.total_limit,
        delivery_state.limits.max_text_messages,
        delivery_state.limits.max_media_messages,
    )
    raw_user_text = agent_access.raw_user_text if agent_access is not None else ""
    active_inputs = image_inputs if image_inputs is not None else current_image_inputs()
    owns_inputs = active_inputs is None
    if active_inputs is None:
        active_inputs = ImageInputs()
    if native_session is not None:
        active_inputs.bind_session(native_session)
    intent = (
        media_intent
        if media_intent is not None
        else build_media_intent(raw_user_text, has_image_inputs=bool(active_inputs.input_views()))
    )
    artifact_requested = is_artifact_request(raw_user_text)
    if media_intent is None and artifact_requested:
        intent = MediaIntent(media_requested=intent.media_requested)
    media_requested = intent.media_requested or requests_contextual_media_delivery(raw_user_text, messages)
    delivery_requested = media_requested or artifact_requested or is_artifact_request(raw_user_text, "send")
    # Enriched/history text may extend a timeout, but never authorizes a sensitive operation.
    media_timeout_hint = latest_user_requests_media(messages)
    generation_timeout = media_request_timeout if delivery_requested or media_timeout_hint else request_timeout
    generation_max_retries = 0 if delivery_requested else None
    active_tool_trace = tool_trace or ToolTraceRecorder()
    active_message_references = ChannelMessageReferences()
    async with AsyncExitStack() as scopes:
        if owns_inputs:
            scopes.push_async_callback(active_inputs.aclose)
        scopes.enter_context(image_inputs_scope(active_inputs))
        active_media_requirements = scopes.enter_context(media_intent_scope(intent))
        scopes.enter_context(channel_message_scope(active_message_references))
        scopes.enter_context(turn_resolution_scope(resolution or TurnResolution()))
        # Only a waiting member needs a fast first reply; host-triggered work may research before sending.
        message_turn = agent_access is not None and agent_access.trigger_kind == "message"
        scopes.enter_context(
            agno_tool_call_limit_scope(tool_call_limit, pacing=ReplyPacing() if message_turn else None)
        )
        scopes.enter_context(agno_delivery_tool_scope())
        scopes.enter_context(
            llm_chat_web_access_scope(
                web_limits,
                allow_reference_capture=intent.requires_web_reference,
            )
        )
        scopes.enter_context(llm_chat_delivery_scope(delivery_state))
        scopes.enter_context(llm_chat_tool_trace_scope(active_tool_trace))
        scopes.enter_context(llm_chat_context_scope(ctx))
        scopes.enter_context(agent_access_scope(agent_access) if agent_access is not None else nullcontext())
        await scopes.enter_async_context(prepared_media_scope())
        from .image_resources import restore_required_resources
        from .questions.runtime import current_question_resume

        resume = current_question_resume()
        if resume is not None:
            await restore_required_resources(native_session, resume.checkpoint.get("resources", []))
        finalization_transcript: list[ChatMessage] | None = None

        async def finalize(
            transcript: list[ChatMessage], *, suffix: str, require_visible: bool
        ) -> litellm.ModelResponse:
            nonlocal finalization_transcript
            finalization_transcript = transcript
            return await _finalize_without_tools(
                transcript,
                system=system,
                model=model,
                channel_id=channel_id,
                suffix=suffix,
                delivery_state=delivery_state,
                require_visible=require_visible,
                request_timeout=request_timeout,
                agent_events=agent_events,
                tool_trace=active_tool_trace,
            )

        async def run() -> GenerationResponse:
            nonlocal \
                raw_user_text, \
                intent, \
                media_requested, \
                delivery_requested, \
                generation_timeout, \
                generation_max_retries
            tool_loop_exhausted = False
            access = current_agent_access()
            raw_user_text = access.raw_user_text if access is not None else raw_user_text
            intent = active_media_requirements.intent
            media_requested = intent.media_requested or requests_contextual_media_delivery(raw_user_text, messages)
            delivery_requested = (
                media_requested or is_artifact_request(raw_user_text) or is_artifact_request(raw_user_text, "send")
            )
            generation_timeout = media_request_timeout if delivery_requested or media_timeout_hint else request_timeout
            generation_max_retries = 0 if delivery_requested else None
            response: GenericResponse[None] | None = None
            response_context = messages
            try:
                response = cast(
                    GenericResponse[None],
                    await _record_model_attempt(
                        lambda: _generate_with_tools(
                            messages,
                            system=system,
                            model=model,
                            request_timeout=generation_timeout,
                            max_retries=generation_max_retries,
                            parallel_tool_calls=False if delivery_requested else None,
                        ),
                        recorder=agent_events,
                        tool_trace=active_tool_trace,
                        model_name=model or "default",
                    ),
                )
            except RuntimeError as exc:
                paused = current_turn_resolution()
                if paused is not None and paused.outcome in {"waiting_input", "waiting_input_unknown"}:
                    return litellm.ModelResponse()
                if (
                    is_moderation_empty_choices_error(exc)
                    and not active_tool_trace.events
                    and delivery_state.delivery_attempts == 0
                ):
                    response_context = _isolated_latest_user_turn(messages)
                    response = await _recover_moderation_empty_choices(
                        response_context,
                        system=system,
                        model=model,
                        request_timeout=generation_timeout,
                        agent_events=agent_events,
                        tool_trace=active_tool_trace,
                    )
                elif str(exc) == _TOOL_LOOP_EXHAUSTED:
                    tool_loop_exhausted = True
                    if media_requested and not _requested_media_confirmed(delivery_state, active_media_requirements):
                        return await _recover_requested_media(
                            messages,
                            system=system,
                            model=model,
                            delivery_state=delivery_state,
                            media_requirements=active_media_requirements,
                            request_timeout=generation_timeout,
                            max_retries=generation_max_retries,
                            agent_events=agent_events,
                            tool_trace=active_tool_trace,
                        )
                else:
                    raise
            access = current_agent_access()
            raw_user_text = access.raw_user_text if access is not None else raw_user_text
            intent = active_media_requirements.intent
            media_requested = intent.media_requested or requests_contextual_media_delivery(raw_user_text, messages)
            delivery_requested = (
                media_requested or is_artifact_request(raw_user_text) or is_artifact_request(raw_user_text, "send")
            )
            generation_timeout = media_request_timeout if delivery_requested or media_timeout_hint else request_timeout
            generation_max_retries = 0 if delivery_requested else None
            active_resolution = resolution or current_turn_resolution()
            if response is not None and active_resolution is not None and active_resolution.explicit:
                _suppress_native_images(response)
                return response

            if response is not None:
                transcript = _response_transcript(response, response_context)
                native_images = response_images(response)
                if intent.requires_provenance and active_media_requirements.confirmed:
                    _suppress_native_images(response)
                    native_images = ()
                elif native_images and intent.requires_provenance:
                    _suppress_native_images(response)
                    return await _recover_requested_media(
                        _without_invalid_tail(transcript),
                        system=system,
                        model=model,
                        delivery_state=delivery_state,
                        media_requirements=active_media_requirements,
                        request_timeout=generation_timeout,
                        max_retries=generation_max_retries,
                        agent_events=agent_events,
                        tool_trace=active_tool_trace,
                    )
                native_prepared = any(item.get("source_tool") == "native_image" for item in list_prepared_media())
                if (media_requested or native_prepared) and not _requested_media_confirmed(
                    delivery_state, active_media_requirements
                ):
                    return await _recover_requested_media(
                        _without_invalid_tail(transcript),
                        system=system,
                        model=model,
                        delivery_state=delivery_state,
                        media_requirements=active_media_requirements,
                        request_timeout=generation_timeout,
                        max_retries=generation_max_retries,
                        agent_events=agent_events,
                        tool_trace=active_tool_trace,
                    )
                if delivery_state.confirmed_deliveries:
                    # send_msg already delivered; trailing prose is never sent, so skip any finalizer rewrite.
                    return response
                if _tool_call_limit_hit(response):
                    visible_reply_required = _requires_visible_reply(delivery_state)
                    return await finalize(
                        transcript, suffix=_FINALIZATION_SUFFIX, require_visible=visible_reply_required
                    )
                if has_visible_reply(response):
                    return response
                if delivery_state.delivery_attempts:
                    return response
                _LOGGER.warning("model returned no visible reply; retrying once without tools")
                return await finalize(
                    _without_invalid_tail(transcript), suffix=_VISIBLE_RETRY_SUFFIX, require_visible=True
                )

            if not tool_loop_exhausted:
                raise RuntimeError(_TOOL_LOOP_EXHAUSTED)
            if delivery_state.confirmed_deliveries:
                return litellm.ModelResponse()
            visible_reply_required = _requires_visible_reply(delivery_state)
            return await finalize(messages, suffix=_FINALIZATION_SUFFIX, require_visible=visible_reply_required)

        while True:
            finalization_transcript = None
            response = await run()
            active_resolution = current_turn_resolution()
            if (
                not (active_resolution is not None and active_resolution.explicit)
                and not delivery_state.confirmed_deliveries
                and (guidance := prose_layout_error(_final_reply_text(response)))
            ):
                transcript = _response_transcript(response, finalization_transcript or messages)
                content = response_content(response)
                if (
                    not transcript
                    or transcript[-1].get("role") != "assistant"
                    or transcript[-1].get("content") != content
                ):
                    transcript = [*transcript, {"role": "assistant", "content": content}]
                finalization_transcript = transcript
                response = await _recover_reply_layout(
                    transcript,
                    system=system,
                    model=model,
                    delivery_state=delivery_state,
                    guidance=guidance,
                    request_timeout=generation_timeout,
                    agent_events=agent_events,
                    tool_trace=active_tool_trace,
                )
            if complete is None:
                return response
            delivered_before = len(delivery_state.delivered_texts)
            try:
                await complete(response)
                return response
            except SteerPending:
                messages = _without_invalid_tail(_response_transcript(response, finalization_transcript or messages))
                for text in delivery_state.delivered_texts[delivered_before:]:
                    messages.append({"role": "assistant", "content": text})
                active_resolution = current_turn_resolution()
                if active_resolution is not None:
                    active_resolution.outcome = "automatic"
                    active_resolution.reason = active_resolution.reply = ""


async def _finalize_without_tools(
    messages: list[ChatMessage],
    *,
    system: str,
    model: str | None,
    channel_id: str,
    suffix: str,
    delivery_state: DeliveryState,
    require_visible: bool,
    request_timeout: float,
    agent_events: AgentTurnRecorder | None,
    tool_trace: ToolTraceRecorder,
) -> litellm.ModelResponse:
    if delivery_state.delivery_attempts > delivery_state.confirmed_deliveries:
        raise RuntimeError("Delivery outcome is unknown; do not correct or replay the send attempt")
    conf = cast(ScopedModel, current_main_model(model)) or get_model_config(model, channel_id)
    excluded_extra = {
        "tools",
        "tool_choice",
        "functions",
        "function_call",
        "parallel_tool_calls",
        "response_format",
        "timeout",
    }
    extra = {key: value for key, value in conf.extra.items() if key not in excluded_extra}
    response = await _record_model_attempt(
        lambda: capture_completion(
            litellm.acompletion,
            model=conf.name,
            messages=[
                {"role": "system", "content": f"{system}\n\n{suffix}"},
                *messages,
            ],
            base_url=conf.base_url,
            api_key=conf.api_key,
            timeout=request_timeout,
            **extra,
        ),
        recorder=agent_events,
        tool_trace=tool_trace,
        model_name=conf.name,
    )
    completion = cast(litellm.ModelResponse, response)
    content = response_content(completion)
    native_images = response_images(completion)
    if (not content.strip() and not native_images) or (
        require_visible and not has_visible_reply(completion) and not native_images
    ):
        raise RuntimeError(_FINALIZATION_FAILED)
    return completion
