"""Optional workspace tools and one plugin-owned execution supervisor."""

from __future__ import annotations

import asyncio
import json
from typing import TYPE_CHECKING, Literal
from collections.abc import Awaitable, Callable

from arclet.entari import Session, local_data
from arclet.entari.event.base import MessageDeletedEvent
from arclet.entari.event.lifespan import Ready
from arclet.entari.logger import log
from arclet.letoderea import Scope
from utils.topic_workspace.protocol import WorkspaceError
from .settings import WorkspaceSettings

if TYPE_CHECKING:
    from arclet.entari.plugin.model import PluginDispatcher
    from utils.topic_workspace.store import Job

    from ..config import LLMChatConfig
    from ..core.types import JSONType
    from .runtime import WorkspaceRuntime

__all__ = ["WorkspaceSettings", "install_workspaces", "register_workspace_tools"]

_LOG = log.wrapper("[llm_chat.workspaces]")
_RUNTIME: WorkspaceRuntime | None = None


def install_workspaces(config: LLMChatConfig) -> Callable[[], Awaitable[None]]:
    """Return the async disposer; do not start resources when workspaces are disabled."""
    global _RUNTIME
    settings = config.workspaces
    if not settings.enabled:
        async def disabled() -> None:
            return None

        return disabled

    from entari_plugin_llm.config import get_model_config

    from utils.llm_model_core.completion import strict_generate

    from .runtime import WorkspaceRuntime

    async def complete(job: Job, prompt: str, files: list[str]) -> str:
        # Only the configured server-side model, never arbitrary providers and no model tools or chat context.
        model = get_model_config(settings.relay_model)
        if settings.relay_model not in (model.name, model.alias):
            raise WorkspaceError("The configured workspace relay model is unavailable")
        if job.language == "delegate":
            system = (
                'Produce one JSON object with keys "language" ("py" or "sh") and "source" (code). '
                "This program will run in a small isolated Linux workspace, offline and without host tools. "
                "Use only workspace files relevant to the requested task. Exact files available: "
                + json.dumps(files, ensure_ascii=True)[:4000]
            )
        else:
            system = "Respond to one task delegated by a bounded workspace program. No external tools are available."
        response = await strict_generate(model, system=system, messages=[{"role": "user", "content": prompt}],
                                         timeout=18, max_tokens=2048)
        return response.content.strip() if isinstance(response.content, str) else ""

    runtime = WorkspaceRuntime(settings, local_data.get_data_dir("llm_chat") / "workspaces", complete, _LOG.warning)
    _RUNTIME = runtime
    scope = Scope.of()

    startup: asyncio.Task[None] | None = None

    async def start() -> None:
        try:
            await runtime.start()
        except (WorkspaceError, OSError) as error:
            _LOG.warning(str(error))

    async def ready() -> None:
        nonlocal startup
        if startup is None:
            startup = asyncio.create_task(start(), name="llm-chat-workspace-startup")

    async def deleted(event: MessageDeletedEvent) -> None:
        if event.channel is not None and event.message is not None and event.message.id:
            await runtime.withdraw(str(event.account.platform), str(event.account.self_id), str(event.channel.id),
                                   str(event.message.id))

    scope.register(ready, event=Ready)
    scope.register(deleted, event=MessageDeletedEvent, priority=-1940)

    async def dispose() -> None:
        global _RUNTIME

        if _RUNTIME is runtime:
            _RUNTIME = None
        disposals = scope.dispose()
        if disposals:
            await asyncio.gather(*disposals, return_exceptions=True)
        if startup is not None:
            await startup
        await runtime.close()

    return dispose


def _service() -> WorkspaceRuntime:
    if _RUNTIME is None or _RUNTIME.closed:
        raise WorkspaceError("The Linux workspace service is not installed")
    return _RUNTIME


def _json(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def register_workspace_tools(dispatcher: PluginDispatcher[JSONType], config: LLMChatConfig) -> list[str]:
    settings = config.workspaces
    if not settings.enabled:
        return []

    from ..tools._registration import register_tool
    from .native import active_member, completion_notice, material_bytes, permitted, related_sources

    async def workspace_submit(session: Session, language: Literal["sh", "py"], source: str, timeout_seconds: int = 0,
                               service_port: int = 0, relay: bool = False, notify: bool = False) -> str:
        """Queue a shell or Python job in this member's current topic and return a job reference.

        Files stay in the topic workspace within its quota; the job has no Internet or host tools.
        Set service_port only for a foreground HTTP server on an approved loopback port.
        Set relay only if the user authorizes the scoped server model (stdin to workspace-relay).
        Set notify only when the user explicitly asks for a status-only completion notice in this chat.
        A zero timeout uses the configured deadline, including time in queue.
        """
        runtime = _service()
        owner, access, native_message, group = active_member(session, settings)
        if language not in {"sh", "py"}:
            raise WorkspaceError("Workspace jobs accept only sh or py")
        if relay and not permitted(access, "relay"):
            raise WorkspaceError("The current request has not authorized model relay")
        if notify and not permitted(access, "notification", group=group):
            raise WorkspaceError("The current request has not authorized a completion notice")
        notice = completion_notice(session, native_message, group) if notify else None
        return _json(await runtime.submit(owner, source, language, service_port, relay, timeout_seconds,
                                          native_message, notice, source_messages=related_sources(session, native_message)))

    async def workspace_delegate(session: Session, task: str, timeout_seconds: int = 0, notify: bool = False) -> str:
        """Delegate an explicitly requested task to an authorized model and execute one offline program.

        The delegate has one model call, no Bot tools or chat history. Its program can use only this topic's
        files and shell/Python. Returns a job reference, not a finished result.
        """
        runtime = _service()
        owner, access, native_message, group = active_member(session, settings)
        if not permitted(access, "relay"):
            raise WorkspaceError("The current request has not authorized a delegated model")
        if notify and not permitted(access, "notification", group=group):
            raise WorkspaceError("The current request has not authorized a completion notice")
        notice = completion_notice(session, native_message, group) if notify else None
        return _json(await runtime.submit(owner, task, "delegate", 0, True, timeout_seconds, native_message, notice,
                                          source_messages=related_sources(session, native_message)))

    async def workspace_status(session: Session, job_ref: str = "", source_paths: list[str] | None = None) -> str:
        """Read your job status, output and history, or list the latest jobs in your current topic.

        With source_paths and no job_ref, return only those files from your current workspace snapshot
        in the source_files format accepted by publish_web_preview. Never publish private data.
        """
        owner, _, _, _ = active_member(session, settings)
        runtime = _service()
        if source_paths is not None:
            if job_ref:
                raise WorkspaceError("Select either an exact job or current workspace files")
            return _json(await runtime.source_files(owner, source_paths))
        return _json(await runtime.status(owner, job_ref))

    async def workspace_cancel(session: Session, job_ref: str) -> str:
        """Cancel this member's exact queued or running job in the current topic."""
        owner, _, _, _ = active_member(session, settings)
        return _json(await _service().cancel(owner, job_ref))

    async def workspace_upload(session: Session, material_ref: str, path: str) -> str:
        """Store a file attached to the current message (file_1, file_2, ...) or an original current image_ref.

        Use a relative workspace filename. No URLs, host paths, previous-turn refs, or pasted data are accepted.
        """
        runtime = _service()
        owner, access, original, _ = active_member(session, settings)
        data = await material_bytes(session, access, material_ref, runtime.capacity)
        current, _, current_message, _ = active_member(session, settings)
        if current != owner or current_message != original:
            raise WorkspaceError("The source material is no longer authorized for this turn")
        await runtime.upload(owner, path, data)
        return _json({"stored": path, "bytes": len(data)})

    async def workspace_publish(session: Session, job_ref: str, ttl_seconds: int = 120) -> str:
        """Issue a short-lived share link for the approved port of this member's live service, on a separate domain.

        Use only when the user explicitly asks to publish. Anyone with the returned link can connect until expiry
        or revocation; never share more widely than the user requested.
        """
        owner, access, _, _ = active_member(session, settings)
        if not permitted(access, "publication"):
            raise WorkspaceError("The current request has not authorized public workspace access")
        return _json(await _service().publish(owner, job_ref, ttl_seconds))

    async def workspace_revoke(session: Session, job_ref: str) -> str:
        """Revoke the share link for this member's exact workspace job without stopping the job."""
        owner, _, _, _ = active_member(session, settings)
        return _json(await _service().revoke(owner, job_ref))

    tools = (workspace_submit, workspace_delegate, workspace_status, workspace_cancel, workspace_publish,
             workspace_revoke, workspace_upload)
    for tool in tools:
        register_tool(dispatcher, tool)
    return [tool.__name__ for tool in tools]
