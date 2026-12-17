"""list_web_artifacts LLM tool implementation."""

from __future__ import annotations

from arclet.entari import Session
from arclet.letoderea import Subscriber
from arclet.entari.plugin.model import PluginDispatcher

from ._artifacts import (
    ArtifactToolContext,
    json_result,
    artifact_metadata,
    require_authorized_access,
)
from ..core.types import JSONType
from ._registration import register_tool
from ..core.tool_trace import record_tool_evidence


def register_list_web_artifacts(
    dispatcher: PluginDispatcher[JSONType],
    runtime: ArtifactToolContext,
) -> Subscriber[JSONType]:
    """Register owner/scope-bound active artifact listing."""

    async def list_web_artifacts(session: Session, limit: int = 10, offset: int = 0) -> str:
        """List active artifact revisions in the current scope.

        Find the relevant existing project/version when needed for the user's
        task, including follow-up changes, without a separate list command.
        Returns active versions newest first. Request the next page with the returned next_offset.
        Results contain references and metadata, not source content. Operators can manage other users
        only inside the current scope.
        """

        del session
        access = require_authorized_access()
        artifacts = await runtime.service.list_owned(access.owner, admin=access.is_operator, limit=limit, offset=offset)
        items = [artifact_metadata(artifact, include_hash=False) for artifact in artifacts]
        record_tool_evidence({"artifacts": items, "returned_count": len(items)})
        return json_result({"artifacts": items, "next_offset": offset + limit if len(items) == limit else None})

    return register_tool(dispatcher, list_web_artifacts)


__all__ = ["register_list_web_artifacts"]
