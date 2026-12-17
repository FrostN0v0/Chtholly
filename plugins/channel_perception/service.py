"""Launart service for non-blocking channel perception."""

from __future__ import annotations

import asyncio
from datetime import datetime

from launart import Launart, Service
from satori.model import Member, IterablePageResult
from arclet.entari import Session, ChannelType
from launart.status import Phase
from arclet.entari.logger import log

from utils.sqlite_errors import sqlite_error_label

from utils.channel_text import clean_text
from .core import collect_image_sources
from .config import ChannelPerceptionConfig
from .queries import (
    get_participant,
    find_participants,
    get_exact_message,
    get_recent_messages,
    get_replied_message,
    get_message_file_target,
    get_message_image_state,
    get_message_image_target,
)
from .schemas import (
    MessageView,
    FlushBarrier,
    MessageMutation,
    ParticipantView,
    PerceptionScope,
    MessageImageState,
    MessageObservation,
    ParticipantSnapshot,
    ParticipantObservation,
)
from .migration import initialize_message_store
from .message_store import MAX_PARTICIPANTS_PER_CHANNEL, store_observation
from .participant_store import (
    upsert_participant,
    update_avatar_observation,
    find_participant_by_platform_user,
)

_LOGGER = log.wrapper("[channel_perception]")
Observation = MessageObservation | MessageMutation | ParticipantObservation
MAX_QUEUE_SIZE = 10_000


def _guild_member_pages(session: Session) -> IterablePageResult[Member]:
    """Iterate every roster page through the adapter's original paginated API."""
    guild = getattr(session.event, "guild", None)
    if guild is None:
        raise RuntimeError("Member roster requires a guild event")
    list_members = session.account.protocol.guild_member_list
    # Entari 0.19.0 instruments every protocol method as a coroutine. Awaiting this
    # synchronous pager yields only its first page, and `async for` rejects it.
    return getattr(list_members, "__wrapped__", list_members)(guild.id)


def scope_from_session(session: Session) -> PerceptionScope:
    guild = getattr(session.event, "guild", None)
    return PerceptionScope(
        platform=session.account.platform,
        account_id=session.account.self_id,
        guild_id=clean_text(getattr(guild, "id", None)),
        channel_id=session.channel.id,
    )


def participant_from_session(session: Session, observed_at: datetime) -> ParticipantObservation:
    member = getattr(session.event, "member", None)
    user = session.user
    return ParticipantObservation(
        scope=scope_from_session(session),
        platform_user_id=clean_text(user.id),
        platform_nickname=clean_text(user.name),
        group_card=clean_text(member.nick if member else None),
        avatar_url=clean_text((member.avatar if member else None) or user.avatar),
        observed_at=observed_at,
    )


class ChannelPerceptionService(Service):
    id = "channel_perception.service"

    def __init__(self, config: ChannelPerceptionConfig) -> None:
        super().__init__()
        self.config = config
        self._queue: asyncio.Queue[Observation | FlushBarrier | None] = asyncio.Queue(
            maxsize=min(MAX_QUEUE_SIZE, max(1, int(config.queue_size)))
        )
        self._worker: asyncio.Task[None] | None = None
        self._dropped = 0

    @property
    def required(self) -> set[str]:
        return {"database/sqlalchemy"}

    @property
    def stages(self) -> set[Phase]:
        return {"preparing", "blocking", "cleanup"}

    def enqueue(self, observation: Observation) -> bool:
        try:
            self._queue.put_nowait(observation)
        except asyncio.QueueFull:
            self._dropped += 1
            if self._dropped == 1 or self._dropped % 100 == 0:
                _LOGGER.warning(f"observation queue full; dropped={self._dropped}")
            return False
        return True

    async def flush(self) -> None:
        worker = self._worker
        if worker is None or worker.done():
            return
        future = asyncio.get_running_loop().create_future()
        await self._queue.put(FlushBarrier(future))
        await asyncio.wait_for(future, timeout=10.0)

    async def _run_worker(self) -> None:
        while True:
            item = await self._queue.get()
            try:
                if item is None:
                    return
                if isinstance(item, FlushBarrier):
                    if not item.future.done():
                        item.future.set_result(None)
                    continue
                try:
                    await store_observation(item, self.config)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    _LOGGER.warning(f"observation persistence failed: {sqlite_error_label(exc)}")
            finally:
                self._queue.task_done()

    async def resolve_current_participant(self, session: Session) -> ParticipantSnapshot:
        return await upsert_participant(participant_from_session(session, datetime.utcnow()))

    async def resolve_participant_by_platform_user(
        self,
        session: Session,
        platform_user_id: str,
    ) -> ParticipantSnapshot | None:
        await self.flush()
        scope = scope_from_session(session)
        participant = await find_participant_by_platform_user(scope, platform_user_id)
        if participant is not None:
            return participant
        try:
            member = await session.guild_member_get(platform_user_id)
        except Exception:
            return None
        user = member.user
        if user is None:
            return None
        return await upsert_participant(
            ParticipantObservation(
                scope=scope,
                platform_user_id=clean_text(user.id),
                platform_nickname=clean_text(user.name),
                group_card=clean_text(member.nick),
                avatar_url=clean_text(member.avatar or user.avatar),
                observed_at=datetime.utcnow(),
            )
        )

    async def refresh_participant(self, session: Session, public_ref: str) -> ParticipantSnapshot | None:
        scope = scope_from_session(session)
        participant = await get_participant(scope, public_ref)
        if participant is None:
            return None
        try:
            member = await session.guild_member_get(participant.platform_user_id)
        except Exception:
            return participant
        user = member.user
        if user is None:
            return participant
        return await upsert_participant(
            ParticipantObservation(
                scope=scope,
                platform_user_id=clean_text(user.id),
                platform_nickname=clean_text(user.name),
                group_card=clean_text(member.nick),
                avatar_url=clean_text(member.avatar or user.avatar),
                observed_at=datetime.utcnow(),
            )
        )

    def _history_scope(self, session: Session) -> PerceptionScope:
        if getattr(session.channel, "type", None) == ChannelType.DIRECT:
            raise ValueError("Channel history is unavailable in private conversations")
        return scope_from_session(session)

    async def recent_messages(
        self,
        session: Session,
        *,
        limit: int,
        before_cursor: str = "",
        before_message_id: str = "",
        participant_ref: str = "",
    ) -> tuple[list[MessageView], str]:
        await self.flush()
        return await get_recent_messages(
            self._history_scope(session),
            limit=limit,
            before_cursor=before_cursor,
            before_message_id=before_message_id,
            participant_ref=participant_ref,
            config=self.config,
        )

    async def exact_message(self, session: Session, cursor: str) -> MessageView | None:
        await self.flush()
        return await get_exact_message(self._history_scope(session), cursor, config=self.config)

    async def replied_message(self, session: Session) -> MessageView | None:
        """Bind only the current native quote, never a model-supplied identifier."""
        scope = self._history_scope(session)
        quote = session.quote
        if quote is None or not quote.id:
            return None
        await self.flush()
        return await get_replied_message(scope, quote.id, config=self.config)

    async def message_file_target(self, session: Session, cursor: str) -> tuple[str, str] | None:
        await self.flush()
        return await get_message_file_target(self._history_scope(session), cursor, config=self.config)

    async def message_image_state(
        self, platform: str, account_id: str, channel_id: str, cursor: str
    ) -> MessageImageState | None:
        await self.flush()
        return await get_message_image_state(
            PerceptionScope(platform, account_id, "", channel_id), cursor, config=self.config,
        )

    async def message_image_sources(self, session: Session, cursor: str) -> list[str]:
        await self.flush()
        target = await get_message_image_target(self._history_scope(session), cursor, config=self.config)
        if target is None:
            return []
        message_id, image_count = target
        if image_count == 0:
            return []
        message = await session.message_get(message_id)
        return collect_image_sources(message.message)[:image_count]


    async def _refresh_matching_participants(
        self,
        session: Session,
        query: str,
        *,
        limit: int,
    ) -> None:
        normalized_query = query.strip().casefold()
        if not normalized_query:
            return
        scope = scope_from_session(session)
        observed_at = datetime.utcnow()
        matched = 0
        async for member in _guild_member_pages(session):
            user = member.user
            if user is None:
                continue
            platform_user_id = clean_text(user.id)
            platform_nickname = clean_text(user.name)
            group_card = clean_text(member.nick)
            names = (platform_user_id, platform_nickname, group_card)
            if not platform_user_id or not any(normalized_query in name.casefold() for name in names if name):
                continue
            await upsert_participant(
                ParticipantObservation(
                    scope=scope,
                    platform_user_id=platform_user_id,
                    platform_nickname=platform_nickname,
                    group_card=group_card,
                    avatar_url=clean_text(member.avatar or user.avatar),
                    observed_at=observed_at,
                )
            )
            matched += 1
            if matched >= limit:
                break

    async def find_participants(
        self,
        session: Session,
        query: str,
        *,
        limit: int,
    ) -> list[ParticipantView]:
        await self.flush()
        retained = min(MAX_PARTICIPANTS_PER_CHANNEL, max(1, int(self.config.max_participants_per_channel)))
        bounded_limit = min(retained, max(1, limit))
        scope = scope_from_session(session)
        rows = await find_participants(scope, query, limit=bounded_limit, config=self.config)
        if not query.strip() or len(rows) >= bounded_limit:
            return rows
        try:
            await self._refresh_matching_participants(session, query, limit=bounded_limit)
        except Exception:
            fallback = await find_participants(scope, query, limit=bounded_limit, config=self.config)
            if fallback:
                return fallback
            raise
        return await find_participants(scope, query, limit=bounded_limit, config=self.config)

    async def update_avatar(
        self,
        session: Session,
        public_ref: str,
        *,
        expected_avatar_url: str,
        avatar_hash: str,
        avatar_description: str,
        observed_at: datetime,
    ) -> None:
        await update_avatar_observation(
            scope_from_session(session),
            public_ref,
            expected_avatar_url=expected_avatar_url,
            avatar_hash=avatar_hash,
            avatar_description=avatar_description,
            observed_at=observed_at,
        )

    async def launch(self, manager: Launart):
        async with self.stage("preparing"):
            await initialize_message_store()
            self._worker = asyncio.create_task(self._run_worker(), name="channel-perception-writer")
        async with self.stage("blocking"):
            await manager.status.wait_for_sigexit()
        async with self.stage("cleanup"):
            try:
                await self.flush()
            except Exception as exc:
                _LOGGER.warning(f"observation flush failed during cleanup: {type(exc).__name__}")
            worker, self._worker = self._worker, None
            if worker is not None and not worker.done():
                await self._queue.put(None)
                try:
                    await asyncio.wait_for(worker, timeout=5.0)
                except TimeoutError:
                    worker.cancel()
                    await asyncio.gather(worker, return_exceptions=True)
