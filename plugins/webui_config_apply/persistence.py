"""Publish detached native configuration after a complete file-set CAS."""

from __future__ import annotations

from arclet.entari.config.file import EntariConfig

from utils.webui_config_core.file_set import (
    ConfigSetSnapshot, ConfigSetConflict, ConfigSetRecoveryError, capture_config_set, commit_config_set, restore_config_set,
)
from utils.webui_config_core.native_save import BASELINE_ATTRIBUTE

_PERSISTENCE_FIELDS = (
    "_origin_data", "plugin", "_records", "_plugin_names", "plugin_prefixes",
    "prelude_plugin", "plugin_extra_files", "_root_plugin_keys", "_extra_stems",
)


def publish_candidate(live: EntariConfig, candidate: EntariConfig, snapshot: ConfigSetSnapshot) -> None:
    for field in _PERSISTENCE_FIELDS:
        setattr(live, field, getattr(candidate, field))
    setattr(live, BASELINE_ATTRIBUTE, snapshot)
    live.save_flag = True


def persist_candidate(live: EntariConfig, candidate: EntariConfig, before: ConfigSetSnapshot,
                      after: ConfigSetSnapshot, *, publish: bool) -> ConfigSetSnapshot:
    # Core releases the disk lock before returning. Runtime awaits and root stop
    # must never occur within this lock's lifetime.
    committed = commit_config_set(before, after)
    live.save_flag = True
    try:
        candidate.save_flag = False
        candidate.reload(force=True)
        observed = capture_config_set(committed.root, policy=committed.policy, state_dir=committed.state_dir, env_vars=live.env_vars)
        if observed.digest != committed.digest or any(
            observed.files[path].metadata != source.metadata for path, source in committed.files.items()
        ):
            raise ConfigSetConflict()
    except BaseException:
        try:
            restore_config_set(before, committed)
        except Exception:
            raise ConfigSetRecoveryError() from None
        raise
    if publish:
        publish_candidate(live, candidate, committed)
    return committed
