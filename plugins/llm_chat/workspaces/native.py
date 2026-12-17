"""Bind workspace requests to the actual generation, native source, and member."""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, Any

from aiohttp import ClientError, ClientSession, ClientTimeout
from arclet.entari import File, MessageChain, Session
from arclet.entari.event.base import MessageCreatedEvent
from satori import ChannelType

from utils.topic_workspace.protocol import WorkspaceError, decode
from utils.topic_workspace.store import Job, WorkspaceKey

from ..agent_context import AgentAccessContext, current_agent_access, current_agent_access_is_live
from ..conversation_journal.projection import incoming_message_elements
from ..image_inputs import ImageInputError, current_image_inputs
from ..image_resources.restrictions import forbids_saving
from ..message_images.protocol import _live, _resource_kind
from ..steering import check_steer_boundary, current_steering
from ..web.policy import WebAccessError
from .settings import WorkspaceSettings

if TYPE_CHECKING:
    from .runtime import BeforeNotice, PrepareNotice, SendNotice

_NOTIFY = re.compile(r"(?:完成|结束|跑完|做完|有结果)(?:后|时)?[^。！？\n]{0,8}(?:通知|告诉|提醒|回报)|"
                     r"\bnotify\b[^.!?\n]{0,32}\b(?:finish(?:ed|es)?|completion|done)\b", re.I)
_GROUP_NOTICE = re.compile(r"本群|原群|这个群|群里|群聊|这里|\b(?:in this (?:chat|group)|back here)\b", re.I)
_PRIVATE_NOTICE = re.compile(r"私聊|私信|单独|\b(?:dm|direct message|privately)\b", re.I)
_PUBLIC = re.compile(r"发布|公开|公网|外网|预览链接|分享链接|\bpublish\b|\bpublic\s+(?:link|preview|url)\b", re.I)
_RELAY = re.compile(r"委托|中继|子代理|子模型|\bdelegat(?:e|ion)\b|\bmodel relay\b", re.I)
_NEGATIVE = re.compile(r"不要|不必|不得|禁止|不能|别(?:通知|提醒|告诉|公开|发布|委托|中继)|\b(?:do\s+not|don't|never)\b", re.I)
_INLINE_FILE = re.compile(r"data:[\w.+-]+/[\w.+-]+;base64\Z", re.I | re.ASCII)
_FILE_REF = re.compile(r"file_([1-9][0-9]?)\Z")


def active_member(session: Session, settings: WorkspaceSettings) -> tuple[WorkspaceKey, AgentAccessContext, str, bool]:
    check_steer_boundary()
    access = current_agent_access()
    event = session.event
    if (
        access is None or not current_agent_access_is_live() or access.trigger_kind not in {"message", "question_answer"}
        or not isinstance(event, MessageCreatedEvent) or event.message is None or not event.message.id
        or event.channel is None or event.user is None or str(event.user.id) != access.user_id
        or str(session.channel.id) != str(event.channel.id) or access.scope_id < 1 or access.session_id < 1
    ):
        raise WorkspaceError("Workspaces are available only to a member in their current live chat topic")
    group = event.channel.type != ChannelType.DIRECT
    if group:
        group_id = str(event.guild.id) if event.guild is not None else str(event.channel.id)
        if group_id not in settings.allowed_groups:
            raise WorkspaceError("This group has not enabled workspace execution")
    return WorkspaceKey(str(session.account.platform), str(session.account.self_id), str(event.channel.id),
                        access.scope_id, access.session_id, access.user_id), access, str(event.message.id), group


def related_sources(session: Session, root: str) -> tuple[str, ...]:
    steering = current_steering()
    if steering is None or not steering.owns(session):
        return ()
    return tuple(dict.fromkeys(
        str(message.id) for item in steering.inputs
        if not item.collaborator and (message := item.session.event.message) is not None
        and message.id and str(message.id) != root
    ))


def permitted(access: AgentAccessContext, operation: str, *, group: bool = False) -> bool:
    request = access.authorized_work or access.raw_user_text
    pattern = {"notification": _NOTIFY, "publication": _PUBLIC, "relay": _RELAY}[operation]
    for part in re.split(r"[。！？.!?\n]", request):
        if not pattern.search(part) or _NEGATIVE.search(part):
            continue
        if operation == "notification" and (
            (group and (not _GROUP_NOTICE.search(part) or _PRIVATE_NOTICE.search(part)))
            or (not group and _GROUP_NOTICE.search(part))
        ):
            continue
        return True
    return False


def completion_notice(session: Session, source: str, group: bool) -> PrepareNotice:
    """Capture a live host session only for this explicitly requested notice."""
    async def prepare(job: Job) -> SendNotice | None:
        if (
            job.native_message != source or job.owner.platform != str(session.account.platform)
            or job.owner.account != str(session.account.self_id) or job.owner.channel != str(session.channel.id)
            or not _live(session.account)
        ):
            return None
        channel = await session.channel_get(job.owner.channel)
        if str(channel.id) != job.owner.channel or (channel.type != ChannelType.DIRECT) != group:
            return None
        state = {"succeeded": "已完成", "failed": "失败", "timed_out": "已超时"}[job.status]
        payload = MessageChain(f"工作区作业（{job.ref[-8:]}）{state}。")

        async def send(before_start: BeforeNotice) -> bool:
            async def validate() -> None:
                if not _live(session.account):
                    raise WorkspaceError("The original Bot account is no longer online")
                await before_start()

            if group:
                from ..group_delivery import send_guarded_group_output

                return await send_guarded_group_output(session, payload, before_start=validate)
            await validate()
            return bool(await session.send(payload))

        return send

    return prepare


async def material_bytes(session: Session, access: AgentAccessContext, ref: str, limit: int) -> bytes:
    if forbids_saving(access.authorized_work or access.raw_user_text):
        raise WorkspaceError("This turn did not authorize storing its material")
    if file_match := _FILE_REF.fullmatch(ref):
        elements, _ = incoming_message_elements(session.event.message)
        files = [element for element in elements if isinstance(element, File)]
        index = int(file_match.group(1)) - 1
        if index < len(files):
            return await _native_file(session.account, files[index].src, limit)
    else:
        images = current_image_inputs()
        try:
            if images is not None and images.view(ref)["source"] == "direct":
                snapshot = await images.resolve(session, ref, purpose="inspect")
                if not snapshot.no_save and len(snapshot.data) <= limit:
                    return snapshot.data
        except ImageInputError:
            pass
    raise WorkspaceError("This material is unavailable, restricted, or larger than the workspace allows")


async def _native_file(account: Any, source: str, limit: int) -> bytes:
    if not isinstance(source, str) or not source:
        raise WorkspaceError("The attached file has no usable data")
    try:
        if source.startswith("base64://"):
            return decode(source[9:], limit)
        if source.startswith("data:"):
            header, separator, data = source.partition(",")
            if separator and _INLINE_FILE.fullmatch(header):
                return decode(data, limit)
        elif _resource_kind(account, source) == "proxy":
            endpoint, base = account.ensure_url(source), account.config.api_base
            if (endpoint.origin() == base.origin() and endpoint.path.startswith(base.path.rstrip("/") + "/proxy/")
                    and endpoint.user is None and endpoint.password is None):
                async with ClientSession(timeout=ClientTimeout(total=8), trust_env=False, auto_decompress=False) as client:
                    async with client.get(endpoint, allow_redirects=False, headers={"Accept-Encoding": "identity"}) as response:
                        if 200 <= response.status < 300 and (response.content_length is None or response.content_length <= limit):
                            data = bytearray()
                            async for chunk in response.content.iter_chunked(65536):
                                if len(data) + len(chunk) > limit:
                                    raise ValueError("file exceeds quota")
                                data.extend(chunk)
                            return bytes(data)
    except (ClientError, OSError, ValueError, WebAccessError):
        raise WorkspaceError("The attached file could not be loaded within the workspace limit") from None
    raise WorkspaceError("Only inline or native account-proxied attachments from this turn can be uploaded")
