"""Chat generation orchestration and final-response recovery."""

from __future__ import annotations

import json
import time
from typing import Any, cast
import asyncio
from contextlib import AsyncExitStack, nullcontext
from collections.abc import Callable, Awaitable

from arclet.entari import Session
from arclet.letoderea import Contexts
from entari_plugin_llm import GenericResponse, llm, supports_vision  # entari: plugin
from agno.models.message import Message as AgnoMessage
from arclet.entari.logger import log
from entari_plugin_llm.config import ScopedModel

from utils.turn_resolution_core import (
    TurnResolution,
    turn_resolution_scope,
    current_turn_resolution,
)
from utils.llm_model_core.completion import strict_generate
from utils.llm_model_core.provider import provider_clients_scope
from utils.llm_model_core.messages import normalize_model_messages

from .steering import SteerPending
from .core.media import has_meaningful_text, strip_internal_media_records
from .core.types import ChatMessage
from .core.model_messages import project_model_messages
from .web.policy import WebAccessLimits, llm_chat_web_access_scope
from .tool_policy import delivery_tool_scope, tool_execution_scope
from .product_runtime import create_run_options, product_generation_scope
from .provider_boundary import configure_product_model
from .core.errors import is_moderation_empty_choices_error
from .image_inputs import ImageInputs, image_inputs_scope, current_image_inputs
from .agent_context import AgentAccessContext, agent_access_scope, current_agent_access
from .core.delivery import (
    DeliveryState,
    llm_chat_delivery_scope,
    strip_trailing_end_of_response,
)
from .prepared_media import list_prepared_media, prepared_media_scope, pending_requested_media
from .core.tool_trace import ToolTraceRecorder, llm_chat_tool_trace_scope
from .runtime_context import llm_chat_context_scope
from .core.agent_trace import AgentTurnRecorder
from .core.model_audit import sanitize_audit_value
from .core.media_delivery import (
    MediaIntent,
    build_media_intent,
    contextual_media_kind,
    media_intent_scope,
    is_media_unavailable_reply,
    latest_user_requests_media,
    strip_media_unavailable_marker,
)
from .model_audit_runtime import model_audit_scope
from .operations import OperationSettings
from .operations.routing import messages_include_images, model_route
from .operations.telemetry import current_invocation, invocation_scope, operation_span
from .channel_message_refs import ChannelMessageReferences, channel_message_scope
from .core.artifact_access import is_artifact_request
from .core.user_turns import update_user_payload
from .native_image_delivery import capture_native_images_scope
from .core.tool_trace_safety import sanitize_json

_FINALIZATION_FAILED = "LLM finalization did not return a response"
_MEDIA_RECOVERY_FAILED = "Requested media was not confirmed and no truthful unavailable reply was provided"
_MEDIA_RECOVERY_SUFFIX = (
    "The user requested attached media. The following kinds still lack a confirmed send: {kinds}. "
    "Use the existing prepared resources when suitable. Only prepare a resource if still needed and authorized, "
    "then use send_msg with its media_ref. Preparation and text alone are not delivery. Continue from existing "
    "results: do not repeat any completed tool effects, confirmed sends, or attempts with unknown outcomes. "
    "If the remaining media is unavailable, explain honestly in character, starting final text with "
    "[MEDIA_UNAVAILABLE], or explicitly decline. Never claim unsent media was sent."
)
_IMAGE_EDIT_GUIDANCE = (
    "Select the requested originals from current authorized inputs and task context. When the user means "
    "the image they replied to, use that exact message's image_ref; if missing, read_channel_messages(quoted=true). "
    "A quoted text question is not an image source. For earlier images use task_image_recovery, reacquired assets "
    "or relevant history. If several originals need independent edits, call edit_image once per original and "
    "send each result. Never substitute another image or a new generation. Ask for missing input only if a target "
    "cannot be identified or recovered; do not ask the user to change how they reply."
)
_WEB_REFERENCE_GUIDANCE = (
    "Use matched original web image pixels issued by the authorized web tools as visual reference inputs, "
    "not a search snippet, a guessed URL, or unreferenced output."
)
_VISIBLE_RETRY_SUFFIX = (
    "上一条候选回复不可发送：它为空、只包含空白或标点、只包含结束控制标记，或复述了历史中的媒体发送记录。"
    "本轮没有发生任何发送尝试。不得再调用工具，不得输出媒体发送记录或 [END_OF_RESPONSE]，"
    "也不得声称已经发送媒体；请直接给出一条自然、可见且符合当前对话的最终回复。"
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
_GenerateWithTools = Callable[..., Awaitable[GenericResponse[None]]]


def response_content(response: object) -> str:
    content = getattr(response, "content", None)
    return content if isinstance(content, str) else ""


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


def _agno_messages(response: object) -> list[AgnoMessage]:
    messages = getattr(response, "messages", None)
    if not isinstance(messages, list):
        return []
    return [message for message in messages if isinstance(message, AgnoMessage)]


def _response_transcript(response: object, fallback: list[ChatMessage]) -> list[ChatMessage]:
    messages = [message for message in _agno_messages(response) if message.role != "system"]
    return project_model_messages(messages) if messages else fallback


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
    generate: _GenerateWithTools,
    request_timeout: float,
) -> GenericResponse[None]:
    """Retry one moderation-empty response without historical or binary context."""

    _LOGGER.warning("provider moderation returned no choices; retrying isolated current turn once")
    return await generate(
        isolated_messages,
        system=_moderation_recovery_system(system),
        request_timeout=request_timeout,
        max_retries=0,
        parallel_tool_calls=False,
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
    async with provider_clients_scope():
        with capture_native_images_scope() as native_images:
            response = cast(
                GenericResponse[None],
                await llm.generate(
                    normalize_model_messages(messages),
                    system=system,
                    model=model,
                    runtime=create_run_options(model),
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
    invocation = current_invocation()
    attempt = (
        recorder.next_attempt() if recorder is not None
        else invocation.attempt + 1 if invocation is not None else tool_trace.attempt
    )
    if invocation is not None:
        invocation.attempt = attempt
    tool_trace.set_attempt(attempt)
    started = time.monotonic()
    try:
        with operation_span("model.attempt", dimension=model_name), model_audit_scope(recorder):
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
    complete: Callable[[GenericResponse[None]], Awaitable[None]] | None = None,
    native_session: Session | None = None,
    operations: OperationSettings | None = None,
) -> GenericResponse[None]:
    """Generate with a longer single-attempt timeout for explicit media requests."""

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
        else build_media_intent(
            raw_user_text,
            has_image_inputs=bool(active_inputs.input_views()) or getattr(native_session, "quote", None) is not None,
        )
    )
    active_tool_trace = tool_trace or ToolTraceRecorder()
    active_message_references = ChannelMessageReferences()
    has_pixels = messages_include_images(messages)
    task = "vision_chat" if has_pixels else "chat"
    route = model_route(task, model, channel_id, settings=operations, image_input=has_pixels)
    async with AsyncExitStack() as scopes:
        if owns_inputs:
            scopes.push_async_callback(active_inputs.aclose)
        invocation = scopes.enter_context(invocation_scope(task, turn_id=agent_access.turn_id if agent_access else None))
        scopes.enter_context(image_inputs_scope(active_inputs))
        active_media_requirements = scopes.enter_context(media_intent_scope(intent))
        scopes.enter_context(channel_message_scope(active_message_references))
        scopes.enter_context(turn_resolution_scope(resolution or TurnResolution()))
        scopes.enter_context(tool_execution_scope())
        scopes.enter_context(delivery_tool_scope())
        scopes.enter_context(llm_chat_web_access_scope(web_limits))
        scopes.enter_context(llm_chat_delivery_scope(delivery_state))
        scopes.enter_context(llm_chat_tool_trace_scope(active_tool_trace))
        scopes.enter_context(llm_chat_context_scope(ctx))
        scopes.enter_context(agent_access_scope(agent_access) if agent_access is not None else nullcontext())
        await scopes.enter_async_context(prepared_media_scope())
        from .questions.runtime import current_question_resume

        resume = current_question_resume()
        if resume is not None:
            from .questions.media import restore_question_media

            recovered = await restore_question_media(native_session, resume)
            if recovered:
                index = next(index for index in range(len(messages) - 1, -1, -1) if messages[index]["role"] == "user")
                current = update_user_payload(messages[index], lambda payload: {**payload, "task_image_recovery": recovered})
                messages = [*messages[:index], current, *messages[index + 1 :]]

        def replay_safe() -> bool:
            active_resolution = current_turn_resolution()
            return (
                delivery_state.delivery_attempts == 0
                and delivery_state.confirmed_deliveries == 0
                and not (active_resolution is not None and active_resolution.explicit)
                and not any(
                    event.status == "pending" or event.effect in {"confirmed", "partial", "unknown"}
                    for event in active_tool_trace.events
                )
            )

        async def generate(
            transcript: list[ChatMessage], *, system: str, request_timeout: float,
            max_retries: int | None = None, parallel_tool_calls: bool | None = None,
        ) -> GenericResponse[None]:
            async def attempt(candidate: ScopedModel) -> GenericResponse[None]:
                if route.configured:
                    active_inputs.supports_image_input = supports_vision(candidate)
                with product_generation_scope(candidate, session=native_session, ctx=ctx):
                    return cast(GenericResponse[None], await _record_model_attempt(
                        lambda: _generate_with_tools(
                            transcript, system=system, model=candidate.name if route.configured else model,
                            request_timeout=request_timeout, max_retries=max_retries,
                            parallel_tool_calls=parallel_tool_calls,
                        ),
                        recorder=agent_events, tool_trace=active_tool_trace, model_name=candidate.name,
                    ))

            return await route.run(attempt, replay_safe=replay_safe)

        if resume is not None and any(
            isinstance(effect, dict) and (
                effect.get("status") == "pending" or effect.get("effect") in {"confirmed", "partial", "unknown"}
            )
            for effect in resume.checkpoint.get("effects", [])
        ):
            invocation.effects_started = True
        finalization_transcript: list[ChatMessage] | None = None

        async def finalize(transcript: list[ChatMessage]) -> GenericResponse[None]:
            nonlocal finalization_transcript
            finalization_transcript = transcript
            final_route = model_route(
                "finalize", model, channel_id, settings=operations,
                image_input=messages_include_images(transcript), fallback=route.model,
            )
            async def synthesize(candidate: ScopedModel) -> GenericResponse[None]:
                if final_route.configured:
                    active_inputs.supports_image_input = supports_vision(candidate)
                return await _synthesize_reply_without_tools(
                    transcript, system=system, model_config=candidate,
                    request_timeout=request_timeout, agent_events=agent_events, tool_trace=active_tool_trace,
                )

            return await final_route.run(synthesize, replay_safe=replay_safe)

        def current_media_text() -> str:
            access = current_agent_access()
            return access.raw_user_text if access is not None else raw_user_text

        def media_system() -> str:
            intent = active_media_requirements.intent
            guidance = []
            if intent.requires_source_edit:
                guidance.append(_IMAGE_EDIT_GUIDANCE)
            if intent.requires_web_reference:
                guidance.append(_WEB_REFERENCE_GUIDANCE)
            return "\n\n".join((system, *guidance)) if guidance else system

        async def run() -> GenericResponse[None]:
            nonlocal finalization_transcript
            current_text = current_media_text()
            active_media_requirements.contextual_kind = contextual_media_kind(current_text, messages)
            delivery_requested = (
                active_media_requirements.requested
                or is_artifact_request(current_text)
                or is_artifact_request(current_text, "send")
            )
            media_timeout_hint = latest_user_requests_media(messages)
            generation_timeout = media_request_timeout if delivery_requested or media_timeout_hint else request_timeout
            generation_max_retries = 0 if delivery_requested else None
            response_context = messages
            try:
                response = await generate(
                    messages,
                    system=media_system(),
                    request_timeout=generation_timeout,
                    max_retries=generation_max_retries,
                    parallel_tool_calls=False if delivery_requested else None,
                )
            except RuntimeError as exc:
                if not (
                    is_moderation_empty_choices_error(exc)
                    and not active_tool_trace.events
                    and delivery_state.delivery_attempts == 0
                ):
                    raise
                response_context = _isolated_latest_user_turn(messages)
                response = await _recover_moderation_empty_choices(
                    response_context,
                    system=media_system(),
                    generate=generate,
                    request_timeout=generation_timeout,
                )
            active_resolution = resolution or current_turn_resolution()
            if active_resolution is not None and active_resolution.explicit:
                _suppress_native_images(response)
                return response

            transcript = _response_transcript(response, response_context)
            active_media_requirements.contextual_kind = contextual_media_kind(current_media_text(), transcript)
            optional_candidate = not active_media_requirements.requested and any(
                item.get("source_tool") == "native_image" for item in list_prepared_media()
            )
            if active_media_requirements.intent.requires_source_edit and native_session is not None:
                active_inputs.refresh_edit_target(native_session)
            missing = active_media_requirements.missing_kinds
            if optional_candidate and not delivery_state.confirmed_media_deliveries:
                # A native candidate is not a member request: offer composition
                # without taking away the model's choice to decline or stay silent.
                missing = frozenset({"image"})
            if missing:
                if is_media_unavailable_reply(response_content(response)) and has_visible_reply(response):
                    return response
                if delivery_state.delivery_attempts > delivery_state.confirmed_deliveries:
                    if has_visible_reply(response):
                        raise RuntimeError("Media delivery outcome is unknown; do not replay the send attempt")
                    return response
                recovery_system = _MEDIA_RECOVERY_SUFFIX.format(kinds=", ".join(sorted(missing)))
                prepared = pending_requested_media(active_media_requirements)
                if optional_candidate:
                    prepared = list_prepared_media()
                    recovery_system = (
                        "You have prepared optional image output. Compose it with send_msg if appropriate, "
                        "or use a text reply or finish_turn(silent). Nothing has been sent automatically."
                    )
                if prepared:
                    recovery_system += "\nPrepared resources (not sent): " + json.dumps(prepared, ensure_ascii=False)
                _LOGGER.warning("requested media not confirmed; retrying once with existing tools")
                recovery_transcript = _without_invalid_tail(transcript)
                finalization_transcript = recovery_transcript
                response = await generate(
                    recovery_transcript,
                    system=f"{media_system()}\n\n{recovery_system}",
                    request_timeout=media_request_timeout,
                    max_retries=0,
                    parallel_tool_calls=False,
                )
                active_resolution = current_turn_resolution()
                if active_resolution is not None and active_resolution.explicit:
                    _suppress_native_images(response)
                    return response
                if active_media_requirements.intent.requires_source_edit and native_session is not None:
                    active_inputs.refresh_edit_target(native_session)
                if not active_media_requirements.missing_kinds:
                    return response
                if delivery_state.delivery_attempts > delivery_state.confirmed_deliveries:
                    if has_visible_reply(response):
                        raise RuntimeError("Media delivery outcome is unknown; do not replay the send attempt")
                    return response
                if is_media_unavailable_reply(response_content(response)) and has_visible_reply(response):
                    return response
                raise RuntimeError(_MEDIA_RECOVERY_FAILED)
            if has_visible_reply(response) or delivery_state.delivery_attempts:
                return response
            _LOGGER.warning("model returned no visible reply; retrying once without tools")
            return await finalize(_without_invalid_tail(transcript))

        while True:
            finalization_transcript = None
            response = await run()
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


async def _synthesize_reply_without_tools(
    messages: list[ChatMessage],
    *,
    system: str,
    model_config: ScopedModel,
    request_timeout: float,
    agent_events: AgentTurnRecorder | None,
    tool_trace: ToolTraceRecorder,
) -> GenericResponse[None]:
    response = cast(
        GenericResponse[None],
        await _record_model_attempt(
            lambda: strict_generate(
                model_config,
                messages=cast(list[dict[str, Any]], messages),
                system=f"{system}\n\n{_VISIBLE_RETRY_SUFFIX}",
                timeout=request_timeout,
                configure_model=configure_product_model,
            ),
            recorder=agent_events,
            tool_trace=tool_trace,
            model_name=model_config.name,
        ),
    )
    if not has_visible_reply(response):
        raise RuntimeError(_FINALIZATION_FAILED)
    return response
