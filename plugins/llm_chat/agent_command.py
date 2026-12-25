"""Channel-local model, persona and conversation commands."""

from __future__ import annotations

from datetime import UTC, datetime

from satori import ChannelType
from sqlalchemy import select
from arclet.entari import Session, command, plugin_config
from arclet.alconna import Args
from arclet.letoderea import STOP
from arclet.entari.filter import superusers
from entari_plugin_database import get_session

from .config import LLMChatConfig
from .models import ChatScope
from .chat_models import ChatModels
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
    PARTICIPATION_LABELS, invalidate_scope_participation,
)

config = plugin_config(LLMChatConfig)
_superuser_check = superusers().check


async def _is_superuser(session: Session) -> bool:
    return current_agent_access() is None and await _superuser_check(session) is not STOP


async def _baseline(scope: ChatScope, persona: ResolvedPersona):
    async with get_session() as db, db.begin():
        policy = await ensure_scope_policy(db, scope, persona.key, default_mode=config.participation.default_mode)
    baseline = build_baseline_fingerprint(
        model_name=ChatModels(config).name(policy.model_name),
        persona=persona.baseline_text,
        tool_schemas=get_registered_tool_schemas(),
    )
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


def _commands(*heads: str, argument: str = ""):
    """Register each spelling with Entari's prefix matcher and plugin lifecycle."""
    def register(handler):
        for head in heads:
            if argument:
                command.on(f"{head} {{{argument}}}", args={argument: Args[f"{argument}?", str]})(handler)
            else:
                command.on(head)(handler)
        return handler
    return register


@_commands("聊天帮助", "llmchat help")
async def chat_help(session: Session) -> str:
    """查看珂朵莉的聊天指令。"""
    lines = ["/模型 · /角色 · /会话 · /会话详情", "我的提醒：/llmchat reminder list"]
    if session.channel.type == ChannelType.TEXT:
        lines.append("/群聊模式 · /llmchat knowledge")
    if await _is_superuser(session):
        lines.extend(("/模型 编号或别名 · /模型 默认", "/角色 角色名 · /新会话 · /续接会话 · /重置会话"))
    return "\n".join(lines)


async def _selected_model(scope: ChatScope | None) -> str:
    if scope is None:
        return ""
    async with get_session() as db:
        policy = await load_scope_policy(db, scope.id)
    return policy.model_name if policy else ""


@_commands("模型", "切换模型", "llmchat model", argument="requested")
async def model_command(session: Session, requested: str = "") -> str:
    """查看可用聊天模型，或按编号、别名、全名切换；默认恢复自动选择。"""
    models = ChatModels(config)
    scope = await _existing_scope(session)
    requested = requested.strip()
    if requested in {"", "列表", "list", "-l", "--list"}:
        if not models.options:
            return "还没有配置可用的聊天模型。"
        selected = await _selected_model(scope)
        current = models.effective(selected)
        lines = []
        if selected and selected not in models.options:
            lines.append("原先指定的模型已移除，当前跟随默认。")
        for index, model in enumerate(models.options.values(), 1):
            tags = []
            if model == current:
                tags.append("当前" if selected in models.options else "当前 · 跟随默认")
            if model == models.default and selected in models.options:
                tags.append("默认")
            suffix = f"［{'、'.join(tags)}］" if tags else ""
            lines.append(f"{index}. {model.label}{suffix}")
        if await _is_superuser(session):
            lines.append("/模型 编号或别名 · /模型 默认")
        return "\n".join(lines)
    if not await _is_superuser(session):
        return "权限不足：请由超级用户直接发送切换指令。"
    reset = requested.casefold() in {"默认", "恢复默认", "default", "reset"}
    model = models.default if reset else models.lookup(requested)
    if model is None:
        return "没有可用的默认聊天模型。" if reset else "没找到这个聊天模型。用 /模型 查看编号和别名。"
    name = "" if reset else model.name
    label = f"跟随默认（{model.label}）" if reset else model.label
    if scope is None and reset:
        return f"当前已是{label}。"
    from .agent_runtime import initialize_agent_store

    await initialize_agent_store()
    if scope is None:
        scope = await get_or_create_scope(await resolve_scope_identity(session))
    async with persona_scope_lock(scope.id):
        persona = await resolve_scope_persona(config, scope.id)
        async with get_session() as db, db.begin():
            policy = await ensure_scope_policy(db, scope, persona.key, default_mode=config.participation.default_mode)
        if policy.model_name == name:
            return f"当前已是{label}。"
        await update_scope_policy(
            scope.id, expected_revision=policy.revision, participation=policy.participation,
            persona_key=policy.persona_key, model_name=name,
        )
    return f"已切换为 {label}，下轮生效。"


@_commands("群聊模式", "llmchat participation", argument="requested")
async def participation_command(session: Session, requested: str = "") -> str:
    """查看或设置仅点名回应、连续对话、自然参与。"""
    if session.channel.type != ChannelType.TEXT:
        return "参与方式只用于群聊；私聊直接回应本人消息。"
    labels = PARTICIPATION_LABELS
    modes = {title: key for key, title in labels.items()}
    modes.update({"点名": "directed", "连续": "followup", "自然": "ambient"})
    requested = modes.get(requested, requested)
    if not requested:
        scope = await _existing_scope(session)
        async with get_session() as db:
            policy = await load_scope_policy(db, scope.id) if scope else None
        mode = policy.participation if policy else config.participation.default_mode
        return f"群聊模式：{labels[mode]}\n/群聊模式 点名｜连续｜自然"
    if requested not in labels:
        return "用法：/群聊模式 点名｜连续｜自然"
    if not await _is_superuser(session):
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


@_commands("新会话", "llmchat new")
async def new_session_command(session: Session) -> str:
    """开启新话题，保留长期记忆。"""
    if not await _is_superuser(session):
        return "权限不足：仅配置的超级用户可切换群聊会话。"
    scope = await get_or_create_scope(await resolve_scope_identity(session))
    async with persona_scope_lock(scope.id):
        persona = await resolve_scope_persona(config, scope.id)
        created = await _clean_session(scope, persona, "manual_new")
    await cancel_resumed_participant_turns(scope.id)
    return f"已创建新会话（#{created.sequence}，{persona.name}），不会继承上一话题。"


@_commands("续接会话", "llmchat handoff")
async def rollover_session_command(session: Session) -> str:
    """带着当前话题的交接摘要开启新会话。"""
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
        model_name=baseline.model_name,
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


@_commands("重置会话", "llmchat reset")
async def hard_reset_session_command(session: Session) -> str:
    """封存旧会话并重新开始。"""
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


@_commands("角色", "切换角色", "llmchat persona", argument="key")
async def persona_command(session: Session, key: str = "") -> str:
    """查看或切换当前角色。"""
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
        if await _is_superuser(session):
            lines.append("/角色 名称或角色键")
        return "\n".join(lines)
    if not await _is_superuser(session):
        return "权限不足：仅配置的超级用户可切换群聊角色。"
    if key not in config.persona.personas:
        matches = [k for k, definition in config.persona.personas.items() if definition.name == key]
        if len(matches) > 1:
            return "有同名角色，请用 /角色 查看并指定角色键。"
        if matches:
            key = matches[0]
    try:
        persona = resolve_persona(config.persona, key)
        if persona.reference_image and resolve_self_reference_image(persona.reference_image) is None:
            return "角色参考图当前不可用，未切换角色。请检查配置。"
    except ValueError:
        return "角色不存在或配置无效，用 /角色 查看可用角色。"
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


@_commands("会话")
async def current_session_command(session: Session) -> str:
    """查看当前角色、下轮模型和话题。"""
    scope = await _existing_scope(session)
    if scope is None:
        return await session_command(session)
    async with persona_scope_lock(scope.id):
        persona = await resolve_scope_persona(config, scope.id)
        model = ChatModels(config).effective(await _selected_model(scope))
        current = await get_active_session(scope.id)
    topic = f"会话 #{current.sequence} · {current.turn_count} 轮" if current else "当前没有活动会话"
    return f"{topic}\n{persona.name} · {model.label if model else '没有可用的聊天模型'}"


@_commands("会话详情", "llmchat session")
async def session_command(session: Session) -> str:
    """查看当前话题、角色、模型与用量。"""
    scope = await _existing_scope(session)
    choice = ChatModels(config).effective(await _selected_model(scope))
    model_line = f"聊天模型：{choice.label if choice else '不可用'}"
    if scope is None:
        return f"当前没有活动会话\n当前角色：{resolve_persona(config.persona).name}\n{model_line}"
    async with persona_scope_lock(scope.id):
        selected = await resolve_scope_persona(config, scope.id)
        current = await get_active_session(scope.id)
        if current is None:
            return f"当前没有活动会话\n当前角色：{selected.name}\n{model_line}"
        historic = await session_persona(current.id)
        usage = await session_usage(current.id)
        context = await session_context_summary(current.id)
    statuses = {"active": "活动中", "closed": "已关闭", "sealed": "已封存"}
    lines = [
        f"会话：#{current.sequence}",
        f"当前选择角色：{selected.name}",
        f"会话角色：{historic['name'] if historic else '未记录（历史会话）'}",
        model_line,
        *([f"会话原模型：{current.model_name}"] if choice and current.model_name != choice.name else []),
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
