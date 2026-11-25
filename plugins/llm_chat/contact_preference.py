"""Member-owned autonomous contact preference, using the existing durable row/key."""
from __future__ import annotations
from uuid import uuid4
from .agent_context import current_agent_access
from .reminders import store
from .member_command_identity import resolve_member_command_owner

_INVALID_USER = "无法确认当前发送者，请从本人账号发送指令。"
_UNKNOWN_RESULT = "联系偏好操作结果未确认，请先用 llmchat contact 查看，不要立即重试。"


def _operation_id():
    return f"contact_preference_{uuid4().hex}"


async def _confirmed(operation_id, action, task_ref=None):
    try:
        mutation = await store.get_mutation(operation_id)
    except Exception:
        return False
    return mutation is not None and mutation.action == action and mutation.task_ref == task_ref


async def _pause_autonomous(owner):
    try:
        tasks = await store.list_tasks(**owner.task_scope(), statuses=("active",), limit=100)
    except Exception:
        return 0, True
    paused, uncertain = 0, False
    for task in tasks:
        if task.origin == "user":
            continue
        operation_id = _operation_id()
        try:
            await store.pause_task(task.task_ref, operation_id=operation_id,
                                   expected_revision=task.revision, **owner.task_scope())
        except (store.ReminderNotFound, store.ReminderConflict):
            uncertain = True
        except Exception:
            if await _confirmed(operation_id, "pause", task.task_ref):
                paused += 1
            else:
                uncertain = True
        else:
            paused += 1
    return paused, uncertain


async def set_contact_preference(session, enabled: bool) -> str:
    if current_agent_access() is not None:
        return "联系偏好只能由本人直接发送指令修改；管理员和模型不能代为同意私聊。"
    owner = await resolve_member_command_owner(session)
    if owner is None:
        return _INVALID_USER
    operation_id = _operation_id()
    try:
        await store.set_preference(operation_id=operation_id, account_id=owner.account_id,
                                   unified_user_id=owner.unified_user_id, enabled=enabled)
    except store.ReminderConflict:
        return "偏好状态已变化；请重新查询后再操作。"
    except Exception:
        if not await _confirmed(operation_id, "preference"):
            return _UNKNOWN_RESULT
    if enabled:
        return "已记录本人允许未来自主联系；仍须范围允许及原有目的地授权，已暂停任务不会自动恢复。"
    from .companion.runtime import current_companion_service
    runtime = current_companion_service()
    if runtime is not None:
        runtime.interrupt_input(session)
        await runtime.settle_input_fence(session)
    paused, uncertain = await _pause_autonomous(owner)
    result = "已关闭自主联系；明确委托的提醒和自然续聊保持原状态。"
    if paused:
        result += f"已暂停 {paused} 项自主提醒。"
    if uncertain:
        result += "部分自主提醒状态未确认，请用 llmchat reminder list 查看。"
    return result
