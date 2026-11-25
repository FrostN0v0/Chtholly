"""Route verified answers without admitting them into unrelated foreground work."""

from __future__ import annotations

from arclet.entari import Session
from arclet.entari.logger import log
from arclet.letoderea.context import Contexts

from .config import LLMChatConfig
from .identity import resolve_chat_identity
from .channel_turns import steer_participant_turn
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
) -> bool:
    """Claim only a verified answer before ordinary member admission."""
    if not config.chat.questions.enabled or ctx.get(_CHECKED):
        return False
    user_id = str(getattr(getattr(session.event, "user", None), "id", "") or "")
    if not user_id or user_id == str(session.account.self_id):
        return False
    from .agent_runtime import initialize_agent_store

    # Answers may route before ordinary member admission; they must join the
    # same completed startup cutover before reading or claiming pending work.
    await initialize_agent_store()
    if not await has_pending_for_input(session):
        ctx[_CHECKED] = True
        return False
    ctx[_CHECKED] = True
    identity = await resolve_chat_identity(session)
    result = await associate_question_input(session, identity, eligible=True, directed=directed, config=config)
    if result.resume is None:
        return result.consumed
    resume = result.resume

    try:
        with question_resume_scope(resume):
            await _run_answer(session, ctx)
    except Exception as exc:
        # The answer has already been claimed. Never fall through and execute it
        # again as an unrelated ordinary message after a continuation failure.
        _LOGGER.warning(f"Question continuation failed: {type(exc).__name__}")
    return True
