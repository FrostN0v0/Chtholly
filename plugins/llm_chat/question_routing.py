"""Route verified answers without admitting them into unrelated foreground work."""

from __future__ import annotations

from arclet.entari import Session
from arclet.entari.logger import log
from arclet.letoderea.context import Contexts

from .config import LLMChatConfig
from .identity import resolve_chat_identity
from .companion import dialogue_store
from .channel_turns import steer_participant_turn
from .session_manager import scope_identity
from .companion.runtime import current_companion_service
from .questions.runtime import has_pending_for_input, question_resume_scope, associate_question_input

_LOGGER = log.wrapper("[llm_chat.questions]")
_CHECKED = "llm_chat_question_input_checked"


@steer_participant_turn
async def _run_answer(session: Session, ctx: Contexts) -> object:
    from .chat_handler import handle_chat_turn

    return await handle_chat_turn(session, ctx)


async def try_resume_question(
    session: Session,
    ctx: Contexts,
    *,
    config: LLMChatConfig,
    directed: bool,
    companion_only: bool,
) -> bool:
    """Call after the caller's native filters or explicit companion-mode admission."""
    if not config.ask_enabled or ctx.get(_CHECKED):
        return False
    user_id = str(getattr(getattr(session.event, "user", None), "id", "") or "")
    if not user_id or user_id == str(session.account.self_id):
        return False
    if not await has_pending_for_input(session):
        ctx[_CHECKED] = True
        return False
    enabled = await dialogue_store.resolve_scope(scope_identity(session))
    if (enabled is not None) != companion_only:
        return False
    ctx[_CHECKED] = True
    identity = await resolve_chat_identity(session)
    result = await associate_question_input(session, identity, eligible=True, directed=directed, config=config)
    if result.resume is None:
        return result.consumed
    resume = result.resume

    async def run() -> object:
        with question_resume_scope(resume):
            return await _run_answer(session, ctx)

    runtime = current_companion_service()
    try:
        if runtime is not None:
            await runtime.dialogues.run_isolated(resume.scope_id, run)
        else:
            await run()
    except Exception as exc:
        # The answer has already been claimed. Never fall through and execute it
        # again as an unrelated ordinary message after a continuation failure.
        _LOGGER.warning(f"Question continuation failed: {type(exc).__name__}")
    return True
