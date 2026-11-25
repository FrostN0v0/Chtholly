"""Safe native configuration-set saves and verified process application."""

from __future__ import annotations

from arclet.entari import plugin, metadata
from arclet.entari.plugin import PluginRole
from arclet.entari.plugin.model import Plugin

plug = Plugin.current()

if plug is not None:
    from fastapi import FastAPI
    from entari_plugin_server import get_asgi
    from arclet.entari.config.file import EntariConfig

    from .api import install_api
    from .control import file_digest
    from utils.webui_config_core.native_save import BASELINE_ATTRIBUTE, install_save_guard

    metadata(
        name="webui_config_apply",
        author=[{"name": "FrostN0v0"}],
        version="0.1.0",
        description="Native configuration-set CAS saves with health-verified restart",
        role=PluginRole.UTILITY,
    )
    app = get_asgi()
    if not isinstance(app, FastAPI):
        raise RuntimeError("Config apply requires entari-plugin-webui to own the FastAPI application")
    live = EntariConfig.instance
    baseline = getattr(live, BASELINE_ATTRIBUTE, None)
    running_sha256 = baseline.digest if baseline is not None else file_digest(live.path, env_vars=live.env_vars)
    plugin.collect_disposes(install_save_guard())
    plugin.collect_disposes(install_api(app, running_sha256))
