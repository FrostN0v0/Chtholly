"""Native commands sharing the scope-policy CAS domain with administration."""
from __future__ import annotations
from datetime import UTC, datetime
from sqlalchemy import select
from arclet.entari import Session, command, metadata
from arclet.alconna import Args
from arclet.letoderea import STOP
from arclet.entari.filter import superusers
from arclet.entari.plugin import PluginRole
from entari_plugin_database import get_session
from arclet.entari.plugin.model import Plugin
from . import store
from .runtime import current_companion_service
from ..models import ChatScope
from ..identity import resolve_chat_identity
from ..personality import persona_scope_lock, resolve_scope_persona
from ..agent_context import current_agent_access
from ..session_manager import scope_identity, get_or_create_scope, resolve_scope_identity
from ..scope_policy_store import ensure_scope_policy, load_scope_policy, update_scope_policy

_owner = Plugin.current()
if _owner is not None and _owner.module.__name__ == __name__:
    metadata(name="llm_chat_participation", description="群聊参与方式与独立主动联系设置。", role=PluginRole.UTILITY)
_superuser = superusers().check
_LABELS = {"directed": "仅点名回应", "followup": "连续对话", "ambient": "自由参与"}


async def _existing_scope(session):
    identity = scope_identity(session)
    async with get_session() as db:
        return await db.scalar(select(ChatScope).where(ChatScope.platform == identity.platform,
            ChatScope.account_id == identity.account_id, ChatScope.channel_id == identity.channel_id))


async def _change(session, *, participation=None, proactive_contact=None):
    if current_agent_access() is not None:
        return "请由管理员直接发送设置指令，模型工具不能提高参与或联系权限。"
    if await _superuser(session) is STOP:
        return "权限不足：仅配置的超级用户可修改范围设置。"
    runtime = current_companion_service()
    if runtime is None:
        return "聊天服务尚未就绪，未修改设置。"
    scope = await get_or_create_scope(await resolve_scope_identity(session))
    async with persona_scope_lock(scope.id):
        persona = await resolve_scope_persona(runtime.config, scope.id)
        async with get_session() as db:
            previous = await ensure_scope_policy(db, scope, persona.key, default_mode=runtime.config.participation.default_mode)
            await db.commit()
        current = await update_scope_policy(scope.id, expected_revision=previous.revision,
            participation=participation if participation is not None else previous.participation,
            proactive_contact=proactive_contact if proactive_contact is not None else previous.proactive_contact,
            persona_key=persona.key, now=datetime.now(UTC))
        if proactive_contact is True:
            actor = await resolve_chat_identity(session)
            await store.register_member(scope.id, persona.key, user_id=actor.user_id,
                platform_user_id=str(session.user.id), display_name=actor.display_name, now=datetime.now(UTC))
    runtime.wake()
    return f"群聊参与方式：{_LABELS[current.participation]}；主动联系：{'已开启' if current.proactive_contact else '已关闭'}。明确提醒不受影响。"


@command.on("llmchat participation {requested}", args={"requested": Args["requested?", str]})
async def participation(session: Session, requested: str = "") -> str:
    from satori import ChannelType
    if session.channel.type == ChannelType.DIRECT:
        return "私聊正常接收本人输入，不使用群聊参与方式。"
    if requested and requested not in _LABELS:
        return "用法：/llmchat participation [directed|followup|ambient]"
    if requested:
        return await _change(session, participation=requested)
    scope = await _existing_scope(session)
    async with get_session() as db:
        policy = await load_scope_policy(db, scope.id) if scope else None
    runtime = current_companion_service()
    default_label = _LABELS[runtime.config.participation.default_mode] if runtime is not None else "服务未就绪"
    return "群聊参与方式：" + (_LABELS[policy.participation] if policy else f"尚未建立范围设置（新范围默认：{default_label}）")


@command.on("llmchat proactive {requested}", args={"requested": Args["requested?", str]})
async def proactive_contact(session: Session, requested: str = "") -> str:
    if requested not in {"", "on", "off"}:
        return "用法：/llmchat proactive [on|off]"
    if requested:
        return await _change(session, proactive_contact=requested == "on")
    scope = await _existing_scope(session)
    async with get_session() as db:
        policy = await load_scope_policy(db, scope.id) if scope else None
    return "主动联系：" + ("已开启" if policy and policy.proactive_contact else "已关闭")


@command.on("llmchat contact {requested}", args={"requested": Args["requested?", str]})
async def contact_preference(session: Session, requested: str = "") -> str:
    from ..contact_preference import set_contact_preference
    from ..member_command_identity import resolve_member_command_owner
    from ..reminders import store as reminder_store
    if requested not in {"", "on", "off"}:
        return "用法：/llmchat contact [on|off]"
    if requested:
        return await set_contact_preference(session, requested == "on")
    owner = await resolve_member_command_owner(session)
    if owner is None:
        return "无法确认当前发送者，请从本人账号发送指令。"
    preference = await reminder_store.get_preference(account_id=owner.account_id, unified_user_id=owner.unified_user_id)
    if preference is None:
        return "联系偏好：未单独记录，继承范围规则；不代表本人新授予私聊许可。"
    return "联系偏好：" + ("已允许" if preference.enabled else "已关闭")
