"""Single group admission: member FIFO first, ambient owner only for bystanders."""

from __future__ import annotations

from satori import ChannelType
from arclet.entari import Session, MessageCreatedEvent, metadata
from arclet.letoderea import BLOCK
from arclet.entari.plugin import PluginRole
from arclet.entari.event.base import MessageDeletedEvent, MessageUpdatedEvent
from arclet.letoderea.context import Contexts
from arclet.entari.plugin.model import Plugin

from .. import chat_handler
from .runtime import current_companion_service
from ..question_routing import try_resume_question

_owner = Plugin.current()
if _owner is not None and _owner.module.__name__ == __name__:
    metadata(
        name="llm_chat_group_companion",
        description="群聊定向回应、连续对话与自由参与。",
        role=PluginRole.UTILITY,
    )


async def admit_group_message(
    session: Session,
    ctx: Contexts,
    is_reply_me: bool = False,
    is_notice_me: bool = False,
) -> bool:
    if session.channel.type != ChannelType.TEXT or str(session.user.id) == str(session.account.self_id):
        return False
    if chat_handler._is_prefixed_command(session.elements.extract_plain_text()):
        return False
    runtime = current_companion_service()
    if runtime is not None:
        runtime.interrupt_input(session)
        await runtime.settle_input_fence(session)
    directed = await chat_handler._addressed_to_me(session, is_reply_me, is_notice_me)
    if await try_resume_question(session, ctx, config=chat_handler.config, directed=directed):
        return True
    from ..participation_admission import resolve_member_admission

    admission = await resolve_member_admission(session, directed=directed, config=chat_handler.config)
    if admission is not None:
        ctx["$llm_chat_member_admission"] = admission
        await chat_handler.on_chat(session, ctx)
        return True
    return runtime is not None and await runtime.admit_dialogue(session, ctx, directed=False)


if _owner is not None and _owner.module.__name__ == __name__:

    @_owner.dispatch(MessageCreatedEvent).register(priority=850)
    async def on_group_dialogue(
        session: Session,
        ctx: Contexts,
        is_reply_me: bool = False,
        is_notice_me: bool = False,
    ):
        if await admit_group_message(session, ctx, is_reply_me, is_notice_me):
            return BLOCK
        return None

    @_owner.dispatch(MessageUpdatedEvent).register(priority=100)
    async def on_dialogue_update(
        session: Session, ctx: Contexts, is_reply_me: bool = False, is_notice_me: bool = False
    ) -> None:
        from ..participation_admission import revoke_member_exchange
        await revoke_member_exchange(session)
        runtime = current_companion_service()
        if runtime is None:
            return
        directed = session.channel.type == ChannelType.DIRECT or await chat_handler._addressed_to_me(
            session, is_reply_me, is_notice_me
        )
        await runtime.revise_dialogue(
            session,
            ctx,
            directed=directed,
            deleted=chat_handler._is_prefixed_command(session.elements.extract_plain_text()),
        )

    @_owner.dispatch(MessageDeletedEvent).register(priority=100)
    async def on_dialogue_delete(session: Session, ctx: Contexts) -> None:
        from ..participation_admission import revoke_member_exchange
        await revoke_member_exchange(session)
        runtime = current_companion_service()
        if runtime is not None:
            await runtime.revise_dialogue(session, ctx, deleted=True)
