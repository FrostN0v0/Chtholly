"""Native self-service reminder controls for public chat and the user's own DM."""

from __future__ import annotations

import re
from uuid import uuid4
from datetime import timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from arclet.entari import Session, command
from arclet.alconna import Args
from arclet.entari.filter.parse import FilterPropagator
from arclet.entari.plugin.model import Plugin

from .reminders import store
from .member_command_identity import resolve_member_command_owner

# A separate command owner lets the same user's DM bypass the root's public-only
# chat filter. This owner registers commands only, never an automatic DM handler.
_owner = Plugin.current()
if _owner is not None and _owner.module.__name__ == __name__:
    _scope = getattr(_owner, "_scope", None)
    if _scope is not None:
        _scope.propagators[:] = [item for item in _scope.propagators if not isinstance(item, FilterPropagator)]

_TASK_REF = re.compile(r"reminder_[A-Za-z0-9_-]{8,64}\Z")
_STATES = {
    "active": "待提醒",
    "paused": "已暂停",
    "completed": "已完成",
    "cancelled": "已取消",
}
_ACTIONS = {
    "pause": (store.pause_task, "已暂停"),
    "resume": (store.resume_task, "已恢复"),
    "cancel": (store.cancel_task, "已取消"),
}
_INVALID_USER = "无法确认当前发送者，请从本人账号发送指令。"
_UNKNOWN_RESULT = "操作结果未确认，请先用 llmchat reminder list 查看，不要立即重试。"




def _short(value: object, limit: int = 96) -> str:
    cleaned = " ".join("".join(character if character.isprintable() else " " for character in str(value or "")).split())
    return cleaned[:limit] + ("…" if len(cleaned) > limit else "")


def _when(task: object) -> str:
    due = task.due_at.replace(tzinfo=timezone.utc) if task.due_at.tzinfo is None else task.due_at
    try:
        zone = ZoneInfo(str(task.timezone))
    except (ZoneInfoNotFoundError, ValueError, TypeError):
        zone = timezone.utc
    local = due.astimezone(zone)
    return f"{local:%Y-%m-%d %H:%M} {local:%z}"


def _line(task: object) -> str:
    return f"{task.task_ref} · {_STATES.get(task.status, '状态未知')} · {_when(task)} · {_short(task.goal)}"


def _operation_id() -> str:
    return f"reminder_command_{uuid4().hex}"


async def _confirmed(operation_id: str, action: str, task_ref: str | None = None) -> bool:
    """Resolve an uncertain store reply by reading its committed mutation, never replaying it."""
    try:
        mutation = await store.get_mutation(operation_id)
    except Exception:
        return False
    return mutation is not None and mutation.action == action and mutation.task_ref == task_ref


async def _change(session: Session, task_ref: str, action: str) -> str:
    owner = await resolve_member_command_owner(session)
    if owner is None:
        return _INVALID_USER
    if not _TASK_REF.fullmatch(task_ref.strip()):
        return "提醒编号格式无效；请从 llmchat reminder list 复制编号。"
    task_ref = task_ref.strip()
    task = await store.get_task(task_ref, **owner.task_scope())
    if task is None:
        return "未找到属于你的提醒；请用 llmchat reminder list 查看。"
    if action == "resume" and task.status != "paused":
        return "此提醒不在暂停状态；请先查看最新列表。"
    if action == "pause" and task.status != "active":
        return "此提醒不在待提醒状态；请先查看最新列表。"
    if action == "cancel" and task.status not in ("active", "paused"):
        return "此提醒已经结束；请先查看最新列表。"
    mutate, label = _ACTIONS[action]
    operation_id = _operation_id()
    try:
        updated = await mutate(
            task_ref,
            operation_id=operation_id,
            expected_revision=task.revision,
            **owner.task_scope(),
        )
    except store.ReminderNotFound:
        return "未找到属于你的提醒；请用 llmchat reminder list 查看。"
    except store.ReminderConflict:
        return "提醒状态已变化；请刷新列表后再操作。"
    except Exception:
        if await _confirmed(operation_id, action, task_ref):
            return f"{label}；请用 llmchat reminder list 查看当前状态。"
        return _UNKNOWN_RESULT
    return f"{label}：{_line(updated)}"




@command.on("llmchat reminder list {page}", args={"page": Args["page?", int]})
async def reminder_list(session: Session, page: int = 1) -> str:
    owner = await resolve_member_command_owner(session)
    if owner is None:
        return _INVALID_USER
    if not 1 <= page <= 50:
        return "页码应在 1 到 50 之间。"
    tasks = await store.list_tasks(**owner.task_scope(), limit=11, offset=(page - 1) * 10)
    header = "明确提醒（不随主动联系偏好关闭）"
    if not tasks:
        return header + ("\n本页暂无提醒。" if page > 1 else "\n暂无提醒。")
    lines = [header, f"提醒第 {page} 页：", *(_line(task) for task in tasks[:10])]
    if len(tasks) > 10:
        lines.append(f"更多提醒：llmchat reminder list {page + 1}")
    return "\n".join(lines)


@command.on("llmchat reminder pause {task_ref}", args={"task_ref": Args["task_ref", str]})
async def reminder_pause(session: Session, task_ref: str) -> str:
    return await _change(session, task_ref, "pause")


@command.on("llmchat reminder resume {task_ref}", args={"task_ref": Args["task_ref", str]})
async def reminder_resume(session: Session, task_ref: str) -> str:
    return await _change(session, task_ref, "resume")


@command.on("llmchat reminder cancel {task_ref}", args={"task_ref": Args["task_ref", str]})
async def reminder_cancel(session: Session, task_ref: str) -> str:
    return await _change(session, task_ref, "cancel")




__all__ = [
    "reminder_list",
    "reminder_pause",
    "reminder_resume",
    "reminder_cancel",
]
