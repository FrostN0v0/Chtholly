"""Opt-in Milky HTTP and WebSocket provider for the existing Satori server."""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import UTC, datetime
from typing import Any
from collections.abc import AsyncIterator

import aiohttp
from launart import Launart
from satori import Api, Event, Login, LoginStatus, MessageObject
from launart.status import Phase
from satori.exception import (
    ActionFailed, BadRequestException, ForbiddenException, NotFoundException, ServerException, UnauthorizedException,
)
from satori.parser import parse
from satori.server import Adapter as SatoriAdapter, Request
from starlette.responses import Response
from yarl import URL

from .messages import (
    PLATFORM, Conversation, event_from_wire, forward_payload, mapping, message_from_wire, native_id,
    objects, outgoing_segments, qq_guild, qq_member, qq_user, string, timestamp,
)

_LOG = logging.getLogger(__name__)


def _opaque(value: object) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > 1024 or not value.isprintable():
        raise BadRequestException("Invalid Milky reference")
    return value


def _integer(value: object, minimum: int, maximum: int) -> int:
    if type(value) is not int or not minimum <= value <= maximum:
        raise BadRequestException("Invalid Milky pagination value")
    return value


class Adapter(SatoriAdapter[None]):
    """A single Milky protocol endpoint and its authenticated QQ account."""

    def __init__(self, base_url: str, access_token: str = ""):
        super().__init__()
        endpoint = URL(base_url)
        if (endpoint.scheme not in ("http", "https") or not endpoint.host or endpoint.user is not None
                or endpoint.password is not None or endpoint.query_string or endpoint.fragment):
            raise ValueError("Milky base_url must be an HTTP(S) service URL without credentials, query or fragment")
        self._endpoint = endpoint
        self._headers = {"Authorization": f"Bearer {access_token}"} if access_token else {}
        self._login: Login | None = None
        self._http: aiohttp.ClientSession | None = None
        self._ready = asyncio.Event()
        self.routes.update({
            Api.LOGIN_GET.value: self._login_get,
            Api.MESSAGE_CREATE.value: self._message_create,
            Api.MESSAGE_GET.value: self._message_get,
            Api.MESSAGE_DELETE.value: self._message_delete,
            Api.USER_GET.value: self._user_get,
            Api.USER_CHANNEL_CREATE.value: self._user_channel_create,
            Api.CHANNEL_GET.value: self._channel_get,
            Api.CHANNEL_LIST.value: self._channel_list,
            Api.GUILD_GET.value: self._guild_get,
            Api.GUILD_LIST.value: self._guild_list,
            Api.GUILD_MEMBER_GET.value: self._guild_member_get,
            Api.GUILD_MEMBER_LIST.value: self._guild_member_list,
            Api.REACTION_CREATE.value: self._reaction_create,
            Api.REACTION_DELETE.value: self._reaction_delete,
            "internal/*": self._internal,
        })

    @property
    def required(self) -> set[str]:
        return {"satori-python.server"}

    @property
    def stages(self) -> set[Phase]:
        return {"preparing", "blocking", "cleanup"}

    def get_platform(self) -> str:
        return PLATFORM

    def ensure(self, platform: str, self_id: str) -> bool:
        return platform == PLATFORM and self._login is not None and self._login.id == self_id

    async def get_logins(self) -> list[Login]:
        return [self._login] if self._login is not None else []

    async def handle_internal(self, request: Request, path: str) -> Response:
        return Response(status_code=404)

    async def launch(self, manager: Launart) -> None:
        async with self.stage("preparing"):
            self._http = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=12), headers=self._headers)
            self._ready.set()
        async with self.stage("blocking"):
            await manager.status.wait_for_sigexit()
        async with self.stage("cleanup"):
            self._login = None
            if self._http is not None:
                await self._http.close()
                self._http = None

    async def publisher(self) -> AsyncIterator[Event]:
        await self._ready.wait()
        while (http := self._http) is not None and not http.closed:
            try:
                info = await self._call("get_login_info")
                uin = native_id(info.get("uin"))
                user = qq_user(uin, string(info.get("nickname")), self_id=str(uin))
                async with http.ws_connect(self._endpoint / "event", heartbeat=25, max_msg_size=8 * 1024 * 1024) as ws:
                    login = Login(platform=PLATFORM, adapter=PLATFORM, status=LoginStatus.ONLINE, user=user)
                    self._login = login
                    yield Event("login-added", datetime.now(UTC), login)
                    async for frame in ws:
                        if frame.type != aiohttp.WSMsgType.TEXT:
                            continue
                        try:
                            raw = mapping(json.loads(frame.data))
                            if raw.get("event_type") == "bot_offline" and str(native_id(raw.get("self_id"))) == login.id:
                                break
                            event = event_from_wire(raw, login)
                        except (ActionFailed, ValueError, RecursionError):
                            _LOG.warning("Ignoring malformed Milky event")
                            continue
                        if event is not None:
                            yield event
            except (aiohttp.ClientError, TimeoutError, ActionFailed) as exc:
                _LOG.warning("Milky connection unavailable (%s)", type(exc).__name__)
            if self._login is not None:
                previous, self._login = self._login, None
                offline = Login(platform=PLATFORM, adapter=PLATFORM, status=LoginStatus.OFFLINE, user=previous.user)
                yield Event("login-removed", datetime.now(UTC), offline)
            await asyncio.sleep(3)

    async def _call(self, method: str, **params: Any) -> dict[str, Any]:
        http = self._http
        if http is None:
            raise ServerException("Milky is not connected")
        try:
            async with http.post(self._endpoint / "api" / method, json=params, allow_redirects=False) as response:
                if response.status == 401:
                    raise UnauthorizedException("Milky authentication failed")
                if response.status == 404:
                    raise NotFoundException(f"Milky does not support {method}")
                if response.status != 200:
                    raise ServerException(f"Milky HTTP {response.status} for {method}")
                envelope = mapping(await response.json())
        except (aiohttp.ClientError, TimeoutError, ValueError) as exc:
            raise ServerException(f"Milky request failed for {method}") from exc
        code = envelope.get("retcode")
        if envelope.get("status") != "ok" or type(code) is not int or code != 0:
            failure = {-400: BadRequestException, -401: UnauthorizedException,
                       -403: ForbiddenException, -404: NotFoundException}.get(code, ServerException) if type(code) is int else ServerException
            raise failure(f"Milky rejected {method}")
        return mapping(envelope.get("data"))

    async def _empty(self, method: str, **params: Any) -> None:
        if await self._call(method, **params) != {}:
            raise ServerException(f"Milky returned an invalid acknowledgement for {method}")

    def _online(self) -> Login:
        if self._login is None:
            raise ServerException("Milky is not connected")
        return self._login

    async def _login_get(self, request: Request) -> Login:
        return self._online()

    async def _message_create(self, request: Request) -> list[MessageObject]:
        params = request.params
        target = Conversation.from_channel(params.get("channel_id"))
        if target.scene == "temp":
            raise BadRequestException("Milky does not support sending to temporary sessions")
        content = params.get("content")
        if not isinstance(content, str):
            raise BadRequestException("Satori message content must be a string")
        bot = self._online().user
        segments = outgoing_segments(parse(content), bot)
        kind, peer = ("group", "group_id") if target.scene == "group" else ("private", "user_id")
        data = await self._call(f"send_{kind}_message", **{peer: target.peer, "message": segments})
        try:
            message_id = str(native_id(data.get("message_seq")))
        except BadRequestException as exc:
            raise ServerException("Milky did not return a real message receipt") from exc
        return [MessageObject(
            message_id, content=content, channel=target.channel(),
            guild=qq_guild(target.peer) if target.scene == "group" else None,
            user=bot, created_at=timestamp(data.get("time")), referrer=params.get("referrer"),
        )]

    async def _read_message(self, target: Conversation, message_id: object) -> MessageObject:
        params = target.request(message_id)
        data = mapping((await self._call("get_message", **params)).get("message"))
        if Conversation.from_wire(data) != target or native_id(data.get("message_seq")) != params["message_seq"]:
            raise ServerException("Milky returned a different message")
        return message_from_wire(data, self._online())

    async def _message_get(self, request: Request) -> MessageObject:
        params = request.params
        return await self._read_message(Conversation.from_channel(params.get("channel_id")), params.get("message_id"))

    async def _recall(self, target: Conversation, message_id: object) -> None:
        if target.scene == "temp":
            raise BadRequestException("Milky does not support recalling in temporary sessions")
        kind, peer = ("group", "group_id") if target.scene == "group" else ("private", "user_id")
        await self._empty(f"recall_{kind}_message", **{peer: target.peer, "message_seq": native_id(message_id)})

    async def _message_delete(self, request: Request) -> None:
        params = request.params
        await self._recall(Conversation.from_channel(params.get("channel_id")), params.get("message_id"))

    async def _user_get(self, request: Request):
        user_id = native_id(request.params.get("user_id"))
        data = await self._call("get_user_profile", user_id=user_id)
        if not isinstance(data.get("nickname"), str):
            raise ServerException("Milky did not return a user profile")
        return qq_user(user_id, data["nickname"], self_id=request.self_id)

    async def _user_channel_create(self, request: Request):
        user_id = native_id(request.params.get("user_id"))
        friend = mapping((await self._call("get_friend_info", user_id=user_id)).get("friend"))
        if native_id(friend.get("user_id")) != user_id:
            raise ServerException("Milky returned a different friend")
        return Conversation("friend", user_id).channel(string(friend.get("nickname")) or None)

    async def _group(self, group_id: int) -> dict[str, Any]:
        group = mapping((await self._call("get_group_info", group_id=group_id, no_cache=True)).get("group"))
        if native_id(group.get("group_id")) != group_id:
            raise ServerException("Milky returned a different group")
        return group

    async def _member(self, group_id: int, user_id: int) -> dict[str, Any]:
        params = {"group_id": group_id, "user_id": user_id, "no_cache": True}
        member = mapping((await self._call("get_group_member_info", **params)).get("member"))
        if native_id(member.get("group_id")) != group_id or native_id(member.get("user_id")) != user_id:
            raise ServerException("Milky returned a different group member")
        return member

    async def _channel_get(self, request: Request):
        target = Conversation.from_channel(request.params.get("channel_id"))
        group = await self._group(target.peer) if target.scene == "group" else {}
        return target.channel(string(group.get("group_name")) or None)

    async def _channel_list(self, request: Request) -> dict[str, Any]:
        group_id = native_id(request.params.get("guild_id"))
        group = await self._group(group_id)
        return {"data": [Conversation("group", group_id).channel(string(group.get("group_name")) or None).dump()]}

    async def _guild_get(self, request: Request):
        group_id = native_id(request.params.get("guild_id"))
        return qq_guild(group_id, string((await self._group(group_id)).get("group_name")))

    async def _guild_list(self, request: Request) -> dict[str, Any]:
        groups = objects((await self._call("get_group_list")).get("groups"))
        return {"data": [qq_guild(native_id(group.get("group_id")), string(group.get("group_name"))).dump() for group in groups]}

    async def _guild_member_get(self, request: Request):
        group_id = native_id(request.params.get("guild_id"))
        user_id = native_id(request.params.get("user_id"))
        return qq_member(await self._member(group_id, user_id), self_id=request.self_id)

    async def _guild_member_list(self, request: Request) -> dict[str, Any]:
        group_id = native_id(request.params.get("guild_id"))
        data = objects((await self._call("get_group_member_list", group_id=group_id)).get("members"))
        return {"data": [qq_member(member, self_id=request.self_id).dump() for member in data
                         if member.get("group_id") == group_id]}

    async def _reaction(self, group_id: int, message_id: object, face: object, *, add: bool) -> None:
        face_id = str(native_id(face))
        await self._empty("send_group_message_reaction", group_id=group_id, message_seq=native_id(message_id),
                          reaction=face_id, is_add=add)

    async def _reaction_create(self, request: Request) -> None:
        await self._route_reaction(request, add=True)

    async def _reaction_delete(self, request: Request) -> None:
        if request.params.get("user_id") not in (None, request.self_id):
            raise ForbiddenException("Milky can only remove the bot's own reaction")
        await self._route_reaction(request, add=False)

    async def _route_reaction(self, request: Request, *, add: bool) -> None:
        params = request.params
        target = Conversation.from_channel(params.get("channel_id"))
        if target.scene != "group":
            raise BadRequestException("Milky reactions require a group message")
        await self._reaction(target.peer, params.get("message_id"), params.get("emoji_id"), add=add)

    async def _internal(self, request: Request) -> dict[str, Any]:
        if request.origin.method != "POST" or not request.action.startswith("internal/milky/"):
            raise NotFoundException("Unsupported Milky operation")
        action = request.action.removeprefix("internal/milky/")
        params = request.params
        if action == "get_forwarded_messages":
            data = await self._call("get_forwarded_messages", forward_id=_opaque(params.get("forward_id")))
            return forward_payload(data)
        if action not in {
            "group_info", "member_info", "announcements", "essence", "group_files", "file_download", "file_upload",
            "recall_own_message", "trigger_nudge", "trigger_reaction",
        }:
            raise NotFoundException("Unsupported Milky operation")
        group_id = native_id(params.get("group_id"))
        match action:
            case "group_info":
                return await self._group(group_id)
            case "member_info":
                return await self._member(group_id, native_id(params.get("user_id")))
            case "announcements":
                return await self._call("get_group_announcements", group_id=group_id)
            case "essence":
                return await self._call("get_group_essence_messages", group_id=group_id,
                    page_index=_integer(params.get("page"), 0, 2**31 - 1),
                    page_size=_integer(params.get("limit"), 1, 2**31 - 1))
            case "group_files":
                return await self._call("get_group_files", group_id=group_id,
                                        parent_folder_id=_opaque(params.get("folder_id")))
            case "file_download":
                return await self._call("get_group_file_download_url", group_id=group_id, file_id=_opaque(params.get("file_id")))
            case "file_upload":
                encoded = _opaque_upload(params.get("encoded"))
                return await self._call("upload_group_file", group_id=group_id, parent_folder_id=_opaque(params.get("folder_id")),
                                        file_uri=f"base64://{encoded}", file_name=_opaque(params.get("file_name")))
            case "recall_own_message":
                target = Conversation("group", group_id)
                message = await self._read_message(target, params.get("message_id"))
                if message.user is None or message.user.id != request.self_id:
                    raise ForbiddenException("The quoted message was not sent by this bot")
                await self._recall(target, message.id)
                return {"recalled": message.id}
            case "trigger_nudge":
                await self._empty("send_group_nudge", group_id=group_id, user_id=native_id(params.get("user_id")))
                return {"sent": True}
            case "trigger_reaction":
                await self._reaction(group_id, params.get("message_id"), params.get("face"), add=True)
                return {"sent": True}
        raise NotFoundException("Unsupported Milky operation")


def _opaque_upload(value: object) -> str:
    if (not isinstance(value, str) or not value or not value.isascii()
            or any(c not in "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/=" for c in value)):
        raise BadRequestException("Invalid Milky upload data")
    return value


__all__ = ["Adapter"]
