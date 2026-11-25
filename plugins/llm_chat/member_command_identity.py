"""Verify the actual native command sender without accepting model/admin impersonation."""
from __future__ import annotations
from dataclasses import dataclass
from satori import ChannelType
from arclet.entari import Session, MessageCreatedEvent
from .identity import resolve_chat_identity
from .session_manager import scope_identity


@dataclass(frozen=True, slots=True)
class MemberCommandOwner:
    platform: str
    account_id: str
    unified_user_id: str
    platform_user_id: str

    def task_scope(self):
        return {"platform": self.platform, "account_id": self.account_id,
                "unified_user_id": self.unified_user_id, "platform_user_id": self.platform_user_id}


async def resolve_member_command_owner(session: Session) -> MemberCommandOwner | None:
    event = getattr(session, "event", None)
    if (not isinstance(event, MessageCreatedEvent) or getattr(event, "message", None) is None
            or getattr(event, "user", None) is None or getattr(event, "channel", None) is None):
        return None
    user, channel = getattr(session, "user", None), getattr(session, "channel", None)
    if (user is None or channel is None or channel.type not in (ChannelType.TEXT, ChannelType.DIRECT)
            or not str(getattr(channel, "id", "") or "").strip() or str(channel.id) != str(event.channel.id)
            or not str(getattr(user, "id", "") or "").strip()
            or str(user.id) != str(event.user.id)):
        return None
    scoped = scope_identity(session)
    if not scoped.platform.strip() or not scoped.account_id.strip():
        return None
    identity = await resolve_chat_identity(session)
    if not identity.user_id.strip():
        return None
    return MemberCommandOwner(scoped.platform, scoped.account_id, identity.user_id, str(user.id))
