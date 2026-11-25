"""Stage native section diffs against one template-preserving configuration set."""

from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass
from typing import Any
from collections.abc import Callable
import entari_webui_config_ops as config_ops

from arclet.entari.config.file import EntariConfig

from utils.webui_config_core import prepare_config
from utils.webui_config_core.file_set import ConfigSetSnapshot, capture_config_set

from utils.webui_config_core.native_source import clone_saved_config, serialize_config
from utils.webui_config_core.templates import interpolate_config_values


@dataclass(frozen=True)
class StagedConfig:
    config: EntariConfig
    before: ConfigSetSnapshot
    candidate: ConfigSetSnapshot






def stage_config(
    live: EntariConfig,
    section: str,
    value: object | Callable[[Any], object],
    *,
    mutate: bool,
    snapshot: ConfigSetSnapshot | None = None,
) -> StagedConfig:
    from entari_plugin_webui.services import config_service

    before = snapshot if snapshot is not None else capture_config_set(live.path, env_vars=live.env_vars)
    clone = clone_saved_config(live, before)
    original = deepcopy(clone.data)
    raw = config_service.read_section(clone, section)
    desired = value(deepcopy(raw)) if mutate and callable(value) else value
    desired = {} if desired is None else desired
    desired = config_service.strip_section_defaults(
        section, raw, desired, resolved=interpolate_config_values(raw, live.env_vars)
    )
    target, _, _ = config_service._target_for(clone, section)
    config_ops.apply_ops(target, config_ops.diff(raw, desired).ops)
    prepared = prepare_config(clone.data, original, live.env_vars)
    config_ops.apply_ops(clone.data, config_ops.diff(clone.data, prepared).ops)
    return StagedConfig(clone, before, serialize_config(live, before, clone.data))
