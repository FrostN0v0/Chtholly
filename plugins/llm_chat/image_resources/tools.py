"""Native model tools for scoped work assets, not the meme collection."""

from typing import cast

from arclet.entari import Session
from arclet.letoderea import Subscriber
from arclet.entari.plugin.model import PluginDispatcher

from .store import list_resources, acquire_resource
from ..core.types import JSONType
from ..tools._registration import register_tool


def register_image_resource_tools(dispatcher: PluginDispatcher[JSONType]) -> dict[str, Subscriber[JSONType]]:
    async def list_image_assets(session: Session, limit: int = 20) -> JSONType:
        """List this actor's durable image work assets in the current conversation.

        This is not the meme catalog and caching never means collection or delivery.
        resource_ref is only an identifier. Call acquire_image_resource to authorize
        it against current source visibility/revision and obtain a fresh image_ref.
        Deleted, edited, no-save, expired and other actors' assets are unavailable.
        """
        return cast(JSONType, {"assets": await list_resources(session, limit=limit)})

    async def acquire_image_resource(session: Session, resource_ref: str) -> JSONType:
        """Reauthorize a listed resource and acquire its original bytes this generation.

        Returns a NEW image_ref for inspect_image, edit_image, reference_image_refs,
        prepare_image_ref or, when collection_allowed, tag_image. Does not prepare
        delivery, revive old media_ref/image_ref, download a protocol URL or grant
        source permissions. Missing requested resources must not be silently replaced
        by text-only generation; explain unavailability or ask for a replacement.
        """
        return cast(JSONType, await acquire_resource(session, resource_ref))

    return {
        "list_image_assets": register_tool(dispatcher, list_image_assets),
        "acquire_image_resource": register_tool(dispatcher, acquire_image_resource),
    }
