"""Durable scoped image identifiers; generation capabilities stay in ImageInputs."""

from . import models as models
from .store import (
    ImageResourceError,
    save_snapshot,
    list_resources,
    acquire_resource,
    load_message_image,
    resources_for_task,
    resources_for_turn,
    bind_resources_to_task,
    restore_required_resources,
    initialize_image_resource_store,
)
from .tools import register_image_resource_tools

__all__ = [
    "ImageResourceError",
    "acquire_resource",
    "list_resources",
    "save_snapshot",
    "load_message_image",
    "resources_for_task",
    "resources_for_turn",
    "bind_resources_to_task",
    "initialize_image_resource_store",
    "register_image_resource_tools",
    "restore_required_resources",
]
