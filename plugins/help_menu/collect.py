"""Assemble help from actual live command, tool and native Skill registrations."""

from dataclasses import field, dataclass
from collections.abc import Mapping

from arclet.entari.plugin.model import Plugin, PluginRole

from utils.capability_catalog import active_plugins, collect_capabilities, plugin_root

DEFAULT_ICON = "🧩"
DEFAULT_CATEGORY = "其他"
HIDDEN_ROLES = {PluginRole.LIBRARY, PluginRole.UTILITY}
HIDDEN_ID_PREFIXES = ("entari.plugin.", ".")


@dataclass(slots=True, frozen=True)
class MenuEntry:
    name: str
    version: str | None
    description: str | None
    icon: str
    category: str
    commands: list[str] = field(default_factory=list)


def _help_meta(plug: Plugin) -> dict[str, str]:
    raw = getattr(plug.module, "HELP_META", None)
    if not isinstance(raw, Mapping):
        return {}
    return {key: value for key, value in raw.items() if isinstance(key, str) and isinstance(value, str)}


def collect_entries(
    *, show_hidden: bool = False, custom_icons: dict[str, str] | None = None,
) -> dict[str, list[MenuEntry]]:
    """Group live subplugin commands under their owner; discovery grants no authority."""
    custom_icons = custom_icons or {}
    grouped: dict[str, list[MenuEntry]] = {}
    plugins = active_plugins()
    capabilities = collect_capabilities()
    for plug in plugins:
        if plugin_root(plug, plugins) is not plug:
            continue
        meta = plug.metadata
        if meta is None or not show_hidden and (meta.role in HIDDEN_ROLES or plug.id.startswith(HIDDEN_ID_PREFIXES)):
            continue
        help_meta = _help_meta(plug)
        name = meta.name or plug.id
        category = help_meta.get("category", DEFAULT_CATEGORY)
        lines = []
        for capability in capabilities:
            if capability.plugin_id != plug.id:
                continue
            status = "可由模型请求" if capability.model else "模型未授权"
            if capability.direct:
                usage = capability.usage.splitlines()[0] if capability.usage else capability.name
                lines.append(f"{usage} · 可直接调用 / {status} · {capability.permission}")
                if capability.description:
                    lines.append(capability.description)
            else:
                lines.append(f"{capability.name} · {status} · {capability.description}")
        grouped.setdefault(category, []).append(MenuEntry(
            name=name, version=meta.version, description=meta.description,
            icon=custom_icons.get(name) or custom_icons.get(plug.id) or help_meta.get("icon") or meta.icon or DEFAULT_ICON,
            category=category, commands=lines,
        ))
    skill_rows = [row for row in capabilities if row.kind == "skill"]
    if skill_rows:
        category = "操作说明"
        grouped.setdefault(category, []).append(MenuEntry(
            name="模型操作说明", version=None,
            description="按当前可用工具选择的原生只读 Skills；说明不能授予权限，实际对话重新检查。",
            icon=DEFAULT_ICON, category=category,
            commands=[f"{row.name} · {row.description}" for row in skill_rows],
        ))
    for entries in grouped.values():
        entries.sort(key=lambda entry: entry.name)
    return dict(sorted(grouped.items(), key=lambda item: (item[0] == DEFAULT_CATEGORY, item[0])))
