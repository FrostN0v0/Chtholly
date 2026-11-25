"""A native tool that durably pauses genuine member-authorized work."""

from __future__ import annotations

import asyncio
from collections.abc import Callable

from arclet.entari import Text, Session, MessageChain
from arclet.letoderea import Subscriber
from arclet.entari.plugin.model import PluginDispatcher

from utils.turn_resolution_core import current_turn_resolution

from ..steering import SteerPending, current_steering, check_steer_boundary
from ._delivery import send_with_delivery
from ..questions import store
from ..core.types import JSONType
from ..image_inputs import current_image_inputs
from ._registration import register_tool
from ..agent_context import current_agent_access, current_agent_access_is_live
from ..core.delivery import DeliveryRejected, reserve_message, release_unstarted_message, require_llm_chat_delivery
from ..core.tool_trace import current_tool_trace
from ..image_resources import resources_for_task, resources_for_turn, bind_resources_to_task
from ..questions.delivery import settle, question_delivery_scope
from ..questions.checkpoint import build_checkpoint
from ..core.prose_linebreaks import prose_layout_error


def _question_text(text: str, options: list[str]) -> str:
    lines = [text]
    if options:
        lines.extend(f"{index}. {value}" for index, value in enumerate(options, 1))
    return "\n".join(lines)


def register_ask_tool(
    dispatcher: PluginDispatcher[JSONType],
    *,
    enabled: bool | Callable[[], bool] = True,
    expiry_hours: int | Callable[[], int] = 24,
) -> Subscriber[JSONType]:
    async def ask(
        session: Session, question: str, options: list[str] | None = None, allow_free_text: bool = True
    ) -> dict[str, JSONType]:
        """Ask the current real member for missing information, then pause this task.

        Send once through this tool, never send the question separately. The host binds the
        respondent; do not supply a user/permission/task identity. Options are short labels
        (up to eight); free text may accompany them. Waiting releases the model invocation.
        A genuine answer starts a fresh generation with durable results and resources; never
        replay completed tools or sends. No automatic answer or idle model polling occurs.
        """
        check_steer_boundary()
        if not (enabled() if callable(enabled) else enabled):
            raise DeliveryRejected("Questions are disabled")
        access = current_agent_access()
        resolution = current_turn_resolution()
        state = require_llm_chat_delivery()
        if access is None or not current_agent_access_is_live() or resolution is None or resolution.explicit:
            raise DeliveryRejected("ask requires an active unfinished native member generation")
        if access.trigger_kind not in {"message", "question_answer"} or not access.raw_user_text.strip():
            raise DeliveryRejected("ask requires current member input, not a scheduled or unknown trigger")
        if state.delivery_attempts > state.confirmed_deliveries:
            raise DeliveryRejected("Cannot ask after an unknown send; do not replay it")
        if not isinstance(question, str) or not question.strip() or len(question) > 2000:
            raise DeliveryRejected("question must contain 1–2000 characters")
        labels = options or []
        if (
            not isinstance(labels, list)
            or len(labels) > 8
            or any(not isinstance(item, str) or not item.strip() or len(item) > 200 for item in labels)
            or len({item.strip().casefold() for item in labels}) != len(labels)
        ):
            raise DeliveryRejected("options must be up to eight distinct nonempty labels of at most 200 characters")
        labels = [item.strip() for item in labels]
        if not isinstance(allow_free_text, bool) or (not allow_free_text and not labels):
            raise DeliveryRejected("A question needs options or free text")
        text = _question_text(question.strip(), labels)
        if error := prose_layout_error(text):
            raise DeliveryRejected(error)
        steering = current_steering()

        def seal_question() -> None:
            if steering is not None and not steering.seal():
                raise SteerPending("New input arrived before question delivery")

        # Reserve before checkpointing; a rejected layout/budget must not persist a send intent.
        reserve_message(text, media_count=0)
        trace = current_tool_trace()
        try:
            inputs = current_image_inputs()
            if inputs is not None:
                await inputs.bind_media_requirements(session)
            resources = await resources_for_turn(access.scope_id, access.user_id, access.turn_id)
            if access.task_ref:
                resources = [*resources, *await resources_for_task(access.scope_id, access.user_id, access.task_ref)]
            checkpoint = build_checkpoint(trace.events if trace is not None else (), resources)
            task, row, created = await store.create_intent(
                access=access,
                platform_user_id=str(session.user.id),
                text_value=question.strip(),
                options=labels,
                allow_free_text=allow_free_text,
                checkpoint=checkpoint,
                expiry_hours=expiry_hours() if callable(expiry_hours) else expiry_hours,
            )
            if not created:
                release_unstarted_message(state, text)
                if row.status == "open":
                    resolution.set(
                        "waiting_input", reason="A confirmed question is awaiting this member", source="runtime"
                    )
                else:
                    resolution.set(
                        "waiting_input_unknown",
                        reason="Question send was already attempted; never replay",
                        source="runtime",
                    )
                return {"question_ref": row.question_ref, "task_ref": task.task_ref, "status": row.status}
            await bind_resources_to_task(access.scope_id, access.user_id, access.turn_id, task.task_ref)
            if not await store.transition(row.question_ref, ("intent",), "sending"):
                raise DeliveryRejected("Question was invalidated before sending")
            with question_delivery_scope(row.question_ref) as delivery:
                try:
                    await send_with_delivery(
                        session, MessageChain(Text(text)), state, texts=[text], before_start=seal_question
                    )
                except BaseException as exc:
                    if not delivery.confirmed:
                        await settle(store.transition(row.question_ref, ("sending",), "unknown"))
                    resolution.set(
                        "waiting_input" if delivery.confirmed else "waiting_input_unknown",
                        reason="Question confirmed"
                        if delivery.confirmed
                        else "Question send outcome is unknown; never replay",
                        source="runtime",
                    )
                    if isinstance(exc, asyncio.CancelledError):
                        raise
                else:
                    if not delivery.confirmed:
                        await settle(store.transition(row.question_ref, ("sending",), "unknown"))
                    resolution.set(
                        "waiting_input" if delivery.confirmed else "waiting_input_unknown",
                        reason="Question confirmed"
                        if delivery.confirmed
                        else "Question has no durable native receipt; never replay",
                        source="runtime",
                    )
            return {
                "question_ref": row.question_ref,
                "task_ref": task.task_ref,
                "status": "waiting_input" if delivery.confirmed else "unknown",
                "confirmed": delivery.confirmed,
                "expires_at": row.expires_at.isoformat() + "Z",
            }
        except BaseException:
            if not state.delivery_attempts:
                release_unstarted_message(state, text)
            raise

    return register_tool(dispatcher, ask)
