"""Milky wire messages and events mapped onto Satori's account/channel/message identity."""

from __future__ import annotations

from datetime import UTC, datetime
from dataclasses import dataclass
from typing import Any, Literal
from urllib.parse import urlsplit

from satori import (
    At, Audio, Author, Channel, ChannelType, Element, Emoji, Event, Guild, Image, Login, Member,
    MessageObject, Quote, Role, Text, User, Video,
)
from satori.element import Custom
from satori.exception import BadRequestException, ServerException
from satori.model import EmojiObject
from satori.parser import Element as RawElement

PLATFORM = "milky"
_MAX_I64 = (1 << 63) - 1
_Scene = Literal["group", "friend", "temp"]


def native_id(value: object) -> int:
    if isinstance(value, str) and len(value) <= 19 and value.isascii() and value.isdecimal():
        value = int(value)
    if type(value) is not int or not 0 < value <= _MAX_I64:
        raise BadRequestException("Invalid Milky numeric ID")
    return value


def mapping(value: object) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ServerException("Milky response is missing a required object")
    return value


def objects(value: object) -> list[dict[str, Any]]:
    if not isinstance(value, list) or not all(isinstance(item, dict) for item in value):
        raise ServerException("Milky response is missing a required list")
    return value


def string(value: object) -> str:
    return value if isinstance(value, str) else ""


def timestamp(value: object) -> datetime:
    if type(value) is not int or not 0 < value <= 253402300799:
        raise ServerException("Milky response is missing a valid timestamp")
    return datetime.fromtimestamp(value, UTC)


@dataclass(frozen=True, slots=True)
class Conversation:
    scene: _Scene
    peer: int

    @classmethod
    def from_channel(cls, channel_id: object) -> Conversation:
        if isinstance(channel_id, str):
            if channel_id.startswith("private:"):
                return cls("friend", native_id(channel_id[8:]))
            if channel_id.startswith("temp:"):
                return cls("temp", native_id(channel_id[5:]))
        return cls("group", native_id(channel_id))

    @classmethod
    def from_wire(cls, data: dict[str, Any]) -> Conversation:
        scene = data.get("message_scene")
        if scene not in ("group", "friend", "temp"):
            raise BadRequestException("Unknown Milky message scene")
        return cls(scene, native_id(data.get("peer_id")))

    def channel(self, name: str | None = None) -> Channel:
        if self.scene == "group":
            return Channel(str(self.peer), name=name)
        prefix = "private" if self.scene == "friend" else "temp"
        return Channel(f"{prefix}:{self.peer}", ChannelType.DIRECT, name)

    def request(self, message_id: object) -> dict[str, Any]:
        return {"message_scene": self.scene, "peer_id": self.peer, "message_seq": native_id(message_id)}


def qq_user(identity: int, nickname: str = "", *, self_id: str = "") -> User:
    user_id = str(identity)
    return User(user_id, nickname or None, avatar=f"https://q1.qlogo.cn/g?b=qq&nk={user_id}&s=640",
                is_bot=True if user_id == self_id else None)


def qq_guild(identity: int, name: str = "") -> Guild:
    return Guild(str(identity), name or None, f"https://p.qlogo.cn/gh/{identity}/{identity}/640/")


def qq_member(data: dict[str, Any], *, self_id: str = "") -> Member:
    user = qq_user(native_id(data.get("user_id")), string(data.get("nickname")), self_id=self_id)
    role = data.get("role")
    joined = data.get("join_time")
    return Member(
        user, string(data.get("card")) or None, joined_at=timestamp(joined) if type(joined) is int and joined > 0 else None,
        roles=[Role(role, {"owner": "群主", "admin": "管理员", "member": "成员"}[role])]
        if role in ("owner", "admin", "member") else [],
    )


def _native_url(value: object) -> str:
    if not isinstance(value, str) or not value.isprintable() or any(char.isspace() for char in value):
        return ""
    try:
        parsed = urlsplit(value)
        if parsed.scheme in ("http", "https") and parsed.hostname and not parsed.username and not parsed.password:
            return value
    except ValueError:
        pass
    return ""


def incoming_segments(raw: object, *, depth: int = 0) -> list[Element]:
    result: list[Element] = []
    for segment in objects(raw):
        kind, data = segment.get("type"), mapping(segment.get("data"))
        item: Element
        match kind:
            case "text":
                item = Text(string(data.get("text")))
            case "mention":
                item = At(str(native_id(data.get("user_id"))), string(data.get("name")) or None)
            case "mention_all":
                item = At.all()
            case "face":
                item = Emoji(string(data.get("face_id")))
            case "reply":
                children: list[Element] = []
                # Entari recursively searches quote children for author identity.
                # A nested quote must never turn an unrelated reply into a bot mention.
                if depth == 0 and (sender := data.get("sender_id")) and isinstance(data.get("segments"), list):
                    children.append(Author(str(native_id(sender)), string(data.get("sender_name")) or None))
                    children.extend(incoming_segments(data["segments"], depth=1))
                item = Quote(str(native_id(data.get("message_seq"))), content=children)
            case "image" | "record" | "video" | "market_face":
                src = _native_url(data.get("url" if kind == "market_face" else "temp_url"))
                if not src:
                    item = Text({"image": "[图片]", "record": "[语音]", "video": "[视频]", "market_face": "[表情]"}[kind])
                elif kind == "record":
                    item = Audio(src)
                elif kind == "video":
                    item = Video(src)
                else:
                    item = Image(src)
                    if kind == "market_face" or data.get("sub_type") == "sticker":
                        attrs = {"platform": PLATFORM, "src": src,
                                 "subType": "market_face" if kind == "market_face" else "sticker"}
                        if kind == "market_face":
                            if emoji_id := string(data.get("emoji_id")):
                                attrs["emojiId"] = emoji_id
                            if type(data.get("emoji_package_id")) is int:
                                attrs["emojiPackageId"] = str(data["emoji_package_id"])
                        item = Custom("qq:sticker", attrs, [item])
            case "file":
                attrs = {"id": string(data.get("file_id")), "name": string(data.get("file_name"))}
                if type(data.get("file_size")) is int:
                    attrs["size"] = str(data["file_size"])
                if file_hash := string(data.get("file_hash")):
                    attrs["hash"] = file_hash
                item = Custom("milky:file", attrs)
            case "forward":
                forward_id = string(data.get("forward_id"))
                item = Custom("milky:forward", {"id": forward_id}) if forward_id else Text("[合并转发]")
            case "markdown":
                item = Text(string(data.get("content")))
            case "light_app" | "xml":
                item = Text("[卡片消息]")
            case _:
                continue
        result.append(item)
    return result


def _segment(kind: str, **data: Any) -> dict[str, Any]:
    return {"type": kind, "data": data}


def _media_uri(src: str) -> str:
    if src.startswith("data:"):
        meta, separator, encoded = src.partition(",")
        if separator and meta.endswith(";base64") and encoded:
            return f"base64://{encoded}"
    elif _native_url(src):
        return src
    raise BadRequestException("Milky media requires a network URL or in-memory bytes")


def _is_forward(element: RawElement) -> bool:
    flag = element.attrs.get("forward")
    return flag is True or isinstance(flag, str) and flag.lower() == "true"


def outgoing_segments(elements: list[RawElement], bot: User, *, nested: bool = False) -> list[dict[str, Any]]:
    """Encode Satori markup, whose bare attributes are already booleans."""
    result: list[dict[str, Any]] = []
    for element in elements:
        kind, attrs = element.type, element.attrs
        match kind:
            case "text":
                if text := string(attrs.get("text")):
                    result.append(_segment("text", text=text))
            case "at":
                if attrs.get("type") == "all":
                    result.append(_segment("mention_all"))
                else:
                    result.append(_segment("mention", user_id=native_id(attrs.get("id"))))
            case "quote":
                result.append(_segment("reply", message_seq=native_id(attrs.get("id"))))
            case "emoji":
                if not (face_id := string(attrs.get("id"))):
                    raise BadRequestException("Milky face requires an ID")
                result.append(_segment("face", face_id=face_id))
            case "img" | "image" | "audio" | "video":
                media_kind = "image" if kind == "img" else "record" if kind == "audio" else kind
                result.append(_segment(media_kind, uri=_media_uri(string(attrs.get("src")))))
            case "message" if not nested and _is_forward(element):
                if not element.children:
                    raise BadRequestException("Milky forward requires at least one message node")
                user_id, name = native_id(bot.id), bot.name or bot.id
                nodes = []
                for node in element.children:
                    if node.type != "message" or node.attrs.get("id") or _is_forward(node):
                        raise BadRequestException("Milky forward requires inline message nodes")
                    nodes.append({"user_id": user_id, "sender_name": name,
                                  "segments": outgoing_segments(node.children, bot, nested=True)})
                result.append(_segment("forward", messages=nodes))
            case "br":
                result.append(_segment("text", text="\n"))
            case _:
                raise BadRequestException(f"Milky does not support outgoing element {kind}")
    if not any(segment["data"]["text"].strip() if segment["type"] == "text" else segment["type"] != "reply"
               for segment in result):
        raise BadRequestException("Milky message has no sendable content")
    return result


def forward_payload(data: dict[str, Any]) -> dict[str, Any]:
    # Shared forward reader knows this segment shape; no QQ ID is inferred from Milky's avatar URL.
    nodes = []
    for node in objects(data.get("messages")):
        parts = []
        for segment in objects(node.get("segments")):
            kind, values = segment.get("type"), mapping(segment.get("data"))
            match kind:
                case "mention":
                    parts.append(_segment("at", name=string(values.get("name"))))
                case "mention_all":
                    parts.append(_segment("at", name="全体成员"))
                case "image" | "record" | "video" | "market_face":
                    parts.append(_segment("image" if kind == "market_face" else kind,
                                          url=_native_url(values.get("url" if kind == "market_face" else "temp_url"))))
                case "forward":
                    parts.append(_segment("forward", id=string(values.get("forward_id"))))
                case "face":
                    parts.append(_segment("face", id=string(values.get("face_id"))))
                case "file":
                    parts.append(_segment("file", name=string(values.get("file_name"))))
                case "markdown":
                    parts.append(_segment("text", text=string(values.get("content"))))
                case "text":
                    parts.append(_segment("text", text=string(values.get("text"))))
                case "reply" | "xml" | "light_app":
                    parts.append(_segment("json" if kind == "light_app" else kind))
                case _:
                    parts.append(_segment("unsupported"))
        nodes.append({"sender": {"nickname": string(node.get("sender_name"))}, "message": parts})
    return {"messages": nodes}


def message_from_wire(data: dict[str, Any], login: Login) -> MessageObject:
    target = Conversation.from_wire(data)
    sender_id = native_id(data.get("sender_id"))
    group = data.get("group")
    name = string(group.get("group_name")) if isinstance(group, dict) and group.get("group_id") == target.peer else ""
    guild = qq_guild(target.peer, name) if target.scene == "group" else None
    member = None
    entity = data.get("group_member" if guild else "friend")
    if guild and isinstance(entity, dict) and entity.get("user_id") == sender_id and entity.get("group_id") == target.peer:
        member = qq_member(entity, self_id=login.id)
    if member is not None and member.user is not None:
        user = member.user
    elif str(sender_id) == login.id:
        user = login.user
    else:
        nickname = string(entity.get("nickname")) if isinstance(entity, dict) and entity.get("user_id") == sender_id else ""
        user = qq_user(sender_id, nickname)
    return MessageObject.from_elements(
        str(native_id(data.get("message_seq"))), incoming_segments(data.get("segments")),
        channel=target.channel(name or None), guild=guild, member=member, user=user, created_at=timestamp(data.get("time")),
    )


def event_from_wire(raw: dict[str, Any], login: Login) -> Event | None:
    if str(native_id(raw.get("self_id"))) != login.id:
        return None
    kind = raw.get("event_type")
    if kind not in ("message_receive", "message_recall", "group_nudge", "group_message_reaction"):
        return None
    time = timestamp(raw.get("time"))
    data = mapping(raw.get("data"))
    if kind == "message_receive":
        msg = message_from_wire(data, login)
        return Event("message-created", time, login, channel=msg.channel, guild=msg.guild, user=msg.user,
                     member=msg.member, message=msg)
    if kind == "message_recall":
        target = Conversation.from_wire(data)
        channel = target.channel()
        guild = qq_guild(target.peer) if target.scene == "group" else None
        user = qq_user(native_id(data.get("sender_id")), self_id=login.id)
        operator = qq_user(native_id(data.get("operator_id")), self_id=login.id)
        message = MessageObject(str(native_id(data.get("message_seq"))), channel=channel, guild=guild, user=user)
        return Event("message-deleted", time, login, channel=channel, guild=guild, user=user, operator=operator,
                     message=message)
    group_id = native_id(data.get("group_id"))
    channel, guild = Conversation("group", group_id).channel(), qq_guild(group_id)
    if kind == "group_nudge":
        actor = qq_user(native_id(data.get("sender_id")), self_id=login.id)
        receiver = qq_user(native_id(data.get("receiver_id")), self_id=login.id)
        return Event("internal", time, login, channel=channel, guild=guild, user=actor, operator=actor,
                     _type="milky.group_nudge", _data={"receiver_id": receiver.id})
    actor = qq_user(native_id(data.get("user_id")), self_id=login.id)
    message = MessageObject(str(native_id(data.get("message_seq"))), channel=channel, guild=guild)
    if type(data.get("is_add")) is not bool or not (face := string(data.get("face_id"))):
        raise BadRequestException("Invalid Milky reaction event")
    emoji = EmojiObject(face)
    return Event("reaction-added" if data["is_add"] else "reaction-removed", time, login,
                 channel=channel, guild=guild, user=actor, message=message, emoji=emoji)
