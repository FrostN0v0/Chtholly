"""Database-ready product cutover and hot-reload-safe factual memory startup."""

from __future__ import annotations

from typing import Annotated
import asyncio

from launart import Launart
from arclet.entari import Ready, plugin, plugin_config
from arclet.entari.core import on_stage
from arclet.entari.logger import log
from arclet.entari.event.plugin import PluginLoadedSuccess
from graia.amnesia.builtins.sqla import SqlalchemyService
from entari_plugin_database import wait_for_migration

from .config import LLMChatConfig
from .questions import initialize_question_store
from .agent_migration import migrate_legacy_agent_events
from .memory.worker import resume_memory_extractions
from .image_resources import initialize_image_resource_store
from .session_manager import migrate_turn_origin_columns
from .message_images.cache import MessageImageCache
from .product_migration import initialize_product_store
from .conversation_journal.store import initialize_journal_store

_LOGGER = log.wrapper("[llm_chat.agent]")
_CONFIG = plugin_config(LLMChatConfig)
_INITIALIZE_LOCK = asyncio.Lock()
_initialized = False


async def initialize_agent_store() -> None:
    global _initialized
    async with _INITIALIZE_LOCK:
        if _initialized:
            return
        await wait_for_migration()
        await migrate_turn_origin_columns()
        await initialize_journal_store()
        await initialize_image_resource_store()
        await MessageImageCache().initialize()
        await initialize_question_store()
        imported = await migrate_legacy_agent_events()
        migrated = await initialize_product_store(_CONFIG.persona.default_persona)
        await resume_memory_extractions(_CONFIG, _LOGGER.warning)
        _initialized = True
        if imported:
            _LOGGER.info(f"imported {imported} legacy conversation rows into agent sessions")
        if migrated:
            _LOGGER.info("migrated factual memory, scope permissions and contact credentials")


@plugin.listen(Ready, priority=-90)
async def initialize_agent_event_store(database: Annotated[SqlalchemyService, on_stage("blocking")]) -> None:
    await initialize_agent_store()


@plugin.listen(PluginLoadedSuccess)
async def resume_after_plugin_reload(event: PluginLoadedSuccess) -> None:
    if event.plugin_id.rsplit(".", 1)[-1] != "llm_chat":
        return
    try:
        database = Launart.current().get_component("database/sqlalchemy")
    except (LookupError, ValueError):
        return
    if database.status.blocking:
        await initialize_agent_store()
