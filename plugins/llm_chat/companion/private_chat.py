"""Real private inputs use member FIFO, never group participation scoring."""
from __future__ import annotations
from satori import ChannelType
from arclet.entari import Session, MessageCreatedEvent, metadata
from arclet.letoderea import BLOCK
from arclet.entari.plugin import PluginRole
from arclet.letoderea.context import Contexts
from arclet.entari.plugin.model import Plugin
from .. import chat_handler
from ..question_routing import try_resume_question
from ..participation_admission import resolve_member_admission

_owner = Plugin.current()
if _owner is not None and _owner.module.__name__ == __name__:
    metadata(name="llm_chat_private", description="本人真实私聊输入。", role=PluginRole.UTILITY)

    @_owner.dispatch(MessageCreatedEvent).register(priority=850)
    async def on_private_chat(session: Session, ctx: Contexts):
        if (session.channel.type != ChannelType.DIRECT or str(session.user.id) == str(session.account.self_id)
                or chat_handler._is_prefixed_command(session.elements.extract_plain_text())):
            return None
        from .runtime import current_companion_service
        runtime = current_companion_service()
        if runtime is not None:
            runtime.interrupt_input(session)
            await runtime.settle_input_fence(session)
        if await try_resume_question(session, ctx, config=chat_handler.config, directed=True):
            return BLOCK
        admission = await resolve_member_admission(session, directed=True, config=chat_handler.config)
        ctx["$llm_chat_member_admission"] = admission
        return await chat_handler.on_chat(session, ctx)
