"""Native command permissions, independent scope policy and member contact consent."""
from __future__ import annotations
import asyncio
from contextlib import asynccontextmanager
from datetime import timedelta
from pathlib import Path
from types import ModuleType, SimpleNamespace
from uuid import uuid4
import pytest
import pytest_asyncio
from arclet.entari import Session, MessageCreatedEvent
from arclet.entari.command import execute
from arclet.entari.config import EntariConfig
from arclet.entari.plugin import niche, find_plugin, get_plugins
from entari_plugin_user import utils as user_utils
from satori import Event, EventType, MessageObject, ChannelType
from companion_helpers import NOW, config, native_rows, scope
from plugins.llm_chat.identity import ChatIdentity
from plugins.llm_chat.models import ChatScope, ReminderPreference, ScopePersonaSelection
from plugins.llm_chat.scope_policy_models import ScopePolicy
from plugins.llm_chat.companion.runtime import install_companion_runtime
from plugins.llm_chat.companion.service import CompanionService
from plugins.llm_chat.reminders import store as reminders
from plugins.llm_chat import member_command_identity

pytest_plugins = ["companion_helpers"]


@asynccontextmanager
async def native_command(environment):
    name = "plugins.llm_chat.companion.command"
    source_path = Path(__file__).resolve().parents[1] / "plugins/llm_chat/companion/command.py"
    source = source_path.read_text(encoding="utf-8")
    def apply(owner):
        module = ModuleType(name)
        module.__file__, module.__package__, module.__plugin__ = str(source_path), name.rpartition(".")[0], owner
        owner.module = module
        exec(compile(source, str(source_path), "exec"), module.__dict__)
    owner = niche(f"participation-command-{uuid4().hex}", config={})(apply)
    owner.exec_apply()
    environment.configure(owner.module)
    try:
        yield SimpleNamespace(call=environment.call, module=owner.module)
    finally:
        pending = owner.dispose()
        if pending:
            await asyncio.gather(*pending)


@pytest_asyncio.fixture
async def command_environment(companion_db, native_transport, monkeypatch):
    monkeypatch.setattr(user_utils, "get_session", companion_db.factory)
    monkeypatch.setattr(reminders, "get_session", companion_db.factory)
    monkeypatch.setattr(EntariConfig.instance.basic, "superusers", {"onebot": ["platform-alice"]})
    user_plugin = find_plugin("entari_plugin_user")
    plugin_state = [(item, item.is_available) for item in get_plugins(subplugged=True)]
    async def actual_identity(session):
        assert isinstance(session, Session)
        user = await user_utils.get_user(session.account.platform, session.user)
        return ChatIdentity(str(user.id), session.user.name or "member", "")
    monkeypatch.setattr(member_command_identity, "resolve_chat_identity", actual_identity)
    def configure(module):
        monkeypatch.setattr(module, "get_session", companion_db.factory)
        monkeypatch.setattr(module, "resolve_chat_identity", actual_identity)
    async def call(session, subcommand):
        content = "llmchat " + subcommand
        origin = Event(EventType.MESSAGE_CREATED, NOW, session.account.self_info,
            channel=session.event.channel, guild=session.event.guild, member=session.event.member,
            user=session.event.user, message=MessageObject(id=f"command-{uuid4().hex}", content=content))
        return await execute(content, Session(session.account, MessageCreatedEvent(session.account, origin)))
    if user_plugin is not None:
        pending = user_plugin.disable()
        if pending:
            await asyncio.gather(*pending)
    try:
        yield SimpleNamespace(call=call, configure=configure)
    finally:
        for item, available in plugin_state:
            if available and not item.is_available:
                pending = item.enable()
                if pending:
                    await asyncio.gather(*pending)


@pytest_asyncio.fixture
async def commands(command_environment):
    async with native_command(command_environment) as command:
        yield command


@pytest.mark.asyncio
async def test_query_is_read_only_and_missing_preference_is_not_new_consent(companion_db, native_transport, commands):
    session = native_transport.session()
    await commands.call(session, "participation")
    await commands.call(session, "proactive")
    assert await native_rows(companion_db, ChatScope) == []
    assert await native_rows(companion_db, ScopePolicy) == []
    await commands.call(session, "contact")
    assert await native_rows(companion_db, ReminderPreference) == []
    assert not native_transport.network.wire


@pytest.mark.asyncio
async def test_only_direct_operator_can_change_scope_policy(companion_db, native_transport, commands):
    worker = CompanionService(config(), accounts=lambda: [])
    dispose = install_companion_runtime(worker)
    try:
        assert "权限不足" in await commands.call(native_transport.session(user="platform-bob"), "participation ambient")
        assert await native_rows(companion_db, ScopePolicy) == []
        result = await commands.call(native_transport.session(), "participation ambient")
        assert "自由参与" in result and "主动联系：已关闭" in result
        policies = await native_rows(companion_db, ScopePolicy)
        assert len(policies) == 1 and policies[0].proactive_contact is False
        assert await native_rows(companion_db, ScopePersonaSelection) == []
        again = await commands.call(native_transport.session(), "participation ambient")
        assert "自由参与" in again
        assert (await native_rows(companion_db, ScopePolicy))[0].revision == policies[0].revision
        assert "连续对话" in await commands.call(native_transport.session(), "participation followup")
        assert (await native_rows(companion_db, ScopePolicy))[0].proactive_contact is False
    finally:
        dispose()
        await worker.aclose()


@pytest.mark.asyncio
async def test_proactive_switch_does_not_change_participation_or_grant_contact_consent(companion_db, native_transport, commands):
    worker = CompanionService(config(), accounts=lambda: [])
    dispose = install_companion_runtime(worker)
    try:
        result = await commands.call(native_transport.session(), "proactive on")
        assert "连续对话" in result and "主动联系：已开启" in result
        current = (await native_rows(companion_db, ScopePolicy))[0]
        due = current.next_review_at
        assert due is not None
        assert await native_rows(companion_db, ReminderPreference) == []
        assert "主动联系：已关闭" in await commands.call(native_transport.session(), "proactive off")
        after = (await native_rows(companion_db, ScopePolicy))[0]
        assert after.participation == "followup" and after.next_review_at == due
    finally:
        dispose()
        await worker.aclose()


@pytest.mark.asyncio
async def test_contact_off_changes_only_own_existing_key_and_not_explicit_reminder(companion_db, native_transport, commands):
    session = native_transport.session(channel="private:platform-alice", channel_type=ChannelType.DIRECT)
    owner = await member_command_identity.resolve_member_command_owner(session)
    task = await reminders.create_task(operation_id="explicit-request", platform=owner.platform,
        account_id=owner.account_id, unified_user_id=owner.unified_user_id, platform_user_id=owner.platform_user_id,
        due_at=NOW + timedelta(hours=1), goal="Explicitly delegated", source_channel_id=session.channel.id,
        delivery_channel_id=session.channel.id, origin="user")
    assert "明确委托的提醒" in await commands.call(session, "contact off")
    preference = await reminders.get_preference(account_id=owner.account_id, unified_user_id=owner.unified_user_id)
    assert preference is not None and preference.enabled is False
    assert (await reminders.get_task_for_service(task.task_ref)).status == "active"
    assert "仍须范围允许" in await commands.call(session, "contact on")
    assert len(await native_rows(companion_db, ReminderPreference)) == 1
    assert "不使用群聊参与方式" in await commands.call(session, "participation ambient")
    assert await native_rows(companion_db, ScopePolicy) == []


@pytest.mark.asyncio
async def test_model_context_cannot_enable_policy_or_contact_consent(companion_db, native_transport, commands, monkeypatch):
    from plugins.llm_chat import contact_preference
    monkeypatch.setattr(commands.module, "current_agent_access", lambda: object())
    monkeypatch.setattr(contact_preference, "current_agent_access", lambda: object())
    assert "模型工具不能" in await commands.call(native_transport.session(), "participation ambient")
    assert "不能代为同意私聊" in await commands.call(native_transport.session(), "contact on")
    assert await native_rows(companion_db, ScopePolicy) == []
    assert await native_rows(companion_db, ReminderPreference) == []
