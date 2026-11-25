"""Template-preserving native source serialization shared by every save path."""

from __future__ import annotations

from copy import deepcopy
from typing import Any
from pathlib import Path
from collections.abc import Mapping

from arclet.entari.config import file as config_file
from arclet.entari.config.file import EntariConfig
import entari_webui_config_ops as config_ops

from utils.webui_config_core.file_set import ConfigSetSnapshot, prepare_config_set

from utils.webui_config_core import ConfigValidationError, validate_config, restore_environment_templates




def canonical_plugins(raw: Mapping[str, Any]) -> dict[str, Any]:
    plugins = deepcopy(raw)
    if not isinstance(plugins, dict):
        raise ConfigValidationError("Plugin configuration must be an object", path="config.plugins")
    for raw_key in list(plugins):
        if not isinstance(raw_key, str):
            raise ConfigValidationError("Plugin keys must be strings", path="config.plugins")
        if raw_key.startswith("$"):
            continue
        value = plugins[raw_key]
        if not isinstance(value, dict):
            raise ConfigValidationError("Plugin configuration must be an object", path="config.plugins")
        key = raw_key.lstrip("~?")
        if key != raw_key:
            if key in plugins:
                raise ConfigValidationError("Plugin keys must be unique", path="config.plugins")
            del plugins[raw_key]
            plugins[key] = value
            value["$optional" if raw_key.startswith("?") else "$disable"] = True
    return plugins


def clone_saved_config(live: EntariConfig, snapshot: ConfigSetSnapshot) -> EntariConfig:
    """Project one captured set without reading a newer file generation."""
    clone = deepcopy(live)
    clone.path = snapshot.root
    clone._origin_data = deepcopy(snapshot.effective)
    clone.plugin = canonical_plugins(clone._origin_data.get("plugins", {}))
    clone._origin_data["plugins"] = clone.plugin
    clone._root_plugin_keys = {key for key, path in snapshot.plugin_sources.items() if path == snapshot.root}
    clone.plugin_extra_files = [str(path) for path in snapshot.files if path != snapshot.root]
    clone._records = {}
    return clone


def _preserve_plugin_keys(candidate: dict[str, Any], source: Mapping[str, Any]) -> None:
    body = candidate.get("entari", candidate)
    original = source.get("entari", source).get("plugins")
    plugins = body.get("plugins")
    if not isinstance(original, Mapping) or not isinstance(plugins, Mapping):
        return
    before, after = canonical_plugins(original), canonical_plugins(plugins)
    source_keys = {key.lstrip("~?"): key for key in original if not key.startswith("$")}
    restored = {}
    for raw_key, value in plugins.items():
        key = raw_key.lstrip("~?")
        old_key = source_keys.get(key)
        if old_key is not None and all(
            before[key].get(flag, False) == after[key].get(flag, False) for flag in ("$optional", "$disable")
        ):
            # Unchanged markers must not rename unrelated YAML nodes and discard their comments.
            raw_key, value = old_key, after[key]
            if old_key.startswith("?"):
                value.pop("$optional", None)
            elif old_key.startswith("~"):
                value.pop("$disable", None)
        restored[raw_key] = value
    body["plugins"] = restored


def render_source(
    cfg: EntariConfig,
    path: Path,
    data: Mapping[str, Any],
    indent: int,
    apply_schema: bool,
    *,
    source: Mapping[str, Any],
    original_content: bytes,
    plugin: str | None = None,
) -> bytes:

    # Only Core snapshots supply sources. Never re-read or interpolate here.
    origin = dict(source)
    if plugin is None and "entari" in origin:
        origin["entari"] = dict(data)
    else:
        origin = dict(data)
    if plugin is None:
        _preserve_plugin_keys(origin, source)
    restored = restore_environment_templates(origin, source, cfg.env_vars)
    if not isinstance(restored, dict):
        raise ConfigValidationError("Configuration must be an object")
    validate_config({"plugins": {plugin: restored}} if plugin is not None else restored, cfg.env_vars)
    document = deepcopy(source if isinstance(source, dict) else dict(source))
    operations = config_ops.diff(document, restored).ops
    if not operations:
        return original_content
    config_ops.apply_ops(document, operations)
    dumper = config_file._dumpers.get(path.suffix.lstrip("."))
    if dumper is None:
        raise ConfigValidationError("The configuration output format is not supported", code="unsupported_format")
    schema_file = f"{path.stem}.schema.json" if apply_schema else None
    try:
        text, _ = dumper(document, indent, schema_file)
        return text.encode("utf-8")
    except Exception:
        raise ConfigValidationError("The configuration could not be serialized", code="serialization_failed") from None


def serialize_config(live: EntariConfig, snapshot: ConfigSetSnapshot, data: dict[str, Any],
                     *, indent: int = 2, apply_schema: bool | None = None) -> ConfigSetSnapshot:
    """Render every existing source in memory; external bodies are plugin objects."""
    if apply_schema is None:
        apply_schema = live.basic.schema
    plugins = data.get("plugins", {})
    replacements: dict[Path, bytes] = {}
    root_data = deepcopy(data)
    root_plugins = root_data.setdefault("plugins", {})
    for value in root_plugins.values():
        if isinstance(value, dict):
            value.pop("$path", None)
            value.pop("$static", None)
    for key, path in snapshot.plugin_sources.items():
        if path == snapshot.root:
            continue
        if key not in plugins:
            from utils.webui_config_core import ConfigValidationError

            raise ConfigValidationError("External plugin sources cannot be removed by a normal save", code="source_changed")
        body = deepcopy(plugins[key])
        body.pop("$path", None)
        body.pop("$static", None)
        replacements[path] = render_source(
            live, path, body, indent, apply_schema,
            source=snapshot.files[path].document, plugin=key, original_content=snapshot.files[path].content,
        )
        root_plugins.pop(key, None)
    replacements[snapshot.root] = render_source(
        live, snapshot.root, root_data, indent, apply_schema,
        source=snapshot.files[snapshot.root].document, original_content=snapshot.files[snapshot.root].content,
    )
    candidate = prepare_config_set(snapshot, replacements)
    validate_config(candidate.effective, live.env_vars)
    return candidate
