"""Exercise an offline cutover against actual product and native schemas."""

from __future__ import annotations

import json
from pathlib import Path
from datetime import UTC, datetime, timedelta
from contextlib import AsyncExitStack

import pytest
from satori import User, Event, Login, Channel, EventType, ChannelType, LoginStatus, MessageObject
from sqlalchemy import func, text, select
from arclet.entari import Session, MessageCreatedEvent
from satori.client import Account, ApiInfo
from agno.db.sqlite import AsyncSqliteDb
from agno.session.agent import AgentSession
from arclet.cithun.model import SubjectType
from arclet.entari.config import EntariConfig
from arclet.entari.session import EntariProtocol
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

if not hasattr(EntariConfig, "instance"):
    EntariConfig.instance = EntariConfig.load(Path(__file__).resolve().parents[1] / "entari.full.example.yml")

from entari_plugin_llm import _jsondata
from entari_plugin_user import utils as users
from entari_plugin_database import Base
from test_channel_perception import (
    AmbientMessage,
    ChannelParticipant,
    queries_module as queries,
    service_module as perception,
)
from entari_plugin_user.models import Bind, User as NativeUser, UserSession
from entari_plugin_llm.sessions import AgnoSessionStore, resolve_session_owner
from entari_plugin_permission.model import RoleModel, UserModel, AclEntryModel, UserRolesModel

from plugins.llm_chat import session_manager
from plugins.llm_chat.models import ChatScope, ReminderTask, ContextSession, ReminderOccurrence
from plugins.llm_chat.reminders import store as reminders
from utils.startup.configuration import StartupError, StartupConfig
from utils.startup.onebot_identity import migrate_onebot_identities, require_migrated_onebot_identities
from plugins.llm_chat.questions.models import PendingQuestion
from plugins.llm_chat.questions.runtime import has_pending_for_input
from plugins.llm_chat.reminders.service import build_scheduled_session
from plugins.llm_chat.scope_policy_models import ScopePolicy
from plugins.llm_chat.image_resources.models import ImageResource
from plugins.llm_chat.conversation_journal.store import existing_scope
from plugins.llm_chat.conversation_journal.models import JournalMessage, JournalMessageVersion
from plugins.llm_chat.participant_exchange_models import ParticipantExchange


@pytest.fixture
async def installed_store(tmp_path, monkeypatch):
    path = tmp_path / "entari.db"
    engine = create_async_engine(f"sqlite+aiosqlite:///{path.as_posix()}")
    factory = async_sessionmaker(engine, expire_on_commit=False)
    config = StartupConfig(EntariConfig.instance, tmp_path, {"database": {
        "name": path.as_posix(), "binds": {"unrelated": {"name": (tmp_path / "do-not-open.db").as_posix()}},
    }}, ())
    try:
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
            await connection.execute(text("CREATE TABLE unrelated_stats (platform TEXT)"))
            await connection.execute(text("INSERT INTO unrelated_stats VALUES ('onebot')"))
        for module in (users, queries, session_manager, reminders):
            monkeypatch.setattr(module, "get_session", factory)
        yield config, engine, factory
    finally:
        await engine.dispose()


def _native(platform, adapter, *, channel_type=ChannelType.TEXT):
    login = Login(sn=0, platform=platform, adapter=adapter, user=User(id="10"), status=LoginStatus.ONLINE)
    account = Account(login, ApiInfo(), [], EntariProtocol)
    user = User(id="20", name="Member")
    channel = Channel(id="30", type=channel_type, name="Group")
    origin = Event(EventType.MESSAGE_CREATED, datetime.now(UTC), login, user=user, channel=channel,
                   message=MessageObject(id="40", content="onebot historical content"))
    return Session(account, MessageCreatedEvent(account, origin))


@pytest.mark.asyncio
async def test_cutover_preserves_member_session_reminder_and_official_qq(installed_store):
    config, engine, factory = installed_store
    now = datetime.utcnow()
    async with factory.begin() as db:
        db.add_all([
            NativeUser(id=101, name="OneBot member", authority=5),
            NativeUser(id=102, name="Official member", authority=1),
            Bind(platform="onebot", platform_id="20", bind_id=101, original_id=101),
            Bind(platform="onebot11", platform_id="20", bind_id=101, original_id=101),
            Bind(platform="qq", platform_id="20", bind_id=102, original_id=102),
            UserModel(id="user:101", name="OneBot member"),
            UserModel(id="user:102", name="Official member"),
            RoleModel(id="group:maintainer", name="Maintainer"),
            UserRolesModel(user_id="user:101", role_id="group:maintainer"),
            AclEntryModel(subject_type=SubjectType.USER, subject_id="user:101", resource_id="example",
                          allow_mask=7, deny_mask=2),
            ChatScope(id=1, scope_ref="scope_old", platform="onebot", account_id="10", channel_id="30"),
            ChatScope(id=2, scope_ref="scope_official", platform="qq", account_id="10", channel_id="30"),
            ContextSession(id=1, session_ref="session_old", scope_id=1, sequence=1),
            ScopePolicy(scope_id=1, persona_key="keeper", participation="followup"),
            ParticipantExchange(scope_id=1, platform_user_id="20", exchange_ref="exchange_old", revision=3,
                                persona_key="keeper", participation="followup", policy_revision=0),
            PendingQuestion(scope_id=1, question_ref="question_old", task_ref="task_old", session_id=1,
                            user_id="101", platform_user_id="20", source_turn_id=1, text="OneBot?",
                            status="open", expires_at=now + timedelta(days=1)),
            ChannelParticipant(id=1, platform="onebot11", account_id="10", channel_id="30", platform_user_id="20",
                               person_id=101, public_ref="participant_old"),
            ChannelParticipant(id=2, platform="qq", account_id="10", channel_id="30", platform_user_id="20",
                               person_id=102, public_ref="participant_official"),
            AmbientMessage(id=1, platform="onebot", account_id="10", channel_id="30", message_id="40", person_id=101,
                           participant_ref="participant_old", content="onebot historical content"),
            JournalMessage(id=1, message_ref="message_old", scope_id=1, receive_session_id=1,
                           direction="incoming", native_message_id="40"),
            JournalMessageVersion(message_id=1, version=1, fingerprint="old fingerprint", content="onebot original"),
            ImageResource(resource_ref="image_old", scope_id=1, user_id="101", platform="onebot", account_id="10",
                          channel_id="30", actor_id="20", digest="digest", source="incoming",
                          expires_at=now + timedelta(days=1)),
            ReminderTask(task_ref="reminder_old", platform="onebot11", account_id="10", source_scope_id=1,
                         source_channel_id="30", unified_user_id="101", platform_user_id="20",
                         delivery_target_type="dm", delivery_user_id="20", dm_authorized=True,
                         goal="onebot original goal", due_at=now - timedelta(minutes=1)),
            ReminderTask(task_ref="reminder_confirmed", platform="onebot", account_id="10", source_scope_id=1,
                         source_channel_id="30", unified_user_id="101", platform_user_id="20",
                         delivery_channel_id="30", due_at=now - timedelta(days=1), status="completed",
                         current_occurrence=1),
            ReminderOccurrence(task_ref="reminder_confirmed", sequence=1, state="completed", confirmed_count=1,
                               confirmed_receipts_json='["40"]', transport_started=True),
        ])
    async with engine.connect() as connection:
        with pytest.raises(StartupError, match="python main.py"):
            await connection.run_sync(require_migrated_onebot_identities)
    await migrate_onebot_identities(config)
    await migrate_onebot_identities(config)
    assert not (config.root / "do-not-open.db").exists()

    async with AsyncExitStack() as stack:
        onebot, official = _native("qq-client", "onebot"), _native("qq", "qq")
        for session, member_id, scope_id, participant_ref in (
            (onebot, 101, 1, "participant_old"), (official, 102, 2, "participant_official"),
        ):
            stack.push_async_callback(session.account.protocol.session.close)
            assert (await users.get_user(session.account.platform, session.user)).id == member_id
            scoped = session_manager.scope_identity(session)
            assert (await session_manager.get_or_create_scope(scoped)).id == scope_id
            member = await queries.get_participant(perception.scope_from_session(session), participant_ref)
            assert member is not None
            assert member.person_id == member_id
        prior = await session_manager.get_active_session(1)
        assert prior is not None
        assert prior.session_ref == "session_old"
        assert await session_manager.get_active_session(2) is None
        assert await has_pending_for_input(onebot, session_factory=factory)
        assert not await has_pending_for_input(official, session_factory=factory)
        ambient = await queries.get_exact_message(perception.scope_from_session(onebot), "1")
        assert ambient is not None
        assert ambient["content"] == "onebot historical content"
        assert await queries.get_exact_message(perception.scope_from_session(official), "1") is None

        async with factory() as db:
            old = await existing_scope(db, platform="qq-client", account_id="10", channel_id="30")
            assert old.scope_ref == "scope_old"
            assert (await db.get(ScopePolicy, old.id)).participation == "followup"
            assert (await db.get(ParticipantExchange, (old.id, "20"))).revision == 3
            assert (await db.get(JournalMessage, 1)).receive_session_id == prior.id
            assert (await db.scalar(select(JournalMessageVersion))).content == "onebot original"
            assert (await db.get(ImageResource, "image_old")).platform == "qq-client"
            assert (await db.get(UserRolesModel, ("user:101", "group:maintainer"))) is not None
            assert (await db.get(UserRolesModel, ("user:102", "group:maintainer"))) is None
            grant = await db.scalar(select(AclEntryModel))
            assert (grant.subject_id, grant.allow_mask, grant.deny_mask) == ("user:101", 7, 2)
            assert (await db.get(Bind, ("qq-client", "20"))).original_id == 101
            assert await db.scalar(select(func.count()).select_from(ChatScope)) == 2
            assert await db.scalar(select(func.count()).select_from(Bind)) == 2
            assert await db.scalar(text("SELECT platform FROM unrelated_stats")) == "onebot"

        tasks = await reminders.list_tasks(platform="qq-client", account_id="10", unified_user_id="101",
                                           platform_user_id="20", statuses=["active"])
        assert [task.task_ref for task in tasks] == ["reminder_old"]
        task = tasks[0]
        assert task.goal == "onebot original goal"
        assert task.dm_authorized
        assert task.delivery_user_id == "20"
        scheduled = build_scheduled_session(onebot.account, task, Channel(id="direct", type=ChannelType.DIRECT))
        assert scheduled.event.message is None
        assert scheduled.user.id == task.delivery_user_id
        assert not await reminders.list_tasks(platform="qq-client", account_id="10", unified_user_id="102")
        assert await reminders.try_claim_due(task.task_ref, platform="qq", account_id="10") is None
        assert await reminders.try_claim_due(task.task_ref, platform="qq-client", account_id="10") is not None
        assert await reminders.try_claim_due(task.task_ref, platform="qq-client", account_id="10") is None
        assert await reminders.try_claim_due("reminder_confirmed", platform="qq-client", account_id="10") is None
        async with factory() as db:
            sent = await db.scalar(
                select(ReminderOccurrence).where(ReminderOccurrence.task_ref == "reminder_confirmed")
            )
            assert sent is not None
            assert sent.confirmed_count == 1
            assert sent.confirmed_receipts_json == '["40"]'


@pytest.mark.asyncio
@pytest.mark.parametrize("conflict", ["binding", "scope"])
async def test_conflicts_abort_without_merging_or_leaving_partial_changes(installed_store, conflict):
    config, _, factory = installed_store
    async with factory.begin() as db:
        db.add_all([
            Bind(platform="onebot", platform_id="20", bind_id=101, original_id=101),
            ChatScope(id=1, scope_ref="scope_old", platform="onebot", account_id="10", channel_id="30"),
        ])
        if conflict == "binding":
            # The same current principal is not enough: unlinking must restore the original principal.
            db.add(Bind(platform="qq-client", platform_id="20", bind_id=101, original_id=103))
        else:
            db.add(ChatScope(id=2, scope_ref="scope_new", platform="qq-client", account_id="10", channel_id="30"))
    table = "entari_plugin_user_bind" if conflict == "binding" else "chat_agent_scopes"
    with pytest.raises(StartupError, match=table):
        await migrate_onebot_identities(config)
    async with factory() as db:
        assert (await db.get(Bind, ("onebot", "20"))).original_id == 101
        assert (await db.get(ChatScope, 1)).platform == "onebot"
        target = await db.get(Bind, ("qq-client", "20"))
        assert (target.original_id if target else None) == (103 if conflict == "binding" else None)


@pytest.mark.asyncio
async def test_native_llm_recovers_old_group_owner_and_pointer_without_rekeying(tmp_path, monkeypatch):
    path = tmp_path / "state.json"
    stored_at = 1_700_000_000
    state = {"$default": {"current_sessions": {
        "onebot:30": {"session_id": "old", "created_at": stored_at + 20},
        "qq:30": {"session_id": "official", "created_at": stored_at + 30},
    }}}
    path.write_text(json.dumps(state), encoding="utf-8")
    monkeypatch.setattr(_jsondata, "_state_path", lambda: path)
    database = AsyncSqliteDb(db_file=str(tmp_path / "agno.db"))
    try:
        for owner, ref in (("onebot:30", "old"), ("qq:30", "official")):
            assert await database.upsert_session(AgentSession(
                session_id=ref, user_id=owner, agent_id="llm", created_at=stored_at,
            )) is not None
        store = AgnoSessionStore(database, "llm")
        async with AsyncExitStack() as stack:
            for platform, adapter, channel_type, principal, expected in (
                ("qq-client", "onebot", ChannelType.TEXT, "onebot:30", "old"),
                ("qq", "qq", ChannelType.TEXT, "qq:30", "official"),
                ("qqguild", "qq", ChannelType.TEXT, "qqguild:30", None),
                ("qq-client", "milky", ChannelType.TEXT, "qq-client:30", None),
                ("qq-client", "onebot", ChannelType.DIRECT, 101, None),
            ):
                session = _native(platform, adapter, channel_type=channel_type)
                stack.push_async_callback(session.account.protocol.session.close)
                native = UserSession(session, NativeUser(id=101, name="Member"))
                owner = resolve_session_owner(native)
                assert owner == principal
                result = await store.current(owner)
                assert (result.session_id if result else None) == expected
                # The stored timestamps differ from pending pointers: this must reach Agno.
                if result:
                    assert int(result.created_at.timestamp()) == stored_at
        assert json.loads(path.read_text(encoding="utf-8")) == state
    finally:
        await database.db_engine.dispose()
