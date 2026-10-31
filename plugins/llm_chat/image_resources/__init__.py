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
    available_message_images,
    restore_required_resources,
    available_message_images_batch,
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
    "available_message_images",
    "available_message_images_batch",
    "restore_required_resources",
]
