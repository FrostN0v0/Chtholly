"""Require native WebUI password authentication for confidential read-only views."""

from arclet.entari import Plugin, Startup

_owner = Plugin.current()


def register_password_authentication() -> None:
    import entari_plugin_webui as webui  # entari: plugin
    from entari_plugin_webui.config import Config
    from arclet.entari.config.action import Proxy
    from entari_plugin_webui.api.deps import get_session_store
    from entari_plugin_webui.core.session import SessionStore
    from entari_plugin_webui.core.security import (
        hash_password,
        is_local_mode,
        set_local_mode,
        is_hashed_password,
    )

    def require_password(*, startup: bool = False) -> None:
        password = webui.webui_config.password
        if not password:
            raise RuntimeError("Plugin workshop requires an explicitly configured WebUI password")
        # Never promote cookies created by passwordless login into administrator sessions.
        if is_local_mode() and get_session_store().count():
            if not startup:
                raise RuntimeError("Restart the Bot to invalidate existing passwordless WebUI sessions")
            # Discard sessions issued before the upstream startup mode settles.
            webui._session_store = SessionStore(ttl=webui.webui_config.session_ttl)
        if not is_hashed_password(password):
            runtime = webui.webui_config
            if isinstance(runtime, Proxy):
                # Entari's bound proxy persists assignments; its model owns runtime-only state.
                runtime = vars(runtime).get("_Proxy__origin")
            if not isinstance(runtime, Config):
                raise RuntimeError("Unsupported WebUI runtime configuration binding")
            runtime.password = hash_password(password)
        set_local_mode(False)

    require_password()
    if _owner is None:
        raise RuntimeError("Workshop authentication requires its native plugin owner")

    @_owner.dispatch(Startup).register(priority=200)
    def enforce_password_after_webui_startup() -> None:
        # Upstream startup unconditionally enables passwordless mode for loopback hosts.
        require_password(startup=True)
