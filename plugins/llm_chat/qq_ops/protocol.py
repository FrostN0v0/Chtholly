"""Native QQ wire contracts for the scoped group tools."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any
from collections.abc import Callable

from satori import At, Text
from satori.exception import NotFoundException

from utils.milky_adapter.messages import PLATFORM as _MILKY, incoming_segments

from ..core.types import JSONType

if TYPE_CHECKING:
    from arclet.entari import Session

_ONEBOT_ADAPTERS = frozenset({"onebot", "onebot11"})
_ONEBOT_PLATFORMS = _ONEBOT_ADAPTERS | {"qq-client"}
_ROLES = frozenset({"member", "admin", "owner"})
_MESSAGE_LABELS = {
    "image": "[图片]", "face": "[表情]", "mface": "[表情]", "record": "[语音]", "video": "[视频]",
    "file": "[文件]", "forward": "[合并转发]", "reply": "[引用]",
}
_MILKY_LABELS = {
    "img": "image", "qq:sticker": "face", "audio": "record", "video": "video", "milky:file": "file",
    "milky:forward": "forward", "quote": "reply",
}
_CQ_SEGMENT = re.compile(r"\[CQ:([a-zA-Z0-9_]+)(?:,[^\]]*)?\]")


def _qq_id(value: object) -> int:
    if isinstance(value, str) and re.fullmatch(r"[0-9]{1,19}", value):
        value = int(value)
    if type(value) is not int or not 0 < value < 2**63:
        raise ValueError("QQ 号或群号无效")
    return value


def _message_id(value: object, *, onebot: bool) -> int:
    if not onebot:
        if isinstance(value, str) and not re.fullmatch(r"[1-9][0-9]{0,18}", value):
            raise ValueError("QQ 消息 ID 无效")
        return _qq_id(value)
    if isinstance(value, str) and re.fullmatch(r"-?[1-9][0-9]{0,18}", value):
        value = int(value)
    if type(value) is int and -(2**63) <= value < 2**63 and value:
        return value
    raise ValueError("QQ 消息 ID 无效")


def _object(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise RuntimeError("QQ 适配器未返回有效的对象")
    return value


def _rows(value: Any) -> list[dict[str, Any]]:
    if not isinstance(value, list) or not all(isinstance(row, dict) for row in value):
        raise RuntimeError("QQ 适配器未返回有效的列表")
    return value


def _fields(row: dict[str, Any], *, strings: tuple[str, ...], numbers: tuple[str, ...] = ()) -> dict[str, JSONType]:
    result: dict[str, JSONType] = {key: row[key] for key in strings if isinstance(row.get(key), str)}
    result.update({key: row[key] for key in numbers if type(row.get(key)) is int})
    return result


def _label(kind: Any) -> str:
    if kind == "at":
        return "@成员"
    return _MESSAGE_LABELS.get(kind, "[消息元素]") if isinstance(kind, str) else "[消息元素]"


def _onebot_text(content: Any) -> str:
    if isinstance(content, str):
        text = _CQ_SEGMENT.sub(lambda match: _label(match[1]), content)
        return text.replace("&#91;", "[").replace("&#93;", "]").replace("&amp;", "&")
    parts = []
    for segment in _rows(content):
        kind = segment.get("type")
        if kind == "text":
            text = _object(segment.get("data")).get("text")
            if isinstance(text, str):
                parts.append(text)
        else:
            parts.append(_label(kind))
    return "".join(parts)


def _milky_text(segments: Any) -> str:
    parts = []
    for element in incoming_segments(segments):
        if isinstance(element, Text):
            parts.append(element.text)
        elif isinstance(element, At):
            parts.append("@" + (element.name or ("全体成员" if element.type == "all" else "成员")))
        else:
            parts.append(_label(_MILKY_LABELS.get(element.tag)))
    return "".join(parts)


@dataclass(frozen=True, slots=True)
class _File:
    view: dict[str, JSONType]
    file_id: str
    name: str
    bus_id: int | None


@dataclass(frozen=True, slots=True)
class _GroupProtocol:
    session: Session
    group_id: int
    onebot: bool

    @classmethod
    def for_group(cls, session: Session) -> _GroupProtocol:
        platform = session.account.platform
        adapter = session.account.self_info.adapter
        if platform == adapter == _MILKY:
            return cls(session, _qq_id(session.channel.id), False)
        if platform in _ONEBOT_PLATFORMS and adapter in _ONEBOT_ADAPTERS:
            return cls(session, _qq_id(session.channel.id), True)
        raise RuntimeError("此 QQ 群工具需要 Milky 或 OneBot 11 适配器")

    async def _call(self, action: str, *, group: bool = True, **params: Any) -> Any:
        if group:
            params["group_id"] = self.group_id
        route = action if self.onebot else f"milky/{action}"
        try:
            result = await self.session.internal(route, **params)
            if isinstance(result, Exception):
                raise result
        except NotFoundException as exc:
            raise RuntimeError(f"当前 QQ 适配器不支持 {action}，或指定对象已不存在") from exc
        return result

    def _require_group(self, row: dict[str, Any], *, optional: bool = False) -> None:
        if optional and "group_id" not in row:
            return
        if str(row.get("group_id")) != str(self.group_id):
            raise PermissionError("QQ 适配器返回的对象不在当前群聊")

    async def info(self) -> dict[str, JSONType]:
        if self.onebot:
            row = _object(await self._call("get_group_info", no_cache=True))
        else:
            row = _object(await self._call("group_info"))
        self._require_group(row)
        result = _fields(row, strings=("group_name", "description"), numbers=("member_count", "max_member_count"))
        if self.onebot and isinstance(memo := row.get("group_memo"), str):
            result["description"] = memo
        return result

    async def member(self, user_id: int) -> dict[str, Any]:
        if self.onebot:
            row = _object(await self._call("get_group_member_info", user_id=user_id, no_cache=True))
        else:
            row = _object(await self._call("member_info", user_id=user_id))
        self._require_group(row)
        if str(row.get("user_id")) != str(user_id) or row.get("role") not in _ROLES:
            raise PermissionError("无法确认该成员在本群的身份")
        return _fields(row, strings=("nickname", "card", "role", "title"))

    async def announcements(self, offset: int, end: int | None) -> tuple[list[JSONType], int | None]:
        if self.onebot:
            rows = _rows(await self._call("_get_group_notice"))
        else:
            rows = _rows(_object(await self._call("announcements")).get("announcements"))
        announcements: list[JSONType] = []
        for row in rows[offset:end]:
            self._require_group(row, optional=self.onebot)
            if self.onebot:
                text = _object(row.get("message")).get("text")
                result: dict[str, JSONType] = {}
                if isinstance(text, str):
                    result["content"] = text
                if type(time := row.get("publish_time")) is int:
                    result["time"] = time
                announcements.append(result)
            else:
                announcements.append(_fields(row, strings=("content",), numbers=("time",)))
        return announcements, end if end is not None and end < len(rows) else None

    async def _onebot_message(self, message_id: int) -> dict[str, Any]:
        row = _object(await self._call("get_msg", group=False, message_id=message_id))
        self._require_group(row)
        if (row.get("message_type") != "group" or str(row.get("message_id")) != str(message_id)
                or row.get("recalled")):
            raise PermissionError("QQ 适配器未返回当前群的指定消息")
        return row

    async def essence(self, page: int, limit: int) -> tuple[list[JSONType], bool]:
        messages: list[JSONType] = []
        if self.onebot:
            rows = _rows(await self._call("get_essence_msg_list"))
            end = (page + 1) * limit
            for row in rows[page * limit:end]:
                self._require_group(row, optional=True)
                message_id = _message_id(row.get("message_id"), onebot=True)
                message = await self._onebot_message(message_id)
                view: dict[str, JSONType] = {}
                if isinstance(name := row.get("sender_nick"), str):
                    view["sender_name"] = name
                if type(time := row.get("sender_time")) is int:
                    view["message_time"] = time
                view["content"] = _onebot_text(message.get("message"))
                messages.append(view)
            return messages, end >= len(rows)
        result = _object(await self._call("essence", page=page, limit=limit))
        for row in _rows(result.get("messages")):
            self._require_group(row)
            view = _fields(row, strings=("sender_name",), numbers=("message_time",))
            view["content"] = _milky_text(row.get("segments"))
            messages.append(view)
        is_end = result.get("is_end")
        if type(is_end) is not bool:
            raise RuntimeError("Milky 未返回精华分页状态")
        return messages, is_end

    async def files(self, folder_id: str) -> tuple[list[_File], list[JSONType]]:
        if not self.onebot:
            result = _object(await self._call("group_files", folder_id=folder_id))
        elif folder_id == "/":
            result = _object(await self._call("get_group_root_files"))
        else:
            result = _object(await self._call("get_group_files_by_folder", folder_id=folder_id))
        files = []
        folders: list[JSONType] = []
        for row in _rows(result.get("files")):
            self._require_file_location(row, folder_id)
            view = _fields(row, strings=("file_id", "file_name"), numbers=("file_size", "uploaded_time"))
            if self.onebot and type(row.get("upload_time")) is int:
                view["uploaded_time"] = row["upload_time"]
            file_id, name = row.get("file_id"), row.get("file_name")
            if not isinstance(file_id, str) or not file_id or not isinstance(name, str) or not name:
                raise RuntimeError("QQ 适配器未返回有效的文件标识和名称")
            bus_id = row.get("busid") if self.onebot else None
            files.append(_File(view, file_id, name, bus_id if type(bus_id) is int else None))
        for row in _rows(result.get("folders")):
            self._require_file_location(row, folder_id)
            view = _fields(row, strings=("folder_id", "folder_name"), numbers=("file_count",))
            if self.onebot and type(row.get("total_file_count")) is int:
                view["file_count"] = row["total_file_count"]
            folders.append(view)
        return files, folders

    def _require_file_location(self, row: dict[str, Any], folder_id: str) -> None:
        self._require_group(row)
        if (not self.onebot or "parent_folder_id" in row) and row.get("parent_folder_id") != folder_id:
            raise PermissionError("QQ 适配器返回的文件不在指定文件夹")

    async def download_url(self, file: _File) -> Any:
        if not self.onebot:
            return _object(await self._call("file_download", file_id=file.file_id)).get("download_url")
        if file.bus_id is None:
            raise RuntimeError("OneBot 11 未返回群文件的 busid")
        result = _object(await self._call("get_group_file_url", file_id=file.file_id, busid=file.bus_id))
        return result.get("url")

    async def upload(self, name: str, encoded: str) -> str:
        if self.onebot:
            result = await self._call("upload_group_file", file=f"base64://{encoded}", name=name)
        else:
            result = await self._call("file_upload", file_name=name, folder_id="/", encoded=encoded)
        file_id = _object(result).get("file_id")
        if not isinstance(file_id, str) or not file_id.strip():
            raise RuntimeError("QQ 适配器未返回群文件上传回执")
        return file_id

    async def recall(self, message_id: int, bot_id: int, before_start: Callable[[], None]) -> None:
        if not self.onebot:
            before_start()
            result = await self._call("recall_own_message", message_id=str(message_id))
            if result != {"recalled": str(message_id)}:
                raise RuntimeError("Milky 未确认撤回所引用的回复")
            return
        message = await self._onebot_message(message_id)
        if str(_object(message.get("sender")).get("user_id")) != str(bot_id):
            raise PermissionError("引用的消息并非本机器人发送")
        before_start()
        await self._onebot_effect("delete_msg", group=False, message_id=message_id)

    async def nudge(self, actor_id: int) -> None:
        if self.onebot:
            await self._onebot_effect("group_poke", user_id=actor_id)
        elif await self._call("trigger_nudge", user_id=actor_id) != {"sent": True}:
            raise RuntimeError("Milky 未确认戳一戳")

    async def like(self, message_id: int) -> None:
        if self.onebot:
            await self._onebot_effect("set_msg_emoji_like", group=False, message_id=message_id, emoji_id=76, set=True)
        elif await self._call("trigger_reaction", message_id=str(message_id), face="76") != {"sent": True}:
            raise RuntimeError("Milky 未确认表情回应")

    async def _onebot_effect(self, action: str, **params: Any) -> None:
        result = await self._call(action, **params)
        if result not in (None, {}):
            raise RuntimeError(f"OneBot 11 对 {action} 返回了无效的确认")
