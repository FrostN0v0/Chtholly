"""Message-created handler for llm_chat."""

from __future__ import annotations

import re
from typing import Any
import asyncio
from functools import partial
from contextlib import suppress, nullcontext

from arclet.entari import At, Session, MessageCreatedEvent, plugin, plugin_config
from arclet.letoderea import STOP, BLOCK
from arclet.entari.config import EntariConfig
from arclet.entari.filter import superusers
from arclet.entari.logger import log
from arclet.letoderea.context import Contexts
from entari_plugin_llm.config import get_model_config
from arclet.entari.plugin.model import Plugin
from entari_plugin_llm.exception import ModelNotFoundError

_superuser_check = superusers().check


async def _is_operator(session: Session) -> bool:
    return await _superuser_check(session) is not STOP


from utils.llm_model_core.snapshot import pin_main_model, main_model_scope

from .config import LLMChatConfig
from .chat_models import chat_turn_config
from .identity import resolve_chat_identity, resolve_mentioned_participants
from .steering import SteeringState, current_steering
from .generation import generate_chat_response
from .core.errors import summarize_exception
from .chat_context import (
    build_image_notes,
    render_user_storage,
    serialize_user_turn,
    reply_with_image_views,
    model_supports_image_input,
    build_multimodal_user_content,
    register_message_image_inputs,
)
from .image_inputs import ImageInputs, image_inputs_scope, current_image_inputs
from .reply_record import bind_bot_reply, bind_reply_record, group_reply_targets_scope
from .steer_inputs import bind_steer_inputs
from .tool_runtime import get_registered_tool_schemas
from .channel_turns import steer_participant_turn, cancel_active_participant_turns
from .memory.worker import cancel_pending_extractions, schedule_memory_extraction
from .reply_context import collect_reply_context
from .delivery_audit import delivery_audit_scope, current_delivery_audit
from .group_delivery import group_delivery_scope
from .turn_lifecycle import settle_owned
from .chat_completion import settle_chat_response
from .context_builder import build_baseline_fingerprint
from .forward_context import resolve_merged_forward_messages
from .tools._delivery import send_with_delivery
from .agent_turn_setup import PreparedAgentTurn, prepare_agent_turn
from .core.personality import resolve_persona
from .agent_attachments import capture_user_input_images
from .questions.runtime import close_question_runtime
from .reaction_feedback import (
    ReactionFeedback,
    MessageReactionFeedback,
    settle_reaction_update,
)
from .operations.routing import chat_accepts_image
from .member_continuation import dialogue_control_scope, current_dialogue_control
from .native_image_delivery import native_image_delivery_scope

_LOGGER = log.wrapper("[llm_chat]")
_CHAT_FAILURE_REPLY = "这次回复没有成功，请稍后重试。"
_MEDIA_FAILURE_REPLY = "这次没有完成图片处理。"


async def _addressed_to_me(session: Session, is_reply_me: bool = False, is_notice_me: bool = False) -> bool:
    """Accept explicit mentions/replies plus At(bot) at any position."""
    if is_reply_me or is_notice_me:
        return True
    self_id = session.account.self_id
    return any(at.id == self_id for at in session.elements.select(At) if at.id)


def _is_prefixed_command(text: str) -> bool:
    stripped = text.lstrip()
    basic = EntariConfig.instance.basic
    if any(prefix and stripped.startswith(prefix) for prefix in basic.prefix):
        return True
    nickname = basic.nickname.strip()
    return bool(nickname and re.match(rf"^@?{re.escape(nickname)}[，,:\s]+", stripped))


config = plugin_config(LLMChatConfig)
plug = Plugin.current()


async def close_chat_runtime() -> None:
    await cancel_active_participant_turns()
    await close_question_runtime()


plugin.collect_disposes(close_chat_runtime)
plugin.collect_disposes(cancel_pending_extractions)


async def on_chat(session: Session, ctx: Contexts):
    if ctx.get("$llm_chat_member_admission") is None:
        return BLOCK
    return await _run_member_chat(session, ctx)


@steer_participant_turn
async def _run_member_chat(session: Session, ctx: Contexts):
    state = current_steering()
    try:
        return await handle_chat_turn(session, ctx)
    finally:
        if state is None or not (state.exchange_settled or state.closed):
            admission = ctx.get("$llm_chat_member_admission")
            if admission is not None:
                from .participant_exchanges import close_scope_exchanges
                try:
                    await settle_owned(close_scope_exchanges(admission.policy.scope_id,
                        platform_user_id=str(session.user.id)))
                except Exception as exc:
                    _LOGGER.warning(f"member exchange closure failed: {type(exc).__name__}")


async def handle_chat_turn(
    session: Session,
    ctx: Contexts,
):
    """Run one admitted member message or verified question answer."""
    steering = current_steering()
    if steering is None or not steering.owns(session):
        raise RuntimeError("Chat execution requires an admitted member owner")
    if steering.closed:
        raise asyncio.CancelledError("Member owner is no longer current")
    reaction = MessageReactionFeedback(session, _LOGGER.warning)
    inputs = ImageInputs(warn=_LOGGER.warning)
    admission = ctx.get("$llm_chat_member_admission")
    with (
        group_delivery_scope(session),
        group_reply_targets_scope(session, admission.policy.scope_id) if admission is not None else nullcontext(),
        delivery_audit_scope(session, _LOGGER.warning),
        main_model_scope(),
        image_inputs_scope(inputs),
        dialogue_control_scope(),
    ):
        try:
            await reaction.start()
            result = await _run_chat(session, ctx, reaction, steering)
            if not reaction.terminal:
                await reaction.finish("failed")
            return result
        except asyncio.CancelledError:
            await settle_reaction_update(reaction.clear_transient())
            raise
        except Exception:
            await settle_reaction_update(reaction.finish("failed"))
            raise
        finally:
            close_task = asyncio.create_task(inputs.aclose())
            try:
                await asyncio.shield(close_task)
            except asyncio.CancelledError:
                await close_task
                raise


async def _run_chat(
    session: Session,
    ctx: Contexts,
    reaction: ReactionFeedback,
    steering: SteeringState,
):
    active_config = config
    model_text = session.elements.extract_plain_text().strip()
    raw_user_text = model_text
    admission = ctx.get("$llm_chat_member_admission")
    quoted_body = None
    channel_id = session.channel.id
    inputs = current_image_inputs()
    if inputs is None:
        raise RuntimeError("Chat image inputs were not bound")
    if admission is not None and admission.quoted_message_id:
        persona = resolve_persona(active_config.persona, admission.policy.persona_key)
        persona_hash = build_baseline_fingerprint(
            model_name="", persona=persona.baseline_text, tool_schemas=(),
        ).persona_hash
        reply_to, quoted_body = await bind_bot_reply(
            session, admission.policy.scope_id, admission.quoted_message_id,
            persona_hash=persona_hash, warn=_LOGGER.warning,
        )
    else:
        reply_to = await bind_reply_record(session, collect_reply_context(session), warn=_LOGGER.warning)
    register_message_image_inputs(session, inputs, reply_to=reply_to, quoted_body=quoted_body)
    has_images = bool(inputs.input_views(session=session))

    try:
        forwarded_messages = await resolve_merged_forward_messages(
            active_config, session, _LOGGER.warning, quoted_body=quoted_body,
        )
    except Exception as exc:
        _LOGGER.warning(f"merged forward normalization failed: {type(exc).__name__}")
        forwarded_messages = []

    if not model_text and not has_images and not forwarded_messages and reply_to is None:
        await reaction.finish("failed")
        return BLOCK

    from .questions.runtime import current_question_resume
    try:
        if admission is not None:
            selection = admission.policy.model_name
        else:
            from .db import session as read_session
            from .scope_policy_store import load_scope_policy

            resume = current_question_resume()
            async with read_session() as db:
                policy = await load_scope_policy(db, resume.scope_id) if resume is not None else None
            selection = policy.model_name if policy else ""
        active_config = chat_turn_config(config, selection)
        model_name = pin_main_model(get_model_config(active_config.chat.model, channel_id)).name
    except ModelNotFoundError as exc:
        _LOGGER.warning(f"channel model resolve failed: {summarize_exception(exc)}")
        await send_with_delivery(session, "没有可用的聊天模型，请用 /模型 查看。", None)
        await reaction.finish("failed")
        return BLOCK
    supports_image_input = chat_accepts_image(
        active_config.operations, model_name, channel_id, has_image_inputs=has_images,
        legacy_supports_images=model_supports_image_input(model_name),
    )
    inputs.supports_image_input = supports_image_input

    try:
        identity = await resolve_chat_identity(session)
    except Exception as exc:
        _LOGGER.warning(f"user identity resolve failed: {summarize_exception(exc)}")
        await send_with_delivery(session, _CHAT_FAILURE_REPLY, None)
        await reaction.finish("failed")
        return BLOCK
    user_name = identity.display_name
    mentioned_participants = await resolve_mentioned_participants(session)

    current_content: str | list[dict[str, Any]] | None = None
    if supports_image_input:
        current_content, content = await build_multimodal_user_content(
            active_config,
            session,
            user_name,
            model_text,
            _LOGGER.warning,
            forwarded_messages=forwarded_messages,
            mentioned_participants=mentioned_participants,
            reply_to=reply_to,
        )
    else:
        image_notes = await build_image_notes(active_config, session, _LOGGER.warning, forwarded_messages)
        if image_notes:
            model_text = " ".join(part for part in [model_text, *image_notes] if part)
        views = inputs.input_views(session=session)
        reply_to = reply_with_image_views(reply_to, views)
        content = render_user_storage(model_text, forwarded_messages, reply_to=reply_to, input_images=views)
        current_content = serialize_user_turn(
            user_name,
            model_text,
            forwarded_messages,
            mentioned_participants,
            views,
            reply_to=reply_to,
        )

    if not content:
        await reaction.finish("failed")
        return BLOCK
    input_attachments = await capture_user_input_images(
        session,
        inputs,
        warn=_LOGGER.warning,
    )
    prepared = await prepare_agent_turn(
        active_config,
        session,
        identity,
        model_name=model_name,
        model_text=model_text,
        raw_user_text=raw_user_text,
        content=content,
        current_content=current_content,
        forwarded_messages=forwarded_messages,
        mentioned_participants=mentioned_participants,
        reply_to=reply_to,
        warn=_LOGGER.warning,
        tool_schemas=get_registered_tool_schemas(),
        input_attachments=input_attachments,
        image_inputs=inputs,
        is_operator=await _is_operator(session),
        member_admission=admission,
    )
    inputs.commit_input_audit()
    from .participant_exchanges import begin_exchange, settle_exchange

    try:
        if steering.closed or (steering.scope_policy is not None and steering.scope_policy != prepared.scope_policy):
            raise asyncio.CancelledError("Member exchange policy changed before generation")
        steering.scope_policy = prepared.scope_policy
        bind_steer_inputs(steering, prepared, active_config, session, model_name=model_name, warn=_LOGGER.warning)
        if current_question_resume() is None and prepared.lifecycle.agent_turn_id is not None:
            prepared.lifecycle.exchange_claim = await settle_owned(
                begin_exchange(prepared.scope_policy, str(session.user.id), prepared.lifecycle.agent_turn_id)
            )
            task = asyncio.current_task()
            if prepared.lifecycle.exchange_claim is None or steering.closed or (task is not None and task.cancelling()):
                raise asyncio.CancelledError("Member exchange policy changed before generation")
    except BaseException as exc:
        terminal = "cancelled" if isinstance(exc, asyncio.CancelledError) else "failed"
        if prepared.lifecycle.exchange_claim is not None:
            await settle_owned(
                settle_exchange(prepared.lifecycle.exchange_claim, status=terminal,
                                confirmed=0, attempts=0, continuation="end")
            )
        await settle_owned(prepared.lifecycle.preserve_and_rollback())
        await settle_owned(prepared.lifecycle.finalize_agent_turn(terminal))
        raise
    await run_prepared_agent_turn(
        session,
        ctx,
        prepared,
        model_name=model_name,
        turn_config=active_config,
        reaction=reaction,
    )
    return BLOCK


async def run_prepared_agent_turn(
    session: Session,
    ctx: Contexts | None,
    prepared: PreparedAgentTurn,
    *,
    model_name: str | None,
    reaction: ReactionFeedback | None = None,
    turn_config: LLMChatConfig | None = None,
) -> str:
    """Run and finalize a prepared member turn or a claimed reminder."""
    active_config = turn_config or config
    user_id = prepared.agent_access.user_id
    channel_id = session.channel.id

    delivery_audit = current_delivery_audit()
    if delivery_audit is not None:
        delivery_audit.bind(prepared.agent_events)
    chat_messages = prepared.chat_messages
    system = prepared.system
    media_requested = prepared.media_requested
    web_limits = prepared.web_limits
    delivery_state = prepared.delivery_state
    image_inputs = prepared.image_inputs
    turn = prepared.lifecycle
    resolution = prepared.resolution
    agent_events = prepared.agent_events
    agent_access = prepared.agent_access
    turn_status = "failed"
    completion_status: str | None = None

    async def complete(response: object) -> None:
        nonlocal completion_status
        if completion_status is None:
            completion_status = await settle_chat_response(session, prepared, response, reaction)

    try:
        try:
            with native_image_delivery_scope(partial(turn.prepare_model_images, session)):
                response = await generate_chat_response(
                    chat_messages,
                    system=system,
                    model=model_name,
                    channel_id=channel_id,
                    ctx=ctx,
                    web_limits=web_limits,
                    delivery_state=delivery_state,
                    image_inputs=image_inputs,
                    media_intent=prepared.media_intent,
                    request_timeout=active_config.chat.request_timeout,
                    media_request_timeout=active_config.chat.media_request_timeout,
                    tool_trace=turn.tool_trace,
                    agent_events=agent_events,
                    agent_access=agent_access,
                    resolution=resolution,
                    complete=complete,
                    native_session=session,
                    operations=active_config.operations,
                )
        except asyncio.CancelledError:
            turn.capture_tool_events()
            turn_status = "partial" if delivery_state.confirmed_deliveries else "cancelled"
            await turn.preserve_and_rollback()
            if reaction is not None and delivery_state.confirmed_deliveries:
                await settle_reaction_update(reaction.finish("partial"))
            raise
        except Exception as exc:
            turn.capture_tool_events()
            _LOGGER.warning(f"llm generate failed: {summarize_exception(exc)}")
            if delivery_state.delivery_attempts:
                await turn.preserve_and_rollback()
                if reaction is not None:
                    await reaction.finish("partial" if delivery_state.confirmed_deliveries else "failed")
                return "partial" if delivery_state.confirmed_deliveries else "failed"
            if reaction is None:
                await turn.preserve_and_rollback()
                return "failed"
            failure_reply = _MEDIA_FAILURE_REPLY if media_requested else _CHAT_FAILURE_REPLY
            try:
                if await turn.deliver_model_reply(session, failure_reply):
                    await turn.persist_delivered_text()
                    turn_status = "failed"
            except asyncio.CancelledError:
                raise
            except Exception as delivery_exc:
                await turn.preserve_and_rollback()
                _LOGGER.warning(f"generation failure notice delivery failed: {summarize_exception(delivery_exc)}")
            await reaction.finish("failed")
            return turn_status

        await complete(response)
        turn_status = completion_status or "failed"
        return turn_status
    except asyncio.CancelledError:
        if turn_status == "failed":
            turn_status = "partial" if delivery_state.confirmed_deliveries else "cancelled"
            await turn.preserve_and_rollback()
        raise
    finally:
        if (
            turn_status not in {"completed", "declined", "silent", "waiting_input", "cancelled"}
            and delivery_state.confirmed_deliveries
        ):
            turn_status = "partial"

        async def finalize_with_delivery_audit() -> None:
            if delivery_audit is not None:
                await delivery_audit.drain()
            await turn.finalize_agent_turn(turn_status)
            from .participant_exchanges import settle_exchange

            control = current_dialogue_control()
            continuation = control.continuation if control is not None else "listen"
            claim = turn.exchange_claim
            if claim is not None:
                await settle_exchange(claim, status=turn_status, confirmed=delivery_state.confirmed_deliveries,
                    attempts=delivery_state.delivery_attempts, continuation=continuation)
                steering = current_steering()
                if steering is not None:
                    steering.exchange_settled = True
                    steering.continuation.confirmed = (
                        turn_status == "completed" and continuation == "listen"
                        and delivery_state.delivery_attempts == delivery_state.confirmed_deliveries > 0
                    )
            if (
                agent_access.trigger_kind == "message"
                and turn_status in {"completed", "silent", "declined"}
                and turn.agent_turn_id is not None
            ):
                schedule_memory_extraction(
                    active_config,
                    turn_id=turn.agent_turn_id,
                    user_id=user_id,
                    channel_id=channel_id,
                    persona_prompt=prepared.persona.prompt,
                    warn=_LOGGER.warning,
                )

        finalize_task = asyncio.create_task(finalize_with_delivery_audit())
        try:
            await asyncio.shield(finalize_task)
        except asyncio.CancelledError:
            with suppress(asyncio.CancelledError):
                await settle_owned(finalize_task)
            raise


@plug.dispatch(MessageCreatedEvent).register(priority=999)
async def block_native_llm_fallback():
    return BLOCK
