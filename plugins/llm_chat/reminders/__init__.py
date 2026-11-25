"""Persistent reminder storage and the utility-owned native reminder tool."""

from .tool import (
    REMINDER_REQUEST_ADAPTER,
    ListReminders,
    CancelReminder,
    CreateReminder,
    UpdateReminder,
    ResolveReminder,
    ReminderRequestBody,
    reminder,
    register_reminder_tools,
    validate_reminder_request,
    reminder_request_json_schema,
)
from .store import (
    ReminderClaim,
    ReminderConflict,
    ReminderNotFound,
    get_task,
    list_tasks,
    pause_task,
    cancel_task,
    create_task,
    resume_task,
    update_task,
    get_mutation,
    recover_stale,
    try_claim_due,
    finalize_claim,
    get_preference,
    set_preference,
    record_confirmed,
    get_wakeup_history,
    finalize_occurrence,
    record_model_started,
    record_external_started,
    record_confirmed_receipt,
    record_transport_started,
)
from .runtime import (
    ReminderDecision,
    reminder_decision_scope,
    current_reminder_decision,
    propose_reminder_decision,
)

# Entari imports this package as a real utility subplugin from the llm_chat
# root. Direct imports in tests and storage workers do not create an owner.
try:
    from arclet.entari import metadata
    from arclet.entari.plugin import PluginRole
    from arclet.entari.plugin.model import Plugin

    _owner = Plugin.current()
except (ImportError, LookupError):
    _owner = None

if _owner is not None and _owner.module.__name__ == __name__:
    from .tool import register_reminder_tools as _register_reminder_tools
    from ..tools._registration import create_tool_dispatcher

    metadata(
        name="llm_chat_reminders",
        author=[{"name": "FrostN0v0"}],
        version="0.1.0",
        description="Host-bound persistent reminder management for llm_chat.",
        role=PluginRole.UTILITY,
    )
    _dispatcher = create_tool_dispatcher("reminder_tools")
    _register_reminder_tools(_dispatcher)


__all__ = [
    "CancelReminder",
    "CreateReminder",
    "ListReminders",
    "REMINDER_REQUEST_ADAPTER",
    "ReminderClaim",
    "ReminderConflict",
    "ReminderDecision",
    "ReminderNotFound",
    "ReminderRequestBody",
    "ResolveReminder",
    "UpdateReminder",
    "cancel_task",
    "create_task",
    "current_reminder_decision",
    "finalize_claim",
    "finalize_occurrence",
    "get_mutation",
    "get_preference",
    "get_wakeup_history",
    "get_task",
    "list_tasks",
    "pause_task",
    "propose_reminder_decision",
    "record_confirmed",
    "record_confirmed_receipt",
    "record_external_started",
    "record_model_started",
    "record_transport_started",
    "recover_stale",
    "register_reminder_tools",
    "reminder",
    "reminder_decision_scope",
    "reminder_request_json_schema",
    "resume_task",
    "set_preference",
    "try_claim_due",
    "update_task",
    "validate_reminder_request",
]
