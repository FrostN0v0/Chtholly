"""Typed Launart boundary for channel-perception capabilities."""

from __future__ import annotations

from typing import Protocol, TypedDict, cast
from datetime import datetime
from collections.abc import Callable
from typing_extensions import NotRequired

from launart import Launart
from arclet.entari import Session


class ParticipantSnapshotLike(Protocol):
    person_id: int
    previous_person_ids: tuple[int, ...]
    public_ref: str
    platform_user_id: str
    display_name: str
    avatar_url: str
    avatar_hash: str
    avatar_description: str


class MentionedParticipant(TypedDict):
    """Model-visible identity for a member explicitly mentioned this turn."""

    display_name: str
    participant_ref: NotRequired[str]


class MessageImageState(TypedDict):
    native_message_id: str
    revision: int
    content: str
    image_count: int


class ChannelPerceptionLike(Protocol):
    async def resolve_current_participant(self, session: Session) -> ParticipantSnapshotLike: ...
    async def resolve_participant_by_platform_user(
        self,
        session: Session,
        platform_user_id: str,
    ) -> ParticipantSnapshotLike | None: ...

    async def refresh_participant(
        self,
        session: Session,
        public_ref: str,
    ) -> ParticipantSnapshotLike | None: ...

    async def recent_messages(
        self,
        session: Session,
        *,
        limit: int,
        before_cursor: str = "",
        before_message_id: str = "",
        participant_ref: str = "",
    ) -> tuple[list[dict[str, object]], str]: ...

    async def exact_message(self, session: Session, cursor: str) -> dict[str, object] | None: ...

    async def replied_message(self, session: Session) -> dict[str, object] | None: ...

    async def message_image_sources(self, session: Session, cursor: str) -> list[str]: ...

    async def message_image_state(
        self, platform: str, account_id: str, channel_id: str, cursor: str
    ) -> MessageImageState | None: ...

    async def message_file_target(self, session: Session, cursor: str) -> tuple[str, str] | None: ...


    async def find_participants(
        self,
        session: Session,
        query: str,
        *,
        limit: int,
    ) -> list[dict[str, object]]: ...

    async def update_avatar(
        self,
        session: Session,
        public_ref: str,
        *,
        expected_avatar_url: str,
        avatar_hash: str,
        avatar_description: str,
        observed_at: datetime,
    ) -> None: ...


PerceptionProvider = Callable[[], ChannelPerceptionLike]


def get_channel_perception() -> ChannelPerceptionLike:
    """Resolve the registered service without importing another plugin's internals."""

    return cast(
        ChannelPerceptionLike,
        Launart.current().get_component("channel_perception.service"),
    )
