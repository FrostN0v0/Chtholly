"""Open exact native attachments from authorized messages."""

from __future__ import annotations

import re
import base64
from typing import TYPE_CHECKING, Any
from dataclasses import dataclass
from urllib.parse import unquote, urlsplit
from collections.abc import Mapping, Callable, Iterable, Sequence

from satori import File, MessageObject
from satori.element import Custom, Element

from utils.satori_accounts import is_onebot

from ..web.policy import WebAccessError
from ..image_resources.restrictions import forbids_saving
from ..core.image_source import IMAGE_FETCH_TIMEOUT, IMAGE_FETCH_MAX_BYTES, fetch_image_bytes
from ..web.content_http import fetch_public

if TYPE_CHECKING:
    from arclet.entari import Session

_FILE_ID = re.compile(r"/?[A-Za-z0-9_+=.-]{1,240}")
_MAX_ATTACHMENTS = 12
_WRAPPERS = frozenset({"b", "i", "u", "s", "p", "strong", "em", "span", "spoiler", "sup", "sub"})


class ContentError(RuntimeError):
    """A sanitized attachment access or document parsing error."""


@dataclass(frozen=True, slots=True)
class NativeFile:
    source: str = ""
    title: str = ""
    file_id: str = ""
    bus_id: int | None = None
    size: int | None = None


def posted_elements(elements: Iterable[Element], depth: int = 0) -> Iterable[Element]:
    for element in elements:
        if element.tag in _WRAPPERS and depth < 5:
            yield from posted_elements(element.children, depth + 1)
        else:
            yield element


def _positive_int(value: object) -> int | None:
    if type(value) is int and 0 <= value < 2**63:
        return value
    if isinstance(value, str) and value.isascii() and value.isdecimal() and len(value) <= 18:
        return int(value)
    return None


def _text(value: object) -> str:
    return value if isinstance(value, str) else ""


def _attr(element: Element, key: str) -> Any:
    try:
        return element[key]
    except KeyError:
        return None


def file_name(title: str, source: str) -> str:
    if not title and source.startswith(("https://", "http://")):
        try:
            title = unquote(urlsplit(source).path.rpartition("/")[2])
        except ValueError:
            pass
    title = title.replace("\\", "/").rpartition("/")[2]
    return " ".join("".join(char for char in title if char.isprintable()).split())[:128]


def element_files(elements: Iterable[Element]) -> list[NativeFile]:
    files: list[NativeFile] = []
    for item in posted_elements(elements):
        if isinstance(item, File):
            extra = _attr(item, "extra")
            files.append(NativeFile(
                item.src, file_name(item.title or "", item.src),
                size=_positive_int(extra.get("size")) if isinstance(extra, Mapping) else None,
            ))
        elif isinstance(item, Custom) and item.tag in {"onebot:file", "milky:file"}:
            src = _text(_attr(item, "url"))
            files.append(NativeFile(
                src, file_name(_text(_attr(item, "name")), src), _text(_attr(item, "id") or _attr(item, "file_id")),
                _positive_int(_attr(item, "busid")), _positive_int(_attr(item, "size")),
            ))
        if len(files) >= _MAX_ATTACHMENTS:
            break
    return files


def _onebot_files(data: Mapping[str, Any]) -> list[NativeFile]:
    message = data.get("message")
    if not isinstance(message, Sequence) or isinstance(message, (str, bytes, bytearray)):
        return []
    files: list[NativeFile] = []
    for item in message:
        if not isinstance(item, Mapping) or item.get("type") != "file" or not isinstance(item.get("data"), Mapping):
            continue
        file = item["data"]
        src = _text(file.get("url")) or _text(file.get("file"))
        files.append(NativeFile(
            src, file_name(_text(file.get("name") or file.get("file_name")), src),
            _text(file.get("file_id") or file.get("id")),
            _positive_int(file.get("busid") or file.get("bus_id")),
            _positive_int(file.get("file_size") or file.get("size")),
        ))
        if len(files) >= _MAX_ATTACHMENTS:
            break
    return files


async def _known_removed(session: Session, message_id: str) -> bool:
    from sqlalchemy import select

    from ..db import session as db_session
    from ..conversation_journal.store import existing_scope, journal_ready
    from ..conversation_journal.models import JournalMessage, JournalMessageVersion

    if not journal_ready():
        return False
    async with db_session() as db:
        scope = await existing_scope(
            db, platform=session.account.platform, account_id=session.account.self_id, channel_id=session.channel.id,
        )
        if scope is None:
            return False
        return bool(await db.scalar(
            select(JournalMessageVersion.deleted).join(
                JournalMessage,
                (JournalMessage.id == JournalMessageVersion.message_id)
                & (JournalMessage.version == JournalMessageVersion.version),
            ).where(JournalMessage.scope_id == scope.id, JournalMessage.native_message_id == message_id)
        ))


async def _verified_onebot(session: Session, message_id: str) -> Mapping[str, Any]:
    if not re.fullmatch(r"-?[0-9]{1,20}", message_id):
        raise ContentError("The source message is unavailable")
    data = await session.internal("get_msg", message_id=int(message_id))
    if not isinstance(data, Mapping) or str(data.get("message_id")) != message_id or data.get("recalled"):
        raise ContentError("The source message is unavailable")
    channel_id = str(session.channel.id)
    if data.get("message_type") == "group" and str(data.get("group_id")) == channel_id:
        return data
    if data.get("message_type") == "private" and channel_id.startswith("private:"):
        sender = data.get("sender")
        if isinstance(sender, Mapping):
            sender_id = str(sender.get("user_id"))
            peer = channel_id.removeprefix("private:")
            if sender_id == peer or (sender_id == session.account.self_id and str(data.get("target_id")) == peer):
                return data
    raise ContentError("The source message is not in this channel")


async def live_message(session: Session, message_id: str) -> MessageObject:
    if is_onebot(session.account):
        # The standard OneBot adapter stamps the requested group on get_msg replies. Verify the raw group ID first.
        await _verified_onebot(session, message_id)
    message = await session.message_get(message_id)
    if (
        not isinstance(message, MessageObject) or message.id != message_id
        or message.channel is None or message.channel.id != session.channel.id
    ):
        raise ContentError("The source message is unavailable in this channel")
    return message


async def authorized_file(session: Session, source: str, index: int) -> tuple[str, NativeFile]:
    if type(index) is not int or not 1 <= index <= _MAX_ATTACHMENTS or source not in {"direct", "quoted"}:
        raise ContentError("Choose a visible attachment by its message and position")
    if source == "direct":
        message_id = getattr(getattr(session.event, "message", None), "id", "")
        presented = element_files(session.elements)
        if len(presented) < index:
            raise ContentError("That position does not contain a posted attachment")
    else:
        quote = session.quote
        message_id = quote.id if quote else ""
        presented = element_files(quote.children) if quote else []
    file = await _live_file(session, message_id, index)
    if presented:
        if len(presented) < index:
            raise ContentError("That attachment is no longer available")
        original = presented[index - 1]
        if (original.file_id and original.file_id != file.file_id) or (original.source and original.source != file.source):
            raise ContentError("The posted attachment has changed")
    return message_id, file


async def authorized_history_file(session: Session, message_id: str, index: int) -> NativeFile:
    """Open a native message ID resolved from a retained history reference."""
    if type(index) is not int or not 1 <= index <= _MAX_ATTACHMENTS:
        raise ContentError("Choose a visible attachment by its message and position")
    return await _live_file(session, message_id, index, historical=True)


async def _live_file(session: Session, message_id: str, index: int, *, historical: bool = False) -> NativeFile:
    if not message_id or await _known_removed(session, message_id):
        raise ContentError("The source message is unavailable or has been withdrawn")
    if is_onebot(session.account):
        message = await _verified_onebot(session, message_id)
        if historical:
            elements = message.get("message", ())
            if isinstance(elements, Sequence) and not isinstance(elements, (str, bytes, bytearray)):
                content = " ".join(
                    _text(segment["data"].get("text")) for segment in elements
                    if isinstance(segment, Mapping) and segment.get("type") == "text"
                    and isinstance(segment.get("data"), Mapping)
                )
                if forbids_saving(content):
                    raise ContentError("The historical attachment is unavailable")
        files = _onebot_files(message)
    else:
        message = await live_message(session, message_id)
        if historical and forbids_saving(str(message.message)):
            raise ContentError("The historical attachment is unavailable")
        files = element_files(message.message)
    if len(files) < index:
        raise ContentError("That attachment is no longer available")
    return files[index - 1]


async def _onebot_file_url(session: Session, file: NativeFile) -> str:
    gid = _positive_int(session.channel.id)
    if (
        gid is None or file.bus_id is None or not _FILE_ID.fullmatch(file.file_id)
        or file.file_id.lstrip("/") in {".", ".."}
    ):
        return ""
    result = await session.internal("get_group_file_url", group_id=gid, file_id=file.file_id, busid=file.bus_id)
    return _text(result.get("url")) if isinstance(result, Mapping) else ""


async def download_file(
    session: Session, file: NativeFile, *, max_bytes: int, timeout: float, accepts: Callable[[str], bool],
) -> tuple[bytes, str]:
    if file.size is not None and file.size > max_bytes:
        raise ContentError("The attachment exceeds the file size limit")
    source = file.source
    if is_onebot(session.account) and not source.startswith(("https://", "http://", "data:")):
        source = await _onebot_file_url(session, file)
    if source.startswith("data:"):
        if len(source) > (max_bytes + 2) // 3 * 4 + 160:
            raise ContentError("The inline attachment exceeds the file size limit")
        header, separator, payload = source[5:].partition(",")
        mime, _, encoding = header.casefold().partition(";")
        if separator and encoding == "base64" and accepts(mime) and len(payload) <= (max_bytes + 2) // 3 * 4:
            try:
                data = base64.b64decode(payload, validate=True)
            except ValueError:
                data = b""
            if 0 < len(data) <= max_bytes:
                return data, mime
        raise ContentError("The inline attachment has an unsupported format or size")
    if not source.startswith(("https://", "http://")):
        raise ContentError("The attachment has no authorized download URL")
    try:
        response = await fetch_public(source, max_bytes=max_bytes, timeout=timeout, accepts=accepts)
    except WebAccessError as exc:
        raise ContentError("The attachment could not be downloaded") from exc
    if not response.body:
        raise ContentError("The attachment is unavailable or has an unsupported content type")
    return response.body, response.mime


async def fetch_forward_image(session: Session, source: str) -> bytes | None:
    if source.startswith(("data:image/", "base64://")):
        return await fetch_image_bytes(session, source)
    if source.startswith("internal:"):
        from ..message_images.protocol import _download, _resource_kind

        return await _download(session.account, source) if _resource_kind(session.account, source) == "proxy" else None
    if source.startswith(("https://", "http://")):
        response = await fetch_public(
            source, timeout=IMAGE_FETCH_TIMEOUT, max_bytes=IMAGE_FETCH_MAX_BYTES,
            accepts=lambda mime: not mime or mime.startswith("image/") or mime == "application/octet-stream",
        )
        return response.body or None
    return None


async def require_not_withdrawn(session: Session, message_id: str) -> None:
    if await _known_removed(session, message_id):
        raise ContentError("The source message has been withdrawn")
