"""tag_image LLM tool implementation."""

from __future__ import annotations

import time
import asyncio
from contextvars import Context
from dataclasses import dataclass
from collections.abc import Callable, Awaitable

from arclet.entari import Session
from arclet.letoderea import Subscriber
from arclet.entari.logger import log
from arclet.entari.plugin.model import PluginDispatcher

from ..config import LLMChatConfig
from ..core.types import JSONType
from ..meme_store import MemeImportError, MemeImportResult
from ..core.errors import summarize_exception
from ..agent_events import settle_background_tool_result
from ..image_inputs import ImageSnapshot, ImageInputError, current_image_inputs
from ._registration import register_tool
from ..agent_context import current_agent_access
from ..core.delivery import current_llm_chat_delivery
from ..core.tool_trace import record_tool_evidence, current_tool_execution_ref

MemeImporter = Callable[[LLMChatConfig, ImageSnapshot], Awaitable[MemeImportResult]]

_LOGGER = log.wrapper("[llm_chat.tag_image]")
_PENDING_COLLECTIONS: set[asyncio.Task[None]] = set()


@dataclass
class TagImageToolContext:
    """Mutable dependencies for generation-scoped meme collection."""

    config: LLMChatConfig
    import_snapshot: MemeImporter
    timeout_seconds: float = 15.0


def _result_message(result: MemeImportResult) -> str:
    if result.status == "created":
        return "Collected the selected image as a reusable meme."
    if result.status == "duplicate":
        return "The selected image is already in the meme collection."
    return "The existing meme now has searchable tags."


async def _update_background_audit(
    *,
    turn_id: int | None,
    execution_ref: str,
    status: str,
    effect: str,
    outcome: dict[str, object],
    started: float,
) -> None:
    if turn_id is None or not execution_ref:
        return
    try:
        updated = await settle_background_tool_result(
            turn_id,
            execution_ref,
            status=status,
            effect=effect,
            result=outcome,
            duration_ms=round((time.monotonic() - started) * 1000),
        )
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        _LOGGER.warning(f"background image collection audit failed: {summarize_exception(exc)}")
        return
    if not updated:
        _LOGGER.warning("background image collection finished before its audit event became available")


async def _settle_background_collection(
    import_task: asyncio.Task[MemeImportResult],
    *,
    turn_id: int | None,
    execution_ref: str,
    started: float,
) -> None:
    try:
        result = await import_task
    except asyncio.CancelledError:
        audit_task = asyncio.create_task(
            _update_background_audit(
                turn_id=turn_id,
                execution_ref=execution_ref,
                status="cancelled",
                effect="unknown",
                outcome={"error_code": "cancelled", "error": "Background image collection was cancelled"},
                started=started,
            )
        )
        try:
            await asyncio.shield(audit_task)
        except asyncio.CancelledError:
            await audit_task
        raise
    except Exception as exc:
        outcome: dict[str, object] = {
            "error_code": "execution_failed",
            "error": summarize_exception(exc),
        }
        status = "failed"
        effect = "none"
        _LOGGER.warning(f"background image collection failed: {summarize_exception(exc)}")
    else:
        outcome = {"status": result.status, "summary": _result_message(result)}
        status = "succeeded"
        effect = "confirmed"
        _LOGGER.info(f"background image collection completed: {result.status}")
    await _update_background_audit(
        turn_id=turn_id,
        execution_ref=execution_ref,
        status=status,
        effect=effect,
        outcome=outcome,
        started=started,
    )


def _continue_in_background(
    import_task: asyncio.Task[MemeImportResult],
    *,
    turn_id: int | None,
    execution_ref: str,
    started: float,
) -> None:
    task = Context().run(
        asyncio.create_task,
        _settle_background_collection(
            import_task,
            turn_id=turn_id,
            execution_ref=execution_ref,
            started=started,
        ),
        name=f"llm-chat-tag-image:{execution_ref or 'untracked'}",
    )
    _PENDING_COLLECTIONS.add(task)
    task.add_done_callback(_PENDING_COLLECTIONS.discard, context=Context())


async def cancel_pending_image_collections() -> None:
    """Cancel and drain detached imports before plugin unload or hot reload."""
    tasks = tuple(_PENDING_COLLECTIONS)
    for task in tasks:
        task.cancel()
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)
    _PENDING_COLLECTIONS.difference_update(tasks)


def register_tag_image(
    dispatcher: PluginDispatcher[JSONType],
    runtime: TagImageToolContext,
) -> Subscriber[JSONType]:
    """Register generation-scoped meme collection."""

    async def tag_image(session: Session, image_ref: str) -> JSONType:
        """Collect one authorized reusable meme, reaction image, or sticker by exact image_ref.

        Current direct/quoted images, acquired visible history and your own generated
        suitable memes can be collected. Work assets are not already in the collection.
        Never collect ordinary photos, chat screenshots, documents, QR/payment codes,
        identities, credentials, private/no-save images, web/persona/avatar/forward
        references or generated derivatives restricted by those sources. Pure host-
        autonomous work has no collection write permission. A pending result continues
        once in the background: do not retry or claim success before it settles.

        Args:
            image_ref: Exact current-generation authorized image reference.
        """

        if current_llm_chat_delivery() is None:
            raise MemeImportError("Image collection is unavailable outside an active llm_chat generation")
        access = current_agent_access()
        if access is not None and access.trigger_kind in {"autonomous", "reflection", "scheduled", "reminder"}:
            raise MemeImportError("Autonomous work has no user collection write permission")
        if not isinstance(image_ref, str) or not image_ref:
            raise MemeImportError("image_ref must identify an authorized image in this generation")

        inputs = current_image_inputs()
        if inputs is None:
            raise MemeImportError("Image collection requires current original image inputs")
        try:
            snapshot = await inputs.resolve(session, image_ref, purpose="collect")
        except ImageInputError as exc:
            raise MemeImportError(str(exc)) from exc

        async def run_import() -> MemeImportResult:
            return await runtime.import_snapshot(runtime.config, snapshot)

        started = time.monotonic()
        record_tool_evidence({"external_effect_attempted": True, "external_effect_kind": "meme_collection"})
        import_task = Context().run(
            asyncio.create_task,
            run_import(),
            name="llm-chat-tag-image-import",
        )
        try:
            result = await asyncio.wait_for(
                asyncio.shield(import_task),
                timeout=runtime.timeout_seconds,
            )
        except TimeoutError:
            access = current_agent_access()
            _continue_in_background(
                import_task,
                turn_id=access.turn_id if access is not None else None,
                execution_ref=current_tool_execution_ref(),
                started=started,
            )
            return {
                "status": "pending",
                "message": (
                    "Image collection continues in the background. Continue the reply without retrying tag_image "
                    "or claiming it was saved."
                ),
            }
        except asyncio.CancelledError:
            import_task.cancel()
            try:
                await import_task
            except asyncio.CancelledError:
                pass
            raise
        return _result_message(result)

    return register_tool(dispatcher, tag_image)
