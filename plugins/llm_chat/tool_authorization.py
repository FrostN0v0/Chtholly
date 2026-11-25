"""Authorize native registrations without owning their lifecycle or handlers."""

from __future__ import annotations

from typing import Any

from arclet.letoderea import Subscriber
from entari_plugin_llm.runtime import ToolExecutors
from entari_plugin_llm.tools import RegisteredTool, available_functions

from utils.capability_catalog import registered_tool_is_active
from .agent_context import current_agent_access
from .member_continuation import current_dialogue_control
from .core.workshop_records import WORKSHOP_TOOLS

_SCHEDULED_ALLOWED_TOOLS = frozenset(
    {
        "reminder", "send_msg", "finish_turn", "prepare_image", "prepare_image_ref", "prepare_external_media",
        "prepare_audio", "prepare_merged_forward", "generate_image", "edit_image", "html2pic",
        "jinja2pic", "markdown2pic", "synthesize_speech", "get_channel_avatar", "inspect_image",
        "find_channel_participants", "read_channel_messages", "get_local_time", "list_image_resources",
        "list_prepared_media", "read_web_page", "web_search",
    }
)
_PARTICIPANT_REFERENCE_TOOLS = frozenset(
    {"get_channel_avatar", "inspect_image", "find_channel_participants", "read_channel_messages",
     "prepare_image_ref", "prepare_merged_forward", "send_msg"}
)
_IMAGE_REFERENCE_TOOLS = frozenset(
    {"edit_image", "generate_image", "inspect_image", "prepare_image_ref", "read_channel_messages", "tag_image"}
)


def register_product_tool(subscriber: Subscriber[Any]) -> None:
    """Mark this subscriber as a product tool; native registration owns disposal."""
    setattr(subscriber, "__llm_chat_product_tool__", True)
    from .product_skills import product_skills

    setattr(subscriber, "__llm_chat_authorize_tool__", tool_is_authorized)
    setattr(subscriber, "__llm_chat_catalog_skills__", product_skills)


def registration_is_active(registered: RegisteredTool) -> bool:
    """Check subscriber-ID identity and the original owner, never a replacement."""
    subscriber = registered.subscriber
    return bool(
        registered_tool_is_active(registered)
        and getattr(subscriber, "__llm_chat_product_tool__", False)
        and registered.function.external_execution is True
    )


def tool_is_authorized(name: str) -> bool:
    """Evaluate current input ownership and capabilities, not display identities."""
    access = current_agent_access()
    if name == "list_capabilities":
        return True
    if access is not None and access.trigger_kind not in {"message", "question_answer", "scheduled"}:
        return False
    if name == "call_plugin":
        from .tools.call_plugin import command_actor_is_authorized

        from utils.capability_catalog import allowed_command_capabilities

        if not command_actor_is_authorized():
            return False
        return any(
            registration_is_active(binding) and binding.function.name == name
            and allowed_command_capabilities(getattr(binding.subscriber, "__llm_chat_command_allowlist__", lambda: ())())
            for binding in available_functions.values()
        )
    if name == "ask":
        return bool(
            access is not None
            and access.trigger_kind == "message"
            and access.raw_user_text.strip()
        )
    if name in WORKSHOP_TOOLS:
        from .core.delivery import DeliveryError
        from .tools._workshop import authorized_workshop_actor

        try:
            authorized_workshop_actor()
        except DeliveryError:
            return False
        return True
    if access is not None and access.trigger_kind == "scheduled":
        if name not in _SCHEDULED_ALLOWED_TOOLS:
            return False
        if name != "reminder":
            return True
    if name != "reminder":
        return True
    return access is not None and bool(
        {"reminder", "reminder.manage", "reminder.resolve"} & access.capability_names
    )


def freeze_authorized_tools() -> dict[str, RegisteredTool]:
    """Capture actual authorized registrations once, before constructing tools."""
    return {
        registered.function.name: registered
        for registered in available_functions.values()
        if registration_is_active(registered) and tool_is_authorized(registered.function.name)
    }


def scope_turn_tool_arguments(executors: ToolExecutors) -> None:
    """Expose member continuation only while its owning turn is live."""
    if current_dialogue_control() is not None or (finish := executors.get("finish_turn")) is None:
        return
    # The Function is a shallow per-run copy; leave the shared registration untouched.
    function = finish[1]
    function.parameters = {
        **function.parameters,
        "properties": {name: value for name, value in function.parameters["properties"].items() if name != "continuation"},
        "required": [name for name in function.parameters.get("required", ()) if name != "continuation"],
    }


def validate_tool_arguments(name: str, arguments: dict[str, Any], parameters: dict[str, Any]) -> None:
    if arguments_have_private_references(name, arguments):
        raise ValueError("Invalid internal reference for this tool")
    properties = parameters.get("properties", {})
    if any(key not in properties for key in arguments) or any(
        key not in arguments for key in parameters.get("required", [])
    ):
        required = ", ".join(parameters.get("required", [])) or "none"
        allowed = ", ".join(properties) or "none"
        guidance = (
            f"Required top-level fields: {required}. Allowed top-level fields: {allowed}. "
            "Pass these fields directly, not inside an arguments wrapper."
        )
        if name == "send_msg":
            from .core.delivery import DeliveryRejected

            raise DeliveryRejected(f"Invalid arguments for send_msg. Nothing was sent. {guidance}")
        raise ValueError(f"Invalid arguments for this tool. {guidance}")


def arguments_have_private_references(name: str, arguments: dict[str, Any]) -> bool:
    """Exclude invalid private reference payloads from durable tool-start audits."""
    from .core.delivery import contains_internal_image_reference, contains_internal_participant_reference

    return bool(
        name not in _PARTICIPANT_REFERENCE_TOOLS and contains_internal_participant_reference(arguments)
        or name not in _IMAGE_REFERENCE_TOOLS and contains_internal_image_reference(arguments)
    )
