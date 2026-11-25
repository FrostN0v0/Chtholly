"""Chat commands for persona selection and observable context-session lifecycle."""

from __future__ import annotations

from datetime import UTC, datetime

from satori import ChannelType
from sqlalchemy import select
from arclet.entari import Session, command, plugin_config
from arclet.alconna import Args
from arclet.letoderea import STOP
from arclet.entari.filter import superusers
from entari_plugin_database import get_session
from entari_plugin_llm.config import get_model_config

from .config import LLMChatConfig
from .models import ChatScope
from .personality import session_persona, persona_scope_lock, resolve_scope_persona, remember_session_persona
from .tool_runtime import get_registered_tool_schemas
from .channel_turns import cancel_resumed_participant_turns
from .context_builder import build_baseline_fingerprint
from .questions.store import cancel_questions
from .session_handoff import generate_session_handoff
from .session_manager import (
    create_session,
    scope_identity,
    rollover_session,
    get_active_session,
    get_or_create_scope,
    seal_scope_sessions,
    resolve_scope_identity,
)
from .core.personality import ResolvedPersona, resolve_persona
from .agent_context import current_agent_access
from .session_inspection import session_usage, session_context_summary
from .core.self_reference import resolve_self_reference_image
from .scope_policy_store import (
    policy_baseline, load_scope_policy, ensure_scope_policy, update_scope_policy, rebind_scope_persona,
    invalidate_scope_participation,
)

config = plugin_config(LLMChatConfig)
_superuser_check = superusers().check


async def _is_superuser(session: Session) -> bool:
    return await _superuser_check(session) is not STOP


async def _baseline(scope: ChatScope, persona: ResolvedPersona):
    baseline = build_baseline_fingerprint(
        model_name=get_model_config(config.chat.model, scope.channel_id).name,
        persona=persona.baseline_text,
        tool_schemas=get_registered_tool_schemas(),
    )
    async with get_session() as db, db.begin():
        policy = await ensure_scope_policy(db, scope, persona.key, default_mode=config.participation.default_mode)
    return policy_baseline(baseline, policy.participation)


async def _existing_scope(session: Session) -> ChatScope | None:
    identity = scope_identity(session)
    async with get_session() as db:
        return (
            await db.execute(
                select(ChatScope).where(
                    ChatScope.platform == identity.platform,
                    ChatScope.account_id == identity.account_id,
                    ChatScope.channel_id == identity.channel_id,
                )
            )
        ).scalar_one_or_none()


@command.on("llmchat participation {requested}", args={"requested": Args["requested?", str]})
async def participation_command(session: Session, requested: str = "") -> str:
    """Choose how an addressed member conversation continues; never initiate one."""
    if session.channel.type != ChannelType.TEXT:
        return "参与方式只用于群聊；私聊直接回应本人消息。"
    labels = {"directed": "仅点名回应", "followup": "连续对话"}
    if not requested:
        scope = await _existing_scope(session)
        async with get_session() as db:
            policy = await load_scope_policy(db, scope.id) if scope else None
        if policy is None:
            return f"尚未设置；新群聊默认：{labels[config.participation.default_mode]}。"
        return f"群聊参与方式：{labels[policy.participation]}。"
    if requested not in labels:
        return "用法：/llmchat participation [directed|followup]"
    if current_agent_access() is not None or not await _is_superuser(session):
        return "权限不足：请由配置的超级用户直接发送设置指令。"
    from .agent_runtime import initialize_agent_store

    await initialize_agent_store()
    scope = await get_or_create_scope(await resolve_scope_identity(session))
    async with persona_scope_lock(scope.id):
        persona = await resolve_scope_persona(config, scope.id)
        async with get_session() as db, db.begin():
            policy = await ensure_scope_policy(db, scope, persona.key, default_mode=config.participation.default_mode)
        await update_scope_policy(scope.id, expected_revision=policy.revision, participation=requested,
                                  persona_key=persona.key)
    return f"群聊参与方式：{labels[requested]}。"


async def _clean_session(scope: ChatScope, persona: ResolvedPersona, reason: str):
    await invalidate_scope_participation(scope.id, session_factory=get_session)
    baseline = await _baseline(scope, persona)
    current = await get_active_session(scope.id)
    if current is None:
        created = await create_session(scope.id, baseline, start_reason=reason)
    else:
        created = await rollover_session(
            scope, current, baseline, reason=reason, handoff_json="{}", carry_handoff=False
        )
    await remember_session_persona(created.id, persona)
    await cancel_questions(scope_id=scope.id, reason="persona_changed" if reason == "persona_change" else "reset")
    return created


@command.on("llmchat new")
async def new_session_command(session: Session) -> str:
    """Start a clean topic while preserving factual profiles and long-term memory."""
    if not await _is_superuser(session):
        return "权限不足：仅配置的超级用户可切换群聊会话。"
    scope = await get_or_create_scope(await resolve_scope_identity(session))
    async with persona_scope_lock(scope.id):
        persona = await resolve_scope_persona(config, scope.id)
        created = await _clean_session(scope, persona, "manual_new")
    await cancel_resumed_participant_turns(scope.id)
    return f"已创建新会话（#{created.sequence}，{persona.name}），不会继承上一话题。"


@command.on("llmchat handoff")
async def rollover_session_command(session: Session) -> str:
    """Carry a structured handoff only if the captured session and persona remain current."""
    if not await _is_superuser(session):
        return "权限不足：仅配置的超级用户可切换群聊会话。"
    scope = await get_or_create_scope(await resolve_scope_identity(session))
    async with persona_scope_lock(scope.id):
        persona = await resolve_scope_persona(config, scope.id)
        baseline = await _baseline(scope, persona)
        current = await get_active_session(scope.id)
        if current is None or current.persona_hash != baseline.persona_hash:
            created = await _clean_session(scope, persona, "manual_new")
            await cancel_resumed_participant_turns(scope.id)
            return f"当前角色没有可续接的话题，已创建新会话（#{created.sequence}，{persona.name}）。"
    handoff = await generate_session_handoff(
        current,
        scope=scope,
        model_name=config.chat.model,
        timeout=config.context.handoff.timeout,
        source_max_chars=config.context.handoff.source_max_chars,
        output_max_chars=config.context.handoff.max_chars,
    )
    async with persona_scope_lock(scope.id):
        selected = await resolve_scope_persona(config, scope.id)
        active = await get_active_session(scope.id)
        current_baseline = await _baseline(scope, selected)
        if active is None or active.id != current.id or selected != persona or current_baseline != baseline:
            return "交接期间会话、角色或策略已切换，未覆盖当前会话；请按需重新续接。"
        created = await rollover_session(scope, current, baseline, reason="manual_rollover", handoff_json=handoff)
        await remember_session_persona(created.id, persona)
    return f"已续接新会话（#{created.sequence}，{persona.name}），结构化交接已保留。"


@command.on("llmchat reset")
async def hard_reset_session_command(session: Session) -> str:
    """Seal prior sessions without deleting their audit events."""
    if not await _is_superuser(session):
        return "权限不足：仅配置的超级用户可重置群聊会话。"
    scope = await get_or_create_scope(await resolve_scope_identity(session))
    async with persona_scope_lock(scope.id):
        await invalidate_scope_participation(scope.id, session_factory=get_session)
        persona = await resolve_scope_persona(config, scope.id)
        baseline = await _baseline(scope, persona)
        await seal_scope_sessions(scope.id)
        await cancel_questions(scope_id=scope.id, reason="reset")
        created = await create_session(scope.id, baseline, start_reason="hard_reset")
        await remember_session_persona(created.id, persona)
    await cancel_resumed_participant_turns(scope.id)
    return f"已封存旧会话并创建全新会话（#{created.sequence}，{persona.name}）；审计事件未删除。"


@command.on("llmchat persona {key}", args={"key": Args["key?", str]})
async def persona_command(session: Session, key: str = "") -> str:
    """List configured personas or atomically select a persona and start a clean topic."""
    if not key:
        scope = await _existing_scope(session)
        selected = await resolve_scope_persona(config, scope.id) if scope else resolve_persona(config.persona)
        lines = [f"当前角色：{selected.name}（{selected.key}）", "可用角色："]
        for persona_key, definition in config.persona.personas.items():
            markers = []
            if persona_key == selected.key:
                markers.append("当前")
            if persona_key == config.persona.default_persona:
                markers.append("默认")
            suffix = f"［{'、'.join(markers)}］" if markers else ""
            lines.append(f"{persona_key}：{definition.name}{suffix}")
        lines.append("切换：/llmchat persona <角色键>（仅超级用户）")
        return "\n".join(lines)
    if not await _is_superuser(session):
        return "权限不足：仅配置的超级用户可切换群聊角色。"
    try:
        persona = resolve_persona(config.persona, key)
        if persona.reference_image and resolve_self_reference_image(persona.reference_image) is None:
            return "角色参考图当前不可用，未切换角色。请检查配置。"
    except ValueError:
        return "角色键或配置无效，未切换角色。使用 /llmchat persona 查看可用角色。"
    scope = await _existing_scope(session)
    if scope is None and persona.key == config.persona.default_persona:
        return f"当前已使用角色 {persona.name}，无需创建新会话。"
    if scope is None:
        scope = await get_or_create_scope(await resolve_scope_identity(session))
    async with persona_scope_lock(scope.id):
        selected = await resolve_scope_persona(config, scope.id)
        baseline = await _baseline(scope, persona)
        current = await get_active_session(scope.id)
        if selected == persona and (current is None or current.persona_hash == baseline.persona_hash):
            return f"当前已使用角色 {persona.name}，无需创建新会话。"
        await rebind_scope_persona(
            scope.id, persona.key, now=datetime.now(UTC), session_factory=get_session, explicit_persona=True,
        )
        created = await _clean_session(scope, persona, "persona_change")
    await cancel_resumed_participant_turns(scope.id)
    return f"已切换为 {persona.name}，创建新会话（#{created.sequence}）；不继承上一话题，事实画像与长期记忆未清除。"


def _count(value: object) -> str:
    return str(value) if isinstance(value, int) and not isinstance(value, bool) else "未知"


@command.on("llmchat session")
async def session_command(session: Session) -> str:
    """Show recorded scope state without creating a scope, session, or model request."""
    scope = await _existing_scope(session)
    if scope is None:
        return f"当前没有活动会话\n当前角色：{resolve_persona(config.persona).name}"
    async with persona_scope_lock(scope.id):
        selected = await resolve_scope_persona(config, scope.id)
        current = await get_active_session(scope.id)
        if current is None:
            return f"当前没有活动会话\n当前角色：{selected.name}"
        historic = await session_persona(current.id)
        usage = await session_usage(current.id)
        context = await session_context_summary(current.id)
    statuses = {"active": "活动中", "closed": "已关闭", "sealed": "已封存"}
    lines = [
        f"会话：#{current.sequence}",
        f"当前选择角色：{selected.name}",
        f"会话角色：{historic['name'] if historic else '未记录（历史会话）'}",
        f"使用模型：{current.model_name or '未记录'}",
        f"状态：{statuses.get(current.status, '未知')}",
        f"对话轮数：{current.turn_count}",
        f"创建时间：{current.created_at.strftime('%Y-%m-%d %H:%M:%S')} UTC",
        f"实际 Token：输入 {_count(usage.get('input_tokens'))} / 输出 {_count(usage.get('output_tokens'))}"
        f" / 总计 {_count(usage.get('total_tokens'))}",
        f"其中缓存输入 {_count(usage.get('cached_input_tokens'))} / 推理输出 {_count(usage.get('reasoning_tokens'))}"
        "（子项不另加总）",
        f"请求计量：已记录 {_count(usage.get('measured_requests'))} / 未知 {_count(usage.get('unknown_requests'))}",
        f"最近上下文估计：{_count(context.get('estimated_tokens'))} Token；"
        f"输入上限 {_count(context.get('max_input_tokens'))} / 输出预留 {_count(context.get('output_reserve_tokens'))}",
        f"最近上下文轮次：纳入 {_count(context.get('included_count'))} / 排除 {_count(context.get('excluded_count'))}",
    ]
    recorded_coverage = usage.get("coverage")
    coverage = recorded_coverage if isinstance(recorded_coverage, dict) else {}
    if coverage.get("legacy_request_count_unknown"):
        lines.append("部分数据仅有旧版生成总量，实际请求次数未知。")
    if not coverage.get("complete", False):
        lines.append("Token 记录不完整；已知值仅为已记录部分，不代表完整用量。")
    return "\n".join(lines)
