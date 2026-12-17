"""Bounded discovery through the same live projection used by help."""

from arclet.entari.plugin.model import PluginDispatcher

from utils.capability_catalog import collect_capabilities

from ..core.types import JSONType
from ..product_skills import product_skills
from ..tool_authorization import registration_is_active, tool_is_authorized
from ..tool_policy import current_tool_execution
from ._registration import register_tool


def register_list_capabilities(dispatcher: PluginDispatcher[JSONType]):
    async def list_capabilities(query: str = "", offset: int = 0, limit: int = 12) -> dict[str, JSONType]:
        """Discover current commands, authorized tools and read-only Skills without executing them.

        Command permissions are checked by their native handlers, not granted by this catalog.
        Skill names are documentation, never executable capabilities. Page only as needed.

        Args:
            query (str): Optional name, purpose or usage search.
            offset (int): Zero-based result offset.
            limit (int): Number of results to return.
        """
        if offset < 0 or limit < 1:
            raise ValueError("Expected a non-negative offset and positive limit")
        execution = current_tool_execution()
        if execution is None or not execution.active or execution.tools is None:
            raise PermissionError("Capability discovery requires a live generation")
        tools = [binding for name, binding in execution.tools.items() if registration_is_active(binding) and tool_is_authorized(name)]
        rows = collect_capabilities(
            authorized_tools=tools,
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
