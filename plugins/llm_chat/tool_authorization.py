"""Authorize native registrations without owning their lifecycle or handlers."""

from __future__ import annotations

from typing import Any

from agno.tools import Function
from arclet.entari import Session
from arclet.letoderea import Subscriber
from entari_plugin_llm.runtime import ToolExecutors
from entari_plugin_llm.tools import RegisteredTool, available_functions

from utils.capability_catalog import registered_tool_is_active
from .agent_context import current_agent_access
from .core.workshop_records import WORKSHOP_TOOLS

_SCHEDULED_ALLOWED_TOOLS = frozenset(
    {
        "reminder", "send_msg", "prepare_image", "prepare_image_ref", "prepare_external_media",
        "prepare_audio", "prepare_merged_forward", "generate_image", "edit_image", "html2pic",
        "jinja2pic", "markdown2pic", "synthesize_speech", "get_channel_avatar", "inspect_image",
        "find_channel_participants", "read_channel_messages", "get_local_time", "list_image_resources",
        "list_prepared_media", "read_web_page", "web_search",
    }
)
_AUTONOMOUS_ALLOWED_TOOLS = (_SCHEDULED_ALLOWED_TOOLS - {"reminder"}) | {"finish_turn"}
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
            and "companion.ambient" not in access.capability_names
        )
    if access is not None and access.trigger_kind == "message" and "companion.ambient" in access.capability_names:
        return name in _AUTONOMOUS_ALLOWED_TOOLS and "send_msg" in access.capability_names
    if name in WORKSHOP_TOOLS:
        from .core.delivery import DeliveryError
        from .tools._workshop import authorized_workshop_actor

        try:
            authorized_workshop_actor()
        except DeliveryError:
            return False
        return True
    if access is not None and access.trigger_kind == "autonomous":
        return name in _AUTONOMOUS_ALLOWED_TOOLS and "send_msg" in access.capability_names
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


def _omit_arguments(function: Function, *names: str) -> None:
    # The per-run Function is a shallow copy; never change a shared registration in place.
    function.parameters = {
        **function.parameters,
        "properties": {name: value for name, value in function.parameters["properties"].items() if name not in names},
        "required": [name for name in function.parameters.get("required", ()) if name not in names],
    }


def scope_turn_tool_arguments(executors: ToolExecutors, session: Session | None) -> None:
    """Declare only live quote, continuation and engagement arguments to this run."""
    from .companion.dialogue_control import current_dialogue_control
    from .companion.participants import current_companion_participants

    registry = current_companion_participants()
    if (send := executors.get("send_msg")) is not None and (
        session is None or registry is None or not registry.has_reply_targets(session)
    ):
        _omit_arguments(send[1], "reply_to_ref")
    if (finish := executors.get("finish_turn")) is not None:
        if current_dialogue_control() is None:
            _omit_arguments(finish[1], "continuation", "engaged_speakers")
        elif session is None or registry is None or not registry.has_ambient_inputs(session):
            _omit_arguments(finish[1], "engaged_speakers")


def validate_tool_arguments(name: str, arguments: dict[str, Any], parameters: dict[str, Any]) -> None:
    if arguments_have_private_references(name, arguments):
        raise ValueError("Invalid internal reference for this tool")
    properties = parameters.get("properties", {})
    if name == "send_msg" and "reply_to_ref" in arguments and "reply_to_ref" not in properties:
        from .core.delivery import DeliveryRejected

        raise DeliveryRejected(
            "This run does not allow an explicit quote target in send_msg. Nothing was sent by this call. "
            "If default message attribution is appropriate, submit only the fields in the current schema."
        )
    if any(key not in properties for key in arguments) or any(
        key not in arguments for key in parameters.get("required", [])
    ):
        required = ", ".join(parameters.get("required", [])) or "none"
        allowed = ", ".join(properties) or "none"
        raise ValueError(
            f"Invalid arguments for this tool. Required top-level fields: {required}. "
            f"Allowed top-level fields: {allowed}. Pass these fields directly, not inside an arguments wrapper."
        )


def arguments_have_private_references(name: str, arguments: dict[str, Any]) -> bool:
    """Exclude invalid private reference payloads from durable tool-start audits."""
    from .core.delivery import contains_internal_image_reference, contains_internal_participant_reference

    image_arguments = (
        {key: value for key, value in arguments.items() if key != "reply_to_ref"}
        if name == "send_msg"
        else arguments
    )
    return bool(
        name not in _PARTICIPANT_REFERENCE_TOOLS and contains_internal_participant_reference(arguments)
        or name not in _IMAGE_REFERENCE_TOOLS and contains_internal_image_reference(image_arguments)
    )
