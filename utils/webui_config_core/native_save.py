"""Lifetime-owned CAS protection for native Entari bind and shutdown saves."""

from __future__ import annotations

from collections.abc import Callable
from copy import deepcopy
from pathlib import Path
from types import MethodType

from arclet.entari.config.file import EntariConfig

from .file_set import ConfigSetSnapshot, capture_config_set, commit_config_set
from .validation import ConfigValidationError

BASELINE_ATTRIBUTE = "_chtholly_config_set_baseline"
_SAVE_OWNERS: list[object] = []
_ORIGINAL_SAVE = None


def _controlled_save(self: EntariConfig, path=None, indent: int = 2, apply_schema: bool = False):
    from .native_source import serialize_config

    if path is not None and Path(path).resolve() != self.path.resolve():
        raise ConfigValidationError("Save-as requires the explicit migration command", code="source_changed")
    before = getattr(self, BASELINE_ATTRIBUTE, None)
    if not isinstance(before, ConfigSetSnapshot):
        raise ConfigValidationError("The native save has no trusted source baseline", code="stale_runtime")
    candidate = serialize_config(self, before, deepcopy(self.data), indent=indent, apply_schema=apply_schema)
    committed = commit_config_set(before, candidate)
    setattr(self, BASELINE_ATTRIBUTE, committed)
    self.save_flag = True


def install_save_guard() -> Callable[[], None]:
    """Every owner shares one guard; unloading an older owner cannot undo it."""
    global _ORIGINAL_SAVE

    live = EntariConfig.instance
    if not isinstance(getattr(live, BASELINE_ATTRIBUTE, None), ConfigSetSnapshot):
        setattr(live, BASELINE_ATTRIBUTE, capture_config_set(live.path, env_vars=live.env_vars))
    # Entari calls instance.save after plugin cleanup. Instance protection lives
    # as long as that instance; class-owner disposal must not expose writeback.
    live.save = MethodType(_controlled_save, live)
    if not _SAVE_OWNERS:
        _ORIGINAL_SAVE = EntariConfig.save
        EntariConfig.save = _controlled_save
    owner = object()
    _SAVE_OWNERS.append(owner)

    def dispose() -> None:
        if owner in _SAVE_OWNERS:
            _SAVE_OWNERS.remove(owner)
        if not _SAVE_OWNERS and EntariConfig.save is _controlled_save:
            EntariConfig.save = _ORIGINAL_SAVE

    return dispose
