"""Persona chat runtime entrypoint."""
# ruff: noqa: I001

import litellm
from arclet.entari import metadata
from arclet.entari import plugin, plugin_config
from arclet.entari.logger import log
from arclet.entari.plugin import PluginRole
from arclet.entari.plugin.model import Plugin

HELP_META = {"icon": "💬", "category": "互动"}

_LOGGER = log.wrapper("[llm_chat]")

plug = Plugin.current()


def _configure_litellm_logging() -> None:
    previous = litellm.suppress_debug_info
    litellm.suppress_debug_info = True

    def restore() -> None:
        if litellm.suppress_debug_info is True:
            litellm.suppress_debug_info = previous

    plugin.collect_disposes(restore)


if plug is not None and plug.module.__name__ == __name__:
    import channel_perception as channel_perception  # entari: plugin

    _configure_litellm_logging()
    from .delivery_audit import install_delivery_audit  # entari: package
    from .group_delivery import install_group_delivery  # entari: package

    plugin.collect_disposes(install_delivery_audit())
    plugin.collect_disposes(install_group_delivery())
    from .config import LLMChatConfig  # entari: package

    metadata(
        name="llm_chat",
        author=[{"name": "FrostN0v0"}],
        version="0.1.0",
        description="角色化聊天、事实记忆与媒体互动",
        role=PluginRole.NORMAL,
        config=LLMChatConfig,
    )
    from .conversation_journal.runtime import install_journal_observer  # entari: package
    from .questions.runtime import install_question_input_observer  # entari: package

    plugin.collect_disposes(install_journal_observer())
    plugin.collect_disposes(install_question_input_observer())
    from .group_stickers.runtime import install_group_stickers  # entari: package
    from .guardrails import guarded_model_call, install_guardrails  # entari: package
    from .operations import install_operations  # entari: package
    from .workspaces import install_workspaces  # entari: package

    product_config = plugin_config(LLMChatConfig)
    plugin.collect_disposes(install_guardrails(product_config))
    plugin.collect_disposes(install_operations(product_config, model_call=guarded_model_call))
    from .group_knowledge import runtime as runtime  # entari: package
    if product_config.media.stickers.groups:
        plugin.collect_disposes(install_group_stickers(product_config))
    plugin.collect_disposes(install_workspaces(product_config))
    from . import model_state_runtime as model_state_runtime  # entari: package

    from . import tool_runtime as tool_runtime  # entari: package
    from . import reminders as reminders  # entari: subplugin
    from . import chat_handler as chat_handler  # entari: package
    from arclet.entari import add_service
    from arclet.entari.event.lifespan import AccountUpdate
    from arclet.entari.scheduler import schedule, timer
    from .reminders.service import ReminderService  # entari: package

    tool_schema_snapshot = tool_runtime.get_registered_tool_schemas()

    reminder_service = add_service(ReminderService(chat_handler.config, tool_schemas=tool_schema_snapshot))
    plugin.collect_disposes(reminder_service.aclose)

    @plugin.listen(AccountUpdate)
    async def wake_reminders_for_account(event: AccountUpdate) -> None:
        reminder_service.account_update(event.account)

    @schedule(timer.every_seconds(5))
    async def wake_reminder_heartbeat() -> None:
        reminder_service.wake()

    from . import agent_command as agent_command  # entari: package
    from . import reminder_command as reminder_command  # entari: subplugin

    # Member conversations have their own input policy, including direct messages.
    member_input = f"{__name__}.member_input"
    plugin.package(member_input)
    if not plugin.load_plugin(member_input, config={"$filter": ""}):
        raise RuntimeError("Member input listener failed to load")

    from . import agent_runtime as agent_runtime  # entari: package
    from . import tag_runtime as tag_runtime  # entari: package
    from . import meme_webui as meme_webui  # entari: package
    from . import agent_webui as agent_webui  # entari: package
    from . import reminder_webui as reminder_webui  # entari: package

    from .tool_authorization import registration_is_active
    from entari_plugin_llm.tools import available_functions

    registered_names = sorted(
        binding.function.name for binding in available_functions.values() if registration_is_active(binding)
    )
    _LOGGER.info(f"registered LLM tools: {', '.join(registered_names) or '(none)'}")
