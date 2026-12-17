"""Channel-perception identity and message-lifecycle regression tests."""

from __future__ import annotations

import sys
from types import ModuleType, SimpleNamespace
from typing import cast
import asyncio
from pathlib import Path
from datetime import datetime, timedelta
from importlib import import_module
from unittest.mock import AsyncMock
from importlib.machinery import ModuleSpec

import pytest
from satori import User, Event, Guild, Login, Channel, EventType, ChannelType
from sqlalchemy import select
from satori.model import MessageObject
from arclet.entari import At, Text, Image, Quote, Session, MessageChain
from satori.client import Account, ApiInfo
from arclet.entari.config import EntariConfig
from arclet.entari.session import EntariProtocol
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from arclet.entari.event.base import MessageCreatedEvent

import plugins as plugins_package
from utils.channel_text import display_name, is_prefixed_command

_ROOT = Path(__file__).resolve().parents[1]
if not hasattr(EntariConfig, "instance"):
    EntariConfig.instance = EntariConfig.load(_ROOT / "entari.full.example.yml")

from entari_plugin_database import Base

_PACKAGE_NAME = "plugins.channel_perception"
_PACKAGE_DIR = _ROOT / "plugins" / "channel_perception"
_previous_package = sys.modules.get(_PACKAGE_NAME)
_previous_attribute = getattr(plugins_package, "channel_perception", None)
_test_package = ModuleType(_PACKAGE_NAME)
_test_package.__package__ = _PACKAGE_NAME
_test_package.__path__ = [str(_PACKAGE_DIR)]  # type: ignore[attr-defined]
_test_package.__spec__ = ModuleSpec(_PACKAGE_NAME, loader=None, is_package=True)
if _test_package.__spec__.submodule_search_locations is not None:
    _test_package.__spec__.submodule_search_locations.append(str(_PACKAGE_DIR))
sys.modules[_PACKAGE_NAME] = _test_package
setattr(plugins_package, "channel_perception", _test_package)

core_module = import_module(f"{_PACKAGE_NAME}.core")
models_module = import_module(f"{_PACKAGE_NAME}.models")
config_module = import_module(f"{_PACKAGE_NAME}.config")
schemas_module = import_module(f"{_PACKAGE_NAME}.schemas")
queries_module = import_module(f"{_PACKAGE_NAME}.queries")
message_store_module = import_module(f"{_PACKAGE_NAME}.message_store")
participant_store_module = import_module(f"{_PACKAGE_NAME}.participant_store")
service_module = import_module(f"{_PACKAGE_NAME}.service")

for module_name in [name for name in sys.modules if name == _PACKAGE_NAME or name.startswith(f"{_PACKAGE_NAME}.")]:
    sys.modules.pop(module_name, None)
if _previous_package is not None:
    sys.modules[_PACKAGE_NAME] = _previous_package
if _previous_attribute is None:
    delattr(plugins_package, "channel_perception")
else:
    setattr(plugins_package, "channel_perception", _previous_attribute)

AmbientMessage = models_module.AmbientMessage
ChannelParticipant = models_module.ChannelParticipant
ChannelPerceptionConfig = config_module.ChannelPerceptionConfig
MessageMutation = schemas_module.MessageMutation
MessageObservation = schemas_module.MessageObservation
PerceptionScope = schemas_module.PerceptionScope
ParticipantObservation = schemas_module.ParticipantObservation
NormalizedMessage = core_module.NormalizedMessage


@pytest.fixture
async def perception_store(monkeypatch: pytest.MonkeyPatch):
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    session_factory = async_sessionmaker(engine, expire_on_commit=False)
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)

    identity_id = {"value": 10}

    async def fake_get_user(_platform: str, _user: object) -> SimpleNamespace:
        return SimpleNamespace(id=identity_id["value"])

    monkeypatch.setattr(participant_store_module, "_UPSERT_LOCK", None)
    monkeypatch.setattr(participant_store_module, "get_session", session_factory)
    monkeypatch.setattr(participant_store_module, "get_user", fake_get_user)
    monkeypatch.setattr(message_store_module, "get_session", session_factory)
    monkeypatch.setattr(queries_module, "get_session", session_factory)
    try:
        yield SimpleNamespace(
            engine=engine,
            session_factory=session_factory,
            identity_id=identity_id,
        )
    finally:
        await engine.dispose()


def _scope(*, platform: str = "onebot", account_id: str = "bot-1", channel_id: str = "group-1"):
    return PerceptionScope(
        platform=platform,
        account_id=account_id,
        guild_id=channel_id,
        channel_id=channel_id,
    )


def _participant(
    scope,
    *,
    card: str,
    nickname: str = "Alice",
    avatar_url: str = "https://q.qlogo.cn/example",
    user_id: str = "user-1",
    observed_at: datetime,
):
    return ParticipantObservation(
        scope=scope,
        platform_user_id=user_id,
        platform_nickname=nickname,
        group_card=card,
        avatar_url=avatar_url,
        observed_at=observed_at,
    )


def _message(content: str, *, reply_to: str = ""):
    return NormalizedMessage(
        content=content,
        reply_to_message_id=reply_to,
        image_count=0,
    )


def test_normalize_message_preserves_safe_structure_and_bounds() -> None:
    chain = MessageChain(
        [
            Text("  hello   there  "),
            At(id="user-2"),
            Image(src="https://example.com/image.png"),
            Quote(id="message-0", content=[Text("quoted secret")]),
        ]
    )

    normalized = core_module.normalize_message(chain, max_chars=24)

    assert normalized.content == "hello there @member [..."
    assert normalized.reply_to_message_id == "message-0"
    assert normalized.image_count == 1
    assert "https://" not in normalized.content
    assert "quoted secret" not in normalized.content
    assert core_module.collect_image_sources(chain) == ["https://example.com/image.png"]
    assert display_name("Group Card", "Nickname", "fallback") == "Group Card"
    assert is_prefixed_command("  /help", ["/"], "Chtholly") is True
    assert is_prefixed_command("@Chtholly, hello", [], "Chtholly") is True


@pytest.mark.parametrize(
    ("platform", "sticker"),
    [
        ("onebot", '<onebot:mface url="https://example.com/sticker.gif"/>'),
        (
            "milky",
            '<qq:sticker src="https://example.com/sticker.gif"><img src="https://example.com/sticker.gif"/></qq:sticker>',
        ),
    ],
)
@pytest.mark.asyncio
async def test_message_image_sources_are_resolved_on_demand_within_current_scope(perception_store, platform, sticker):
    scope = _scope(platform=platform)
    observed_at = datetime.utcnow() - timedelta(hours=1)
    config = ChannelPerceptionConfig(retention_days=7, max_messages_per_channel=20)
    live = MessageObject(
        "image-message",
        '<img src="https://example.com/direct.png"/>' + sticker
        + '<quote id="quoted"><img src="https://example.com/quoted.png"/></quote>',
    ).message
    await message_store_module.store_observation(
        MessageObservation(
            kind="message",
            participant=_participant(scope, card="Alice", observed_at=observed_at),
            message_id="image-message",
            message=core_module.normalize_message(live, max_chars=100),
            display_name="Alice",
            directed_to_bot=False,
            is_command=False,
            is_bot=False,
            observed_at=observed_at,
        ),
        config,
    )
    messages, _ = await queries_module.get_recent_messages(scope, limit=5)
    assert messages[0]["image_count"] == 2
    assert messages[0]["content"] == "[Image] [Image] [Reply]"

    message_get = AsyncMock(return_value=SimpleNamespace(message=live))
    session = cast(
        Session,
        SimpleNamespace(
            account=SimpleNamespace(platform=platform, self_id="bot-1"),
            guild=SimpleNamespace(id="group-1"),
            event=SimpleNamespace(guild=SimpleNamespace(id="group-1")),
            channel=SimpleNamespace(id="group-1"),
            message_get=message_get,
        ),
    )
    service = service_module.ChannelPerceptionService(config)

    sources = await service.message_image_sources(session, messages[0]["cursor"])

    assert sources == ["https://example.com/direct.png", "https://example.com/sticker.gif"]
    message_get.assert_awaited_once_with("image-message")

    other_session = cast(
        Session,
        SimpleNamespace(
            account=SimpleNamespace(platform=platform, self_id="bot-2"),
            guild=SimpleNamespace(id="group-1"),
            event=SimpleNamespace(guild=SimpleNamespace(id="group-1")),
            channel=SimpleNamespace(id="group-1"),
            message_get=AsyncMock(),
        ),
    )
    assert await service.message_image_sources(other_session, messages[0]["cursor"]) == []


@pytest.mark.asyncio
async def test_identity_name_change_and_message_lifecycle_are_consistent(perception_store) -> None:
    scope = _scope()
    started = datetime.utcnow() - timedelta(hours=1)
    config = ChannelPerceptionConfig(retention_days=7, max_messages_per_channel=20)

    await message_store_module.store_observation(
        MessageObservation(
            kind="message",
            participant=_participant(scope, card="First Card", observed_at=started),
            message_id="message-1",
            message=_message("first text"),
            display_name="First Card",
            directed_to_bot=False,
            is_command=False,
            is_bot=False,
            observed_at=started,
        ),
        config,
    )
    first = await participant_store_module.find_participant_by_platform_user(scope, "user-1")
    assert first is not None

    perception_store.identity_id["value"] = 20
    changed_at = started + timedelta(minutes=1)
    await message_store_module.store_observation(
        MessageObservation(
            kind="message_update",
            participant=_participant(scope, card="Second Card", observed_at=changed_at),
            message_id="message-1",
            message=_message("edited text"),
            display_name="Second Card",
            directed_to_bot=False,
            is_command=False,
            is_bot=False,
            observed_at=changed_at,
        ),
        config,
    )
    second = await participant_store_module.find_participant_by_platform_user(scope, "user-1")
    assert second is not None
    assert second.public_ref == first.public_ref
    assert second.person_id == 20
    assert second.previous_person_ids == (10,)
    assert second.previous_names == ("First Card",)
    assert second.display_name == "Second Card"

    await message_store_module.store_observation(
        MessageMutation(
            kind="message_delete",
            scope=scope,
            message_id="message-1",
            message=None,
            observed_at=started + timedelta(minutes=2),
        ),
        config,
    )
    await message_store_module.store_observation(
        MessageObservation(
            kind="message",
            participant=_participant(scope, card="Second Card", observed_at=started + timedelta(minutes=3)),
            message_id="message-2",
            message=_message("current topic"),
            display_name="Second Card",
            directed_to_bot=False,
            is_command=False,
            is_bot=False,
            observed_at=started + timedelta(minutes=3),
        ),
        config,
    )

    messages, next_cursor = await queries_module.get_recent_messages(scope, limit=20)
    old_name_matches = await queries_module.find_participants(scope, "First Card", limit=5)

    assert next_cursor == ""
    assert [message["content"] for message in messages] == ["current topic"]
    assert old_name_matches == [
        {
            "participant_ref": first.public_ref,
            "display_name": "Second Card",
            "platform_nickname": "Alice",
            "group_card": "Second Card",
            "last_seen_at": (started + timedelta(minutes=3)).isoformat(timespec="seconds") + "Z",
            "avatar_available": True,
        }
    ]

    async with perception_store.session_factory() as session:
        deleted = (
            await session.execute(select(AmbientMessage).where(AmbientMessage.message_id == "message-1"))
        ).scalar_one()
        assert deleted.content == ""
        assert deleted.deleted_at == started + timedelta(minutes=2)


@pytest.mark.asyncio
async def test_participant_identity_uses_group_card_when_platform_nickname_is_missing(
    perception_store, monkeypatch: pytest.MonkeyPatch
) -> None:
    captured_names: list[str | None] = []

    async def capture_get_user(_platform: str, platform_user: object) -> SimpleNamespace:
        name = getattr(platform_user, "name", None)
        captured_names.append(name if isinstance(name, str) else None)
        return SimpleNamespace(id=perception_store.identity_id["value"])

    monkeypatch.setattr(participant_store_module, "get_user", capture_get_user)
    participant = await participant_store_module.upsert_participant(
        _participant(
            _scope(),
            card="Group Card",
            nickname="",
            observed_at=datetime.utcnow() - timedelta(minutes=30),
        )
    )

    assert captured_names == ["Group Card"]
    assert participant.display_name == "Group Card"


def _roster_session(account: Account) -> Session:
    event = MessageCreatedEvent(
        account,
        Event(
            EventType.MESSAGE_CREATED,
            datetime.utcnow(),
            account.self_info,
            channel=Channel("group-1", ChannelType.TEXT),
            guild=Guild("group-1"),
            user=User("user-1", name="Requester"),
            message=MessageObject("roster-request", "Who is Alice?"),
        ),
    )
    return Session(account, event)


@pytest.mark.asyncio
async def test_participant_search_reads_every_roster_page_through_entari_protocol(perception_store) -> None:
    account = Account(Login(platform="onebot", user=User("bot-1", name="Bot")), ApiInfo(), [], EntariProtocol)
    pages = {
        None: {"data": [{"user": {"id": "user-3", "name": "Bob"}, "nick": "Group Bob"}], "next": "page-2"},
        "page-2": {
            "data": [
                {
                    "user": {"id": "user-2", "name": "Alice", "avatar": "https://example.com/alice.png"},
                    "nick": "Group Alice",
                    "avatar": "https://example.com/alice.png",
                }
            ],
            "next": None,
        },
    }
    requested: list[str | None] = []

    async def call_api(action: object, params: dict | None = None, *_args: object, **_kwargs: object) -> dict:
        token = (params or {}).get("next")
        requested.append(token)
        return pages[token]

    account.protocol.call_api = call_api  # type: ignore[method-assign]
    service = service_module.ChannelPerceptionService(ChannelPerceptionConfig())
    try:
        participants = await service.find_participants(_roster_session(account), "Alice", limit=5)
    finally:
        await account.protocol.session.close()

    assert requested == [None, "page-2"]
    assert participants == [
        {
            "participant_ref": participants[0]["participant_ref"],
            "display_name": "Group Alice",
            "platform_nickname": "Alice",
            "group_card": "Group Alice",
            "last_seen_at": participants[0]["last_seen_at"],
            "avatar_available": True,
        }
    ]


@pytest.mark.asyncio
async def test_platform_user_resolution_hydrates_and_reuses_current_channel_participant(
    perception_store,
) -> None:
    class DirectMemberSession:
        account = SimpleNamespace(platform="onebot", self_id="bot-1")
        guild = SimpleNamespace(id="group-1")
        event = SimpleNamespace(guild=SimpleNamespace(id="group-1"))
        channel = SimpleNamespace(id="group-1")

        def __init__(self) -> None:
            self.member_get_calls: list[str] = []

        async def guild_member_get(self, user_id: str) -> SimpleNamespace:
            self.member_get_calls.append(user_id)
            return SimpleNamespace(
                user=SimpleNamespace(
                    id=user_id,
                    name="Huangdoufen",
                    avatar="https://example.com/huangdoufen.png",
                ),
                nick="Huangdoufen Card",
                avatar="https://example.com/huangdoufen.png",
            )

    session = DirectMemberSession()
    service = service_module.ChannelPerceptionService(ChannelPerceptionConfig())

    first = await service.resolve_participant_by_platform_user(cast(Session, session), "user-2")
    second = await service.resolve_participant_by_platform_user(cast(Session, session), "user-2")

    assert first is not None
    assert second is not None
    assert first.platform_user_id == "user-2"
    assert first.display_name == "Huangdoufen Card"
    assert second.public_ref == first.public_ref
    assert session.member_get_calls == ["user-2"]


@pytest.mark.asyncio
async def test_participant_search_does_not_turn_unsupported_roster_into_false_absence(perception_store) -> None:
    account = Account(Login(platform="qq", user=User("bot-1", name="Bot")), ApiInfo(), [], EntariProtocol)

    async def call_api(*_args: object, **_kwargs: object) -> dict:
        raise RuntimeError("member roster unsupported")

    account.protocol.call_api = call_api  # type: ignore[method-assign]
    service = service_module.ChannelPerceptionService(ChannelPerceptionConfig())
    try:
        with pytest.raises(RuntimeError, match="member roster unsupported"):
            await service.find_participants(_roster_session(account), "Alice", limit=5)
    finally:
        await account.protocol.session.close()


@pytest.mark.asyncio
async def test_concurrent_participant_upserts_are_idempotent(perception_store) -> None:
    scope = _scope()
    observed_at = datetime.utcnow() - timedelta(minutes=30)
    observation = _participant(scope, card="Concurrent", observed_at=observed_at)

    first, second = await asyncio.gather(
        participant_store_module.upsert_participant(observation),
        participant_store_module.upsert_participant(observation),
    )

    async with perception_store.session_factory() as session:
        rows = list((await session.execute(select(ChannelParticipant))).scalars().all())

    assert first.public_ref == second.public_ref
    assert len(rows) == 1


@pytest.mark.asyncio
async def test_avatar_cache_update_requires_current_url(perception_store) -> None:
    scope = _scope()
    started = datetime.utcnow() - timedelta(minutes=30)
    first_url = "https://example.com/old.png"
    current_url = "https://example.com/current.png"
    participant = await participant_store_module.upsert_participant(
        _participant(scope, card="", nickname="", avatar_url=first_url, observed_at=started)
    )
    await participant_store_module.upsert_participant(
        _participant(
            scope,
            card="",
            nickname="",
            avatar_url=current_url,
            observed_at=started + timedelta(minutes=1),
        )
    )
    assert participant.display_name == "member"

    await participant_store_module.update_avatar_observation(
        scope,
        participant.public_ref,
        expected_avatar_url=first_url,
        avatar_hash="stale",
        avatar_description="stale description",
        observed_at=started + timedelta(minutes=2),
    )
    stale = await participant_store_module.find_participant_by_platform_user(scope, "user-1")
    assert stale is not None
    assert stale.avatar_url == current_url
    assert stale.avatar_description == ""

    await participant_store_module.update_avatar_observation(
        scope,
        participant.public_ref,
        expected_avatar_url=current_url,
        avatar_hash="current",
        avatar_description="current description",
        observed_at=started + timedelta(minutes=3),
    )
    current = await participant_store_module.find_participant_by_platform_user(scope, "user-1")
    assert current is not None
    assert current.avatar_description == "current description"


@pytest.mark.asyncio
async def test_scope_isolation_and_retention_limit(perception_store) -> None:
    started = datetime.utcnow() - timedelta(minutes=30)
    primary = _scope(account_id="bot-1")
    other_account = _scope(account_id="bot-2")
    config = ChannelPerceptionConfig(retention_days=7, max_messages_per_channel=2)

    for index in range(3):
        observed_at = started + timedelta(minutes=index)
        await message_store_module.store_observation(
            MessageObservation(
                kind="message",
                participant=_participant(primary, card="Primary", observed_at=observed_at),
                message_id=f"primary-{index}",
                message=_message(f"primary text {index}"),
                display_name="Primary",
                directed_to_bot=False,
                is_command=False,
                is_bot=False,
                observed_at=observed_at,
            ),
            config,
        )
    await message_store_module.store_observation(
        MessageObservation(
            kind="message",
            participant=_participant(other_account, card="Other", observed_at=started),
            message_id="other-0",
            message=_message("other account text"),
            display_name="Other",
            directed_to_bot=False,
            is_command=False,
            is_bot=False,
            observed_at=started,
        ),
        config,
    )

    primary_messages, _ = await queries_module.get_recent_messages(primary, limit=20)
    other_messages, _ = await queries_module.get_recent_messages(other_account, limit=20)

    assert [message["content"] for message in primary_messages] == ["primary text 1", "primary text 2"]
    assert [message["content"] for message in other_messages] == ["other account text"]


@pytest.mark.asyncio
async def test_recent_messages_anchor_by_message_id_is_scoped_and_readable(perception_store) -> None:
    scope = _scope()
    foreign_scope = _scope(account_id="bot-2")
    foreign_platform_scope = PerceptionScope(
        platform="discord",
        account_id="bot-1",
        guild_id="group-1",
        channel_id="group-1",
    )
    foreign_channel_scope = _scope(channel_id="group-2")
    started = datetime.utcnow()
    store_config = ChannelPerceptionConfig(retention_days=7, max_messages_per_channel=20)
    read_config = ChannelPerceptionConfig(retention_days=7, max_messages_per_channel=6)

    async def record(
        message_scope,
        message_id: str,
        content: str,
        observed_at: datetime,
        *,
        directed_to_bot: bool = False,
        is_command: bool = False,
        is_bot: bool = False,
    ) -> None:
        await message_store_module.store_observation(
            MessageObservation(
                kind="message",
                participant=_participant(message_scope, card="History", observed_at=observed_at),
                message_id=message_id,
                message=_message(content),
                display_name="bot" if is_bot else "History",
                directed_to_bot=directed_to_bot,
                is_command=is_command,
                is_bot=is_bot,
                observed_at=observed_at,
            ),
            store_config,
        )

    await record(scope, "retention-old", "retention old", started - timedelta(hours=2))
    await record(scope, "expired", "expired", started - timedelta(days=8))
    await record(scope, "addressed", "addressed context", started - timedelta(minutes=90), directed_to_bot=True)
    await record(scope, "bot", "bot context", started - timedelta(minutes=80), is_bot=True)
    await record(scope, "deleted", "deleted context", started - timedelta(minutes=70))
    await message_store_module.store_observation(
        MessageMutation(
            kind="message_delete",
            scope=scope,
            message_id="deleted",
            message=None,
            observed_at=started - timedelta(minutes=69),
        ),
        store_config,
    )
    await record(scope, "command", "command context", started - timedelta(minutes=60), is_command=True)
    await record(scope, "current", "current turn", started - timedelta(minutes=1))
    await record(scope, "later", "later turn", started)
    await record(foreign_scope, "foreign-anchor", "foreign context", started - timedelta(minutes=50))
    await record(foreign_platform_scope, "foreign-platform-anchor", "foreign platform context", started)
    await record(foreign_channel_scope, "foreign-channel-anchor", "foreign channel context", started)

    anchored, next_cursor = await queries_module.get_recent_messages(
        scope,
        limit=2,
        before_message_id="current",
        config=read_config,
    )
    assert [message["content"] for message in anchored] == ["addressed context", "bot context"]
    assert next_cursor == ""
    latest_prior, page_cursor = await queries_module.get_recent_messages(
        scope,
        limit=1,
        before_message_id="current",
        config=read_config,
    )
    assert [message["content"] for message in latest_prior] == ["bot context"]
    assert page_cursor
    older_prior, _ = await queries_module.get_recent_messages(
        scope,
        limit=1,
        before_cursor=page_cursor,
        before_message_id="current",
        config=read_config,
    )
    assert [message["content"] for message in older_prior] == ["addressed context"]

    deleted_anchor, _ = await queries_module.get_recent_messages(
        scope,
        limit=10,
        before_message_id="deleted",
        config=read_config,
    )
    command_anchor, _ = await queries_module.get_recent_messages(
        scope,
        limit=10,
        before_message_id="command",
        config=read_config,
    )
    assert [message["content"] for message in deleted_anchor] == ["addressed context", "bot context"]
    assert [message["content"] for message in command_anchor] == ["addressed context", "bot context"]

    session = cast(
        Session,
        SimpleNamespace(
            account=SimpleNamespace(platform="onebot", self_id="bot-1"),
            guild=SimpleNamespace(id="group-1"),
            event=SimpleNamespace(guild=SimpleNamespace(id="group-1")),
            channel=SimpleNamespace(id="group-1"),
        ),
    )
    service = service_module.ChannelPerceptionService(read_config)
    service_page, _ = await service.recent_messages(session, limit=2, before_message_id="current")
    assert [message["content"] for message in service_page] == ["addressed context", "bot context"]

    with pytest.raises(ValueError, match="Unknown message anchor"):
        await queries_module.get_recent_messages(scope, limit=2, before_message_id="missing", config=read_config)
    for foreign_anchor in ("foreign-anchor", "foreign-platform-anchor", "foreign-channel-anchor"):
        with pytest.raises(ValueError, match="Unknown message anchor"):
            await queries_module.get_recent_messages(
                scope,
                limit=2,
                before_message_id=foreign_anchor,
                config=read_config,
            )
    retention_page, _ = await queries_module.get_recent_messages(
        scope,
        limit=2,
        before_message_id="retention-old",
        config=read_config,
    )
    assert retention_page == []
    with pytest.raises(ValueError, match="Unknown message anchor"):
        await queries_module.get_recent_messages(scope, limit=2, before_message_id="expired", config=read_config)


@pytest.mark.asyncio
async def test_participant_retention_is_bounded(perception_store) -> None:
    scope = _scope()
    started = datetime.utcnow() - timedelta(minutes=30)
    config = ChannelPerceptionConfig(
        participant_retention_days=1,
        max_participants_per_channel=2,
        retention_days=1,
    )

    await message_store_module.store_observation(
        _participant(
            scope,
            card="Old",
            user_id="user-old",
            observed_at=started - timedelta(days=2),
        ),
        config,
    )
    for index in range(3):
        await message_store_module.store_observation(
            _participant(
                scope,
                card=f"Member {index}",
                user_id=f"user-{index}",
                observed_at=started + timedelta(minutes=index),
            ),
            config,
        )

    async with perception_store.session_factory() as session:
        rows = (
            (
                await session.execute(
                    select(ChannelParticipant)
                    .where(
                        ChannelParticipant.platform == scope.platform,
                        ChannelParticipant.account_id == scope.account_id,
                        ChannelParticipant.channel_id == scope.channel_id,
                    )
                    .order_by(ChannelParticipant.last_seen_at)
                )
            )
            .scalars()
            .all()
        )

    assert [row.platform_user_id for row in rows] == ["user-1", "user-2"]


@pytest.mark.asyncio
async def test_native_reply_binds_one_record_without_name_or_history_guessing(perception_store) -> None:
    from plugins.llm_chat.reply_record import bind_reply_record
    from plugins.llm_chat.reply_context import collect_reply_context

    scope = _scope()
    config = ChannelPerceptionConfig(retention_days=7, max_messages_per_channel=20)
    observed_at = datetime.utcnow()
    for message_id, content, is_bot in (
        ("first-bubble", "First individual bubble", True),
        ("second-bubble", "Second individual bubble", True),
        ("same-name-member", "Another participant's words", False),
    ):
        await message_store_module.store_observation(
            MessageObservation(
                kind="send" if is_bot else "message",
                participant=_participant(
                    scope, card="Bot", user_id="bot-1" if is_bot else "other", observed_at=observed_at
                ),
                message_id=message_id,
                message=_message(content),
                display_name="Bot",
                directed_to_bot=False,
                is_command=False,
                is_bot=is_bot,
                observed_at=observed_at,
            ),
            config,
        )
    service = service_module.ChannelPerceptionService(config)
    account = Account(Login(platform="onebot", user=User("bot-1", name="Bot")), ApiInfo(), [], EntariProtocol)

    def native_session(target: str, *, text: str = "", channel_type=ChannelType.TEXT) -> Session:
        chain = MessageChain([Quote(target, content=[Text(text)] if text else []), Text("Current request")])
        event = MessageCreatedEvent(
            account,
            Event(
                EventType.MESSAGE_CREATED,
                observed_at,
                account.self_info,
                channel=Channel("group-1", channel_type),
                user=User("current-user", name="Bot"),
                message=MessageObject("current-message", str(chain)),
            ),
        )
        return Session(account, event)

    warnings: list[str] = []
    try:
        incoming = native_session("second-bubble")
        bound = await bind_reply_record(
            incoming, collect_reply_context(incoming), warn=warnings.append, get_perception=lambda: service
        )
        assert bound == {
            "speaker": "bot",
            "speaker_role": "assistant",
            "content": "Second individual bubble",
            "content_status": "recorded",
            "record_status": "matched",
        }
        partial = native_session("second-bubble", text="Native quoted excerpt")
        partial_bound = await bind_reply_record(
            partial, collect_reply_context(partial), warn=warnings.append, get_perception=lambda: service
        )
        assert partial_bound is not None
        assert partial_bound["content"] == "Native quoted excerpt"
        assert partial_bound["content_status"] == "available"
        member = native_session("same-name-member")
        member_bound = await bind_reply_record(
            member, collect_reply_context(member), warn=warnings.append, get_perception=lambda: service
        )
        assert member_bound is not None
        assert member_bound["speaker_role"] == "participant"
        assert member_bound["content"] == "Another participant's words"
        unknown = native_session("missing-message")
        unknown_bound = await bind_reply_record(
            unknown, collect_reply_context(unknown), warn=warnings.append, get_perception=lambda: service
        )
        assert unknown_bound is not None
        assert unknown_bound["record_status"] == "unavailable"
        assert unknown_bound["content_status"] == "unavailable"
        private = native_session("second-bubble", channel_type=ChannelType.DIRECT)
        private_bound = await bind_reply_record(
            private, collect_reply_context(private), warn=warnings.append, get_perception=lambda: service
        )
        assert private_bound is not None
        assert private_bound["record_status"] == "unavailable"
        assert warnings == []
    finally:
        await account.protocol.session.close()


@pytest.mark.asyncio
async def test_native_reply_record_lookup_respects_scope_and_readability(perception_store) -> None:
    scope = _scope()
    stored = ChannelPerceptionConfig(retention_days=30, max_messages_per_channel=50)
    readable = ChannelPerceptionConfig(retention_days=7, max_messages_per_channel=20)
    now = datetime.utcnow()
    cases = [
        (_scope(account_id="other-bot"), "other-account", now, False),
        (_scope(channel_id="other-group"), "other-channel", now, False),
        (PerceptionScope("discord", "bot-1", "group-1", "group-1"), "other-platform", now, False),
        (scope, "expired", now - timedelta(days=9), False),
        (scope, "command", now, True),
        (scope, "deleted", now, False),
        (scope, "older-record", now - timedelta(minutes=1), False),
        (scope, "current-record", now, False),
    ]
    for record_scope, message_id, timestamp, command in cases:
        await message_store_module.store_observation(
            MessageObservation(
                kind="send",
                participant=_participant(record_scope, card="Bot", observed_at=timestamp),
                message_id=message_id,
                message=_message(message_id),
                display_name="Bot",
                directed_to_bot=False,
                is_command=command,
                is_bot=True,
                observed_at=timestamp,
            ),
            stored,
        )
    await message_store_module.store_observation(
        MessageMutation(kind="message_delete", scope=scope, message_id="deleted", message=None, observed_at=now),
        stored,
    )
    for message_id in (
        "",
        "missing",
        "other-account",
        "other-channel",
        "other-platform",
        "expired",
        "command",
        "deleted",
    ):
        assert await queries_module.get_replied_message(scope, message_id, config=readable) is None
    assert await queries_module.get_replied_message(scope, "current-record", config=readable) is not None
    limited = ChannelPerceptionConfig(retention_days=7, max_messages_per_channel=1)
    assert await queries_module.get_replied_message(scope, "older-record", config=limited) is None
    assert await queries_module.get_replied_message(scope, "current-record", config=limited) is not None


@pytest.mark.asyncio
async def test_recent_messages_honors_configured_windows_larger_than_fifty(perception_store) -> None:
    scope = _scope()
    started = datetime.utcnow() - timedelta(minutes=2)
    config = ChannelPerceptionConfig()
    for index in range(61):
        observed_at = started + timedelta(seconds=index)
        await message_store_module.store_observation(
            MessageObservation(
                kind="message",
                participant=_participant(scope, card="History", observed_at=observed_at),
                message_id=f"message-{index}",
                message=_message(f"content-{index}"),
                display_name="History",
                directed_to_bot=False,
                is_command=False,
                is_bot=False,
                observed_at=observed_at,
            ),
            config,
        )

    recent, cursor = await queries_module.get_recent_messages(scope, limit=60)
    assert [message["content"] for message in recent] == [f"content-{index}" for index in range(1, 61)]
    older, previous_cursor = await queries_module.get_recent_messages(scope, limit=60, before_cursor=cursor)
    assert [message["content"] for message in older] == ["content-0"]
    assert previous_cursor == ""
    disabled, _ = await queries_module.get_recent_messages(scope, limit=0)
    assert disabled == []


@pytest.mark.asyncio
async def test_participant_search_reaches_older_matches_within_retained_window(perception_store) -> None:
    scope = _scope()
    started = datetime.utcnow() - timedelta(minutes=5)
    async with perception_store.session_factory() as db:
        db.add_all([
            ChannelParticipant(
                platform=scope.platform,
                account_id=scope.account_id,
                channel_id=scope.channel_id,
                platform_user_id=str(index),
                person_id=index + 1,
                public_ref=f"member-{index}",
                group_card="Report team" if index < 12 else "Other member",
                last_seen_at=started + timedelta(seconds=index),
            )
            for index in range(215)
        ])
        await db.commit()

    matches = await queries_module.find_participants(
        scope, "report team", limit=12, config=ChannelPerceptionConfig(max_participants_per_channel=215),
    )
    assert [match["participant_ref"] for match in matches] == [f"member-{index}" for index in range(11, -1, -1)]
