"""Route real private or addressed member input; never initiate a conversation."""
from __future__ import annotations

from satori import ChannelType
from arclet.entari import Session, MessageCreatedEvent
from arclet.letoderea import BLOCK
from arclet.entari.event.base import MessageDeletedEvent, MessageUpdatedEvent
from arclet.letoderea.context import Contexts
from arclet.entari.plugin.model import Plugin

from . import chat_handler
from .question_routing import try_resume_question
from .participation_admission import revoke_member_exchange, resolve_member_admission

_owner = Plugin.current()


@_owner.dispatch(MessageCreatedEvent).register(priority=850)
async def on_member_message(
    session: Session, ctx: Contexts, is_reply_me: bool = False, is_notice_me: bool = False,
):
    channel_type = session.channel.type
    if channel_type not in (ChannelType.TEXT, ChannelType.DIRECT):
        return None
    if str(session.user.id) == str(session.account.self_id):
        return None
    if chat_handler._is_prefixed_command(session.elements.extract_plain_text()):
        return None
    directed = channel_type == ChannelType.DIRECT or await chat_handler._addressed_to_me(
        session, is_reply_me, is_notice_me,
    )
    if await try_resume_question(session, ctx, config=chat_handler.config, directed=directed):
        return BLOCK
    admission = await resolve_member_admission(session, directed=directed, config=chat_handler.config)
    if admission is not None:
        ctx["$llm_chat_member_admission"] = admission
        await chat_handler.on_chat(session, ctx)
        return BLOCK
    return None


@_owner.dispatch(MessageUpdatedEvent).register(priority=100)
async def close_edited_exchange(session: Session) -> None:
    await revoke_member_exchange(session)


@_owner.dispatch(MessageDeletedEvent).register(priority=100)
async def close_deleted_exchange(session: Session) -> None:
    await revoke_member_exchange(session)
