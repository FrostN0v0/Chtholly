"""Route genuine private, addressed, follow-up, or explicitly matched group input."""
from __future__ import annotations

import asyncio

from satori import ChannelType
from arclet.entari import Session, MessageCreatedEvent
from arclet.letoderea import BLOCK
from arclet.entari.event.base import MessageDeletedEvent, MessageUpdatedEvent
from arclet.letoderea.context import Contexts
from arclet.entari.plugin.model import Plugin

from . import chat_handler
from .question_routing import try_resume_question
from .triggering import sender_marked_as_bot
from .channel_turns import watch_source_message, revoke_source_message
from .participation_admission import resolve_member_admission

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
    settings = chat_handler.config.participation.triggers
    if channel_type == ChannelType.TEXT and str(session.user.id) in settings.ignored_bot_ids:
        return None
    if chat_handler._is_prefixed_command(session.elements.extract_plain_text()):
        return None
    with watch_source_message(session) as source:
        try:
            with source.track_caller():
                extra_only = sender_marked_as_bot(session)
                directed = not extra_only and (channel_type == ChannelType.DIRECT or await chat_handler._addressed_to_me(
                    session, is_reply_me, is_notice_me,
                ))
                if source.revoked:
                    return BLOCK
                if not extra_only and await try_resume_question(session, ctx, config=chat_handler.config, directed=directed):
                    return BLOCK
                if source.revoked:
                    return BLOCK
                admission = await resolve_member_admission(
                    session, directed=directed, config=chat_handler.config, extra_only=extra_only,
                )
                if source.revoked:
                    return BLOCK
                if admission is not None:
                    ctx["$llm_chat_member_admission"] = admission
                    await chat_handler.on_chat(session, ctx)
                    return BLOCK
                return None
        except asyncio.CancelledError:
            if source.revoked:
                return BLOCK
            raise


@_owner.dispatch(MessageUpdatedEvent).register(priority=-2100)
async def close_edited_exchange(event: MessageUpdatedEvent) -> None:
    revoke_source_message(event)


@_owner.dispatch(MessageDeletedEvent).register(priority=-2100)
async def close_deleted_exchange(event: MessageDeletedEvent) -> None:
    revoke_source_message(event)
