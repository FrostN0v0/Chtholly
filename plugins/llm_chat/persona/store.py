"""Conversation history and idle factual-profile maintenance."""

from datetime import datetime, timedelta

from sqlalchemy import delete, update
from entari_plugin_database import select, get_session

from ..models import Conversation, UserProfileFact
from ..memory.models import MemoryProvenance

FACT_IDLE_DAYS = 30
FACT_DAILY_DECAY = 0.01
FACT_CULL_THRESHOLD = 0.2




async def load_history(channel_id: str, limit: int) -> list[Conversation]:
    async with get_session() as session:
        rows = (
            (
                await session.execute(
                    select(Conversation)
                    .where(Conversation.channel_id == channel_id)
                    .order_by(Conversation.id.desc())
                    .limit(limit)
                )
            )
            .scalars()
            .all()
        )
        return list(reversed(rows))


async def append_message(channel_id: str, user_id: str, user_name: str, role: str, content: str) -> int:
    async with get_session() as session:
        message = Conversation(
            channel_id=channel_id,
            user_id=user_id,
            user_name=user_name,
            role=role,
            content=content,
        )
        session.add(message)
        await session.flush()
        message_id = message.id
        await session.commit()
        return message_id


async def delete_message(message_id: int | None) -> None:
    if message_id is None:
        return
    async with get_session() as session:
        await session.execute(delete(Conversation).where(Conversation.id == message_id))
        await session.commit()


async def nightly_decay() -> None:
    """Fade idle profile facts; re-mention reinforces them through the factual merge path."""
    async with get_session() as session:
        # Idle profile facts fade nightly and are culled once too weak to
        # matter; re-mention revives them through the merge reinforce path.
        idle_cutoff = datetime.utcnow() - timedelta(days=FACT_IDLE_DAYS)
        await session.execute(
            update(UserProfileFact)
            .where(UserProfileFact.updated_at < idle_cutoff)
            .values(confidence=UserProfileFact.confidence - FACT_DAILY_DECAY)
        )
        await session.execute(
            delete(MemoryProvenance).where(
                MemoryProvenance.record_kind == "profile",
                MemoryProvenance.record_id.in_(select(UserProfileFact.id).where(
                    UserProfileFact.updated_at < idle_cutoff,
                    UserProfileFact.confidence < FACT_CULL_THRESHOLD,
                )),
            )
        )
        await session.execute(
            delete(UserProfileFact).where(
                UserProfileFact.updated_at < idle_cutoff,
                UserProfileFact.confidence < FACT_CULL_THRESHOLD,
            )
        )
        await session.commit()
