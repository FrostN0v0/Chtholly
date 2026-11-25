"""Bounded discovery through the same live projection used by help."""

from arclet.entari.plugin.model import PluginDispatcher

from utils.capability_catalog import collect_capabilities, command_is_active

from ..core.types import JSONType
from ..product_skills import product_skills
from ..tool_authorization import registration_is_active, tool_is_authorized
from ..tool_policy import current_tool_budget
from ._registration import register_tool


def register_list_capabilities(dispatcher: PluginDispatcher[JSONType]):
    async def list_capabilities(query: str = "", offset: int = 0, limit: int = 12) -> dict[str, JSONType]:
        """Discover current commands, authorized tools and read-only Skills without executing them.

        Command permissions are checked by their native handlers, not granted by this catalog.
        Skill names are documentation, never executable capabilities. Page only as needed.

        Args:
            query (str): Optional name, purpose or usage search.
            offset (int): Zero-based result offset.
            limit (int): Maximum results, between 1 and 20.
        """
        if not 0 <= offset <= 10000 or not 1 <= limit <= 20 or len(query) > 160:
            raise ValueError("Capability query exceeds its bounded window")
        budget = current_tool_budget()
        if budget is None or not budget.active or budget.tools is None:
            raise PermissionError("Capability discovery requires a live generation")
        tools = [binding for name, binding in budget.tools.items() if registration_is_active(binding) and tool_is_authorized(name)]
        command_tool = next((binding for binding in tools if binding.function.name == "call_plugin"), None)
        allowed = set(getattr(command_tool.subscriber, "__llm_chat_command_allowlist__", lambda: ())()) if command_tool else set()
        commands = [
            binding.name for binding in budget.commands or ()
            if binding.name in allowed and command_is_active(binding)
        ]
        rows = collect_capabilities(
            allowed_commands=commands, authorized_tools=tools,
            skills=product_skills(binding.function.name for binding in tools),
        )
        needle = query.strip().casefold()
        matches = [row for row in rows if not needle or needle in f"{row.name} {row.description} {row.usage}".casefold()]
        page = matches[offset:offset + limit]
        return {
            "items": [{
                "kind": row.kind, "name": row.name, "plugin": row.plugin_id,
                "description": row.description[:500], "usage": row.usage[:1000],
                "direct": row.direct, "model": row.model, "permission": row.permission,
            } for row in page],
            "next_offset": offset + len(page) if offset + len(page) < len(matches) else None,
        }

    return register_tool(dispatcher, list_capabilities)
