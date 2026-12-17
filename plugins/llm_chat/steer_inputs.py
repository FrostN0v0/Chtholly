"""Normalize real participant supplements into one existing logical AgentTurn."""

from __future__ import annotations

from copy import deepcopy
from typing import TYPE_CHECKING, cast
from datetime import UTC, datetime
from dataclasses import replace
from collections.abc import Callable

from arclet.entari import Session

from utils.request_text import request_clauses

from .config import LLMChatConfig
from .identity import resolve_chat_identity, resolve_mentioned_participants
from .steering import SteerInput, SteeringState
from .temporal import input_time_context
from .core.types import ChatMessage
from .chat_context import (
    build_image_notes,
    render_user_storage,
    serialize_user_turn,
    collect_message_images,
    reply_with_image_views,
    build_multimodal_user_content,
    register_message_image_inputs,
)
from .image_inputs import image_inputs_scope
from .reply_record import bind_reply_record, register_reply_input
from .reply_context import collect_reply_context
from .context_builder import estimate_tokens
from .core.user_turns import derive_speaker_id, update_user_payload, attribute_user_payload
from .forward_context import resolve_merged_forward_messages
from .agent_attachments import capture_user_input_images
from .core.media_delivery import (
    build_media_intent,
    current_media_requirements,
)
from .core.artifact_access import is_artifact_request
from .core.tool_trace_safety import compact_text
from .conversation_journal.runtime import stamp_user_input_sources

if TYPE_CHECKING:
    from .agent_turn_setup import PreparedAgentTurn

_MAX_RECEIPT_TEXT = 50_000


class SteerInputRejected(RuntimeError):
    """A supplement was audited but cannot safely become executable input."""

    def __init__(self, reason: str) -> None:
        self.reason = reason
        super().__init__(f"Participant supplement refused: {reason}")


def bind_steer_inputs(
    state: SteeringState,
    prepared: PreparedAgentTurn,
    config: LLMChatConfig,
    root_session: Session,
    *,
    model_name: str | None,
    warn: Callable[[str], None],
) -> None:
    """Bind normalization, receipt audit, and policy refresh without another turn/session."""
    if state.processor is not None:
        raise RuntimeError("Participant input processor is already bound")
    if not state.owns(root_session) or state.inputs[0].session.event is not root_session.event:
        raise RuntimeError("Participant input processor requires the original root event")
    captured = deepcopy(config)
    state.request_input_budget = max(1024, int(captured.context.max_input_tokens) - max(0, int(captured.context.output_reserve_tokens)))
    recorder = prepared.agent_events
    original_access = prepared.agent_access
    inputs = prepared.image_inputs
    inputs.admit_input(root_session, state=state)
    base_messages: list[ChatMessage] = [{"role": "system", "content": prepared.system}, *prepared.chat_messages]
    applied_messages: dict[int, ChatMessage] = {}
    received: set[int] = set()
    terminal: set[int] = set()
    state.request_model_name = model_name
    state.media_request_timeout = captured.chat.media_request_timeout
    own_clauses = request_clauses(original_access.raw_user_text)
    own_authorized_inputs = [original_access.authorized_work or original_access.raw_user_text]

    def refresh_policy() -> None:
        trusted_text = "\n;\n".join(own_clauses)
        access = replace(
            original_access,
            raw_user_text=trusted_text,
            authorized_work="\n\n".join(own_authorized_inputs),
        )
        prepared.agent_access = access
        state.access = access
        has_images = bool(inputs.input_views()) or getattr(prepared, "has_task_images", False)
        intent = build_media_intent(trusted_text, has_image_inputs=has_images)
        artifact_requested = is_artifact_request(trusted_text)
        prepared.media_intent = intent
        prepared.media_requested = (
            intent.media_requested or artifact_requested or is_artifact_request(trusted_text, "send")
        )
        state.media_requested = prepared.media_requested
        requirements = current_media_requirements()
        if requirements is not None:
            requirements.intent = intent

    def on_receive(item: SteerInput) -> None:
        if item.sequence < 2 or item.sequence in received:
            return
        received.add(item.sequence)
        text = item.session.elements.extract_plain_text().strip()
        safe_text = compact_text(text, _MAX_RECEIPT_TEXT)
        event_message = getattr(item.session.event, "message", None)
        recorder.append(
            "steer_received",
            payload={
                "steer_sequence": item.sequence,
                "group_contribution": item.collaborator,
                "received_at": item.received_at.isoformat(),
                "content": safe_text,
                "text_chars": len(text),
                "text_truncated": len(text) > _MAX_RECEIPT_TEXT,
                "source_message_id": compact_text(getattr(event_message, "id", ""), 256),
            },
            model_visible=False,
            status="received",
            effect="none",
            created_at=(
                item.received_at.astimezone(UTC).replace(tzinfo=None)
                if item.received_at.tzinfo is not None
                else item.received_at
            ),
        )

    async def reject(item: SteerInput, reason: str, *, status: str = "refused") -> None:
        if item.sequence not in terminal:
            terminal.add(item.sequence)
            recorder.append(
                "steer_checkpoint",
                payload={
                    "steer_sequence": item.sequence,
                    "received_at": item.received_at.isoformat(),
                    "reason": reason,
                },
                model_visible=False,
                status=status,
                effect="none",
            )
            await recorder.flush()

    def check_budget(message: ChatMessage) -> None:
        if estimate_tokens(model_name, [*base_messages, *applied_messages.values(), message]) > state.request_input_budget:
            raise SteerInputRejected("input_budget_exceeded")

    async def process(item: SteerInput) -> ChatMessage:
        existing = applied_messages.get(item.sequence)
        if existing is not None:
            return existing
        if item.sequence < 2 or not (item.collaborator or state.owns(item.session)):
            raise SteerInputRejected("input_not_admitted")
        if item.sequence in terminal:
            raise SteerInputRejected("input_already_refused")
        on_receive(item)
        session = item.session
        from .questions.runtime import own_input

        raw_text = own_input(session)[0] if item.collaborator else session.elements.extract_plain_text().strip()
        try:
            check_budget({"role": "user", "content": serialize_user_turn("", raw_text)})
            if item.collaborator:
                # No attachment, command, history or profile authority is inherited
                # from the initiator. Keep this member out of the initiator's memory.
                identity = await resolve_chat_identity(session)
                speaker = derive_speaker_id(prepared.scope_ref, identity.user_id)
                source_time = input_time_context(session, observed_at=item.received_at)
                reference = register_reply_input(session)
                contribution = update_user_payload(
                    {"role": "user", "content": serialize_user_turn(identity.display_name, raw_text)},
                    lambda data: {
                        **data, "speaker_id": speaker, "source_time": source_time, "group_contribution": True,
                        **({"reply_to_ref": reference} if reference else {}),
                    },
                )
                check_budget(contribution)
                recorder.append(
                    "group_contribution", role="user", status="applied", model_visible=False,
                    payload={"steer_sequence": item.sequence, "speaker": identity.display_name,
                             "speaker_id": speaker, "source_time": source_time, "content": raw_text},
                )
                if not await recorder.flush():
                    raise SteerInputRejected("input_audit_persistence_failed")
                applied_messages[item.sequence] = contribution
                return contribution
            inputs.admit_input(session, state=state)
            with image_inputs_scope(inputs):
                reply_to = await bind_reply_record(session, collect_reply_context(session), warn=warn)
                register_message_image_inputs(session, inputs, reply_to=reply_to)
                try:
                    forwarded = await resolve_merged_forward_messages(captured, session, warn)
                except Exception as exc:
                    warn(f"steered merged forward normalization failed: {type(exc).__name__}")
                    forwarded = []
                if not raw_text and not collect_message_images(session) and not forwarded and reply_to is None:
                    raise SteerInputRejected("empty_input")
                identity = await resolve_chat_identity(session)
                if identity.user_id != original_access.user_id:
                    raise SteerInputRejected("participant_identity_changed")
                mentioned = await resolve_mentioned_participants(session)
                model_text = raw_text
                if inputs.supports_image_input:
                    current_content, content = await build_multimodal_user_content(
                        captured,
                        session,
                        identity.display_name,
                        raw_text,
                        warn,
                        forwarded_messages=forwarded,
                        mentioned_participants=mentioned,
                        reply_to=reply_to,
                    )
                else:
                    notes = await build_image_notes(captured, session, warn, forwarded)
                    model_text = " ".join(part for part in [raw_text, *notes] if part)
                    views = inputs.input_views(session=session)
                    reply_to = reply_with_image_views(reply_to, views)
                    content = render_user_storage(model_text, forwarded, reply_to=reply_to, input_images=views)
                    current_content = serialize_user_turn(
                        identity.display_name, model_text, forwarded, mentioned, views, reply_to=reply_to
                    )
                message: ChatMessage = {"role": "user", "content": current_content}
                source_time = input_time_context(session, observed_at=item.received_at)
                reference = register_reply_input(session)
                message = update_user_payload(message, lambda payload: {
                    **payload, "source_time": source_time, **({"reply_to_ref": reference} if reference else {}),
                })
                message = update_user_payload(
                    message,
                    lambda payload: attribute_user_payload(
                        payload, speaker_id=prepared.speaker_id, fallback_speaker=identity.display_name
                    ),
                )
                check_budget(message)
                attachments = await capture_user_input_images(session, inputs, warn=warn)
            message_id = await prepared.lifecycle.append_history(
                root_session.channel.id, identity.user_id, identity.display_name, "user", content
            )
            prepared.lifecycle.add_user_message(cast(int, message_id))
            applied_at = datetime.utcnow()
            stored_content = serialize_user_turn(
                identity.display_name,
                model_text,
                forwarded,
                mentioned,
                inputs.input_views(session=session),
                reply_to=reply_with_image_views(reply_to, inputs.input_views(session=session)),
                durable=True,
                source_time=source_time,
            )
            recorder.append(
                "user_input",
                role="user",
                payload={
                    "content": stored_content,
                    "speaker": identity.display_name,
                    "input_format": "structured_user_turn",
                    "fresh_context": False,
                    "attachments": attachments,
                    "steer_sequence": item.sequence,
                    "received_at": item.received_at.isoformat(),
                    "applied_at": applied_at.isoformat(),
                    "raw_user_text": raw_text,
                    "source_time": source_time,
                },
                status="applied",
                model_visible=True,
                created_at=applied_at,
            )
            inputs.commit_input_audit(session=session)
            await stamp_user_input_sources(recorder, session)
            if not await recorder.flush():
                raise SteerInputRejected("input_audit_persistence_failed")
            applied_messages[item.sequence] = message
            clauses = request_clauses(raw_text)
            own_clauses.extend(clauses)
            own_authorized_inputs.append(raw_text)
            refresh_policy()
            return message
        except SteerInputRejected as exc:
            await reject(item, exc.reason)
            raise
        except Exception as exc:
            warn(f"steered input normalization failed: {type(exc).__name__}")
            await reject(item, "input_normalization_failed", status="failed")
            raise SteerInputRejected("input_normalization_failed") from None

    async def on_close() -> None:
        for item in state.inputs:
            if not state.input_applied(item) and item.sequence not in terminal:
                await reject(item, "task_closed_before_application", status="unapplied")
        await recorder.flush()

    state.on_receive = on_receive
    state.on_flush = recorder.flush
    state.on_close = on_close
    state.processor = process
    refresh_policy()
    for item in state.inputs:
        on_receive(item)
