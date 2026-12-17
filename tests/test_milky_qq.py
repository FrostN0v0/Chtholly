"""Exercise scoped QQ tools through the Milky and OneBot wire adapters."""

from __future__ import annotations

import asyncio
import json
from contextlib import aclosing, asynccontextmanager
from dataclasses import replace
from datetime import UTC, datetime
from importlib.util import find_spec, module_from_spec, spec_from_file_location
from pathlib import Path
from types import SimpleNamespace

import pytest
import pytest_asyncio
from aiohttp import web
from arclet.entari import MessageCreatedEvent, Session
from arclet.entari.config import EntariConfig
from satori import Api, Channel, ChannelType, Event, EventType, Guild, Image, Login, Message, MessageObject, Quote, Text, User
from satori.adapters.onebot11.reverse import OneBot11ReverseAdapter, OneBot11ReverseConfig, _Connection
from satori.client import Account, ApiInfo
from satori.exception import ActionFailed, ForbiddenException, ServerException
from satori.server import Server
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from starlette.requests import Request

if not hasattr(EntariConfig, "instance"):
    EntariConfig.load(Path(__file__).resolve().parents[1] / "entari.yml")

from plugins.llm_chat.agent_context import AgentAccessContext, agent_access_scope
from plugins.llm_chat.conversation_journal.models import JournalMessage, JournalMessageVersion, JournalReceiptBinding
from plugins.llm_chat.core.delivery import DeliveryError, DeliveryState, llm_chat_delivery_scope
from plugins.llm_chat.models import ChatScope
from plugins.llm_chat.qq_ops import QQSettings, register_qq_tools
from plugins.llm_chat.qq_ops import tools as qq_tools
from plugins.llm_chat.tool_policy import delivery_tool_scope
from utils.milky_adapter import Adapter
from utils.milky_adapter.messages import event_from_wire

_BOT = 10001
_MEMBER = 20002
_GROUP = 30003
_OTHER_GROUP = 40004
_REPLY_SEQ = 23456
_ONEBOT_REPLY_ID = -34567
_ONEBOT_SOURCE_ID = -45678
_TIME = 1796054400


def _seg(kind, **data):
    return {"type": kind, "data": data}


def _message(seq, sender, *segments, group=_GROUP, scene="group"):
    return {"message_scene": scene, "peer_id": group, "message_seq": seq, "sender_id": sender, "time": _TIME,
            "segments": list(segments), "group": {"group_id": group, "group_name": "Fixture group"},
            "group_member": {"user_id": sender, "group_id": group, "nickname": "Speaker", "role": "member"}}


def _event(kind, data, *, self_id=_BOT):
    return {"event_type": kind, "self_id": self_id, "time": _TIME, "data": data}


def _ok(data):
    return web.json_response({"status": "ok", "retcode": 0, "data": data})


@pytest_asyncio.fixture
async def wire():
    calls = []
    state = SimpleNamespace(
        send={"message_seq": _REPLY_SEQ, "time": _TIME}, recall={}, role="admin",
        fetched_sender=_BOT, fetched_group=_GROUP, fetched_seq=_REPLY_SEQ,
        file_url="https://files.example.test/download?id=capability", upload_id="file-uploaded",
    )

    async def http(request):
        if request.headers.get("Authorization") != "Bearer fixture-token":
            return web.Response(status=401)
        method = request.match_info["method"]
        params = await request.json()
        calls.append((method, params))
        match method:
            case "get_login_info":
                return _ok({"uin": _BOT, "nickname": "Fixture Bot"})
            case "get_message":
                return _ok({"message": _message(state.fetched_seq, state.fetched_sender, _seg("text", text="Bot reply"),
                                                group=state.fetched_group)})
            case "get_user_profile":
                return _ok({"nickname": "Fixture user", "bio": "Private field"})
            case "get_group_info":
                return _ok({"group": {"group_id": _GROUP, "group_name": "Fixture group", "description": "Updates"}})
            case "get_group_member_info":
                return _ok({"member": {"group_id": params.get("group_id"), "user_id": params.get("user_id"),
                                       "role": state.role, "card": "Speaker"}})
            case "send_group_message" | "send_private_message":
                return _ok(state.send)
            case "recall_group_message":
                if state.recall == "denied":
                    return web.json_response({"status": "failed", "retcode": -403, "message": "denied"})
                return _ok(state.recall)
            case "get_group_announcements":
                return _ok({"announcements": [{"group_id": _GROUP, "content": "Meeting Friday", "time": _TIME}]})
            case "get_group_essence_messages":
                return _ok({"messages": [{"group_id": _GROUP, "message_time": _TIME, "sender_name": "Speaker",
                                          "segments": [_seg("text", text="Highlights")]}], "is_end": True})
            case "get_group_files":
                return _ok({"files": [{"group_id": _GROUP, "parent_folder_id": "/", "file_id": "current-file",
                                       "file_name": "meeting.txt", "file_size": 127}], "folders": []})
            case "get_group_file_download_url":
                return _ok({"download_url": state.file_url})
            case "upload_group_file":
                return _ok({"file_id": state.upload_id})
            case "send_group_nudge" | "send_group_message_reaction":
                return _ok({})
            case "get_forwarded_messages":
                return _ok({"messages": [{"sender_name": "Forwarded speaker", "segments": [
                    _seg("text", text="Forwarded text"), _seg("forward", forward_id="nested"),
                ]}]})
            case _:
                return web.Response(status=404)

    async def event_feed(request):
        if request.headers.get("Authorization") != "Bearer fixture-token":
            return web.Response(status=401)
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        await ws.send_json(_event("message_receive", _message(9, _MEMBER, _seg("text", text="foreign")), self_id=42))
        await ws.send_json(_event("message_receive", _message(
            23, _MEMBER, _seg("text", text="Read this"), _seg("forward", forward_id="root"),
            _seg("image", temp_url="https://img.example.test/photo", sub_type="normal"),
            _seg("image", temp_url="https://img.example.test/sticker", sub_type="sticker"),
            _seg("market_face", url="https://img.example.test/market", emoji_id="face-8", emoji_package_id=10),
        )))
        await ws.send_json(_event("message_recall", {"message_scene": "group", "peer_id": _GROUP, "message_seq": 23,
                                                     "sender_id": _MEMBER, "operator_id": _BOT}))
        await ws.send_json(_event("message_receive", _message(23, _MEMBER, _seg("text", text="Private"),
                                                               group=_MEMBER, scene="friend")))
        async for _ in ws:
            pass
        return ws

    app = web.Application()
    app.router.add_post("/api/{method}", http)
    app.router.add_get("/event", event_feed)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    base_url = f"http://127.0.0.1:{runner.addresses[0][1]}"
    adapter = Adapter(base_url, "fixture-token")
    server = Server()
    server.apply(adapter)
    exiting = asyncio.Event()

    @asynccontextmanager
    async def service_stage(_stage):
        yield

    adapter.stage = service_stage
    launch = asyncio.create_task(adapter.launch(SimpleNamespace(status=SimpleNamespace(wait_for_sigexit=exiting.wait))))

    async def request(action, params, *, platform="milky"):
        headers = [(b"satori-platform", platform.encode()), (b"satori-user-id", str(_BOT).encode())]
        req = Request({"type": "http", "method": "POST", "path_params": {"action": action}, "headers": headers})
        req._json = params
        return await server.http_server_handler(req)

    try:
        async with aclosing(adapter.publisher()) as stream:
            login_event = await asyncio.wait_for(anext(stream), timeout=2)
            yield SimpleNamespace(stream=stream, login=login_event.login, server=server, request=request, calls=calls, state=state)
    finally:
        exiting.set()
        await launch
        await runner.cleanup()
        server._tempdir.cleanup()


@pytest.mark.asyncio
async def test_milky_normalizes_native_event_ids_and_forward_and_sticker_contract(wire):
    created = await asyncio.wait_for(anext(wire.stream), timeout=1)
    deleted = await asyncio.wait_for(anext(wire.stream), timeout=1)
    direct = await asyncio.wait_for(anext(wire.stream), timeout=1)
    assert (created.type, created.self_id, created.channel.id, created.message.id, created.user.id) == (
        "message-created", str(_BOT), str(_GROUP), "23", str(_MEMBER),
    )
    assert (deleted.type, deleted.channel.id, deleted.message.id, deleted.user.id, deleted.operator.id) == (
        "message-deleted", str(_GROUP), "23", str(_MEMBER), str(_BOT),
    )
    assert (direct.channel.id, direct.message.id) == (f"private:{_MEMBER}", "23")
    parts = MessageObject.parse(created.message.dump()).message
    assert (parts[1].tag, parts[1]["id"]) == ("milky:forward", "root")
    assert isinstance(parts[2], Image)
    assert [(element.tag, element["subType"], element["src"]) for element in parts[3:]] == [
        ("qq:sticker", "sticker", "https://img.example.test/sticker"),
        ("qq:sticker", "market_face", "https://img.example.test/market"),
    ]
    assert parts[4]["emojiId"] == "face-8"
    assert parts[4]["emojiPackageId"] == "10"
    response = await wire.request("internal/milky/get_forwarded_messages", {"forward_id": "root"})
    assert json.loads(response.body) == {"messages": [{"sender": {"nickname": "Forwarded speaker"}, "message": [
        _seg("text", text="Forwarded text"), _seg("forward", id="nested")]}]}


@pytest.mark.asyncio
async def test_satori_uses_wire_receipts_and_rejects_empty_mismatched_or_unsupported_operations(wire):
    content = str(Quote("23")) + str(Message(forward=True, content=[Message(forward=False, content=[Text("Part")])]))
    response = await wire.request(Api.MESSAGE_CREATE.value, {"channel_id": str(_GROUP), "content": content})
    assert response.status_code == 200, response.body.decode("utf-8", errors="replace")
    receipt = json.loads(response.body)[0]
    assert (receipt["id"], receipt["created_at"], receipt["channel"]["id"]) == (str(_REPLY_SEQ), _TIME * 1000, str(_GROUP))
    assert wire.calls[-1] == ("send_group_message", {"group_id": _GROUP, "message": [
        _seg("reply", message_seq=23), _seg("forward", messages=[{"user_id": _BOT, "sender_name": "Fixture Bot",
                                                                "segments": [_seg("text", text="Part")]}]),
    ]})
    response = await wire.request(Api.MESSAGE_CREATE.value, {"channel_id": f"private:{_MEMBER}", "content": "Private"})
    assert response.status_code == 200
    assert wire.calls[-1] == ("send_private_message", {"user_id": _MEMBER, "message": [_seg("text", text="Private")]})
    response = await wire.request(Api.MESSAGE_CREATE.value, {
        "channel_id": str(_GROUP), "content": '<image src="https://img.example.test/photo" no-cache/>',
    })
    assert response.status_code == 200
    assert wire.calls[-1] == ("send_group_message", {"group_id": _GROUP, "message": [
        _seg("image", uri="https://img.example.test/photo")]})
    wire.state.send = {}
    assert (await wire.request(Api.MESSAGE_CREATE.value, {"channel_id": str(_GROUP), "content": "Empty ack"})).status_code == 500
    response = await wire.request(Api.USER_GET.value, {"user_id": str(_MEMBER)})
    assert json.loads(response.body)["name"] == "Fixture user"
    assert "bio" not in json.loads(response.body)
    params = {"channel_id": str(_GROUP), "message_id": str(_REPLY_SEQ)}
    assert json.loads((await wire.request(Api.MESSAGE_GET.value, params)).body)["id"] == str(_REPLY_SEQ)
    wire.state.fetched_group = _OTHER_GROUP
    assert (await wire.request(Api.MESSAGE_GET.value, params)).status_code == 500
    before = len(wire.calls)
    assert (await wire.request(Api.MESSAGE_CREATE.value, {
        "channel_id": str(_GROUP), "content": "<message no-forward><message>Part</message></message>",
    })).status_code == 400
    assert (await wire.request("internal/milky/kick_group_member", {"group_id": _GROUP})).status_code == 404
    assert (await wire.request(Api.MESSAGE_GET.value, params, platform="qq")).status_code == 404
    assert len(wire.calls) == before


class _Dispatcher(dict):
    plugin = SimpleNamespace(module=SimpleNamespace(__name__=__name__))

    def __call__(self, function):
        self[function.__name__] = function
        return function


def _direct_protocol():
    spec = find_spec("entari_plugin_server")
    assert spec is not None and spec.origin is not None
    patch = spec_from_file_location("_milky_direct_fixture", Path(spec.origin).with_name("patch.py"))
    assert patch is not None and patch.loader is not None
    direct = module_from_spec(patch)
    patch.loader.exec_module(direct)
    return direct.DirectAdapterProtocol


@pytest_asyncio.fixture
async def qq_actor(wire):
    protocol = _direct_protocol()
    account = Account(wire.login, ApiInfo(), [], protocol)
    accounts = [account]
    account.protocol.server = wire.server

    def session(text, *, quote=None, login=wire.login):
        segments = [_seg("mention", user_id=_BOT), _seg("text", text=text)]
        if quote is not None:
            segments.insert(0, _seg("reply", message_seq=quote))
        native = event_from_wire(_event("message_receive", _message(50, _MEMBER, *segments)), wire.login)
        if login is wire.login:
            current = account
        else:
            current = Account(login, ApiInfo(), [], protocol)
            accounts.append(current)
        return Session(current, MessageCreatedEvent(current, native))

    def tools(**config):
        dispatcher = _Dispatcher()
        register_qq_tools(dispatcher, QQSettings(enabled=True, **config))
        return dispatcher

    try:
        yield SimpleNamespace(session=session, tools=tools)
    finally:
        for current in accounts:
            await current.protocol.session.close()


@pytest_asyncio.fixture
async def onebot_actor():
    class QQClientAdapter(OneBot11ReverseAdapter):
        def ensure(self, platform, self_id):
            return platform == "qq-client" and self_id in self.logins

    adapter = QQClientAdapter(OneBot11ReverseConfig(timeout=1))
    server = Server()
    server.apply(adapter)
    login = Login(sn=0, platform="qq-client", adapter="onebot", user=User(str(_BOT)))
    adapter.logins[str(_BOT)] = login
    state = SimpleNamespace(
        role="admin", group=_GROUP, member_group=_GROUP, file_group=_GROUP, recalled=False,
        message_id=_ONEBOT_REPLY_ID, speaker=_BOT, rejected=set(), upload={"file_id": "file-uploaded"},
        file_url="https://files.example.test/download?id=capability",
        send_message_id=67890,
    )
    calls = []

    class Peer:
        async def send_text(self, raw):
            frame = json.loads(raw)
            action, params = frame["action"], frame["params"]
            calls.append((action, params))
            match action:
                case "get_group_info":
                    data = {"group_id": _GROUP, "group_name": "Fixture group", "group_memo": "Updates"}
                case "get_group_member_info":
                    data = {"group_id": state.member_group, "user_id": params["user_id"], "role": state.role,
                            "card": "Speaker", "age": 21}
                case "_get_group_notice":
                    data = [{"sender_id": _MEMBER, "publish_time": _TIME,
                             "message": {"text": "Meeting Friday", "images": []}}]
                case "get_essence_msg_list":
                    data = [{"sender_nick": "Speaker", "sender_time": _TIME, "message_id": -321}]
                case "get_msg":
                    message_id = -321 if params["message_id"] == -321 else state.message_id
                    data = {"message_id": message_id, "message_type": "group", "group_id": state.group,
                            "sender": {"user_id": state.speaker}, "recalled": state.recalled,
                            "message": [{"type": "text", "data": {"text": "Highlights"}}]}
                case "get_group_root_files":
                    data = {"files": [], "folders": [{"group_id": _GROUP, "folder_id": "folder-A",
                                                       "folder_name": "Meetings", "total_file_count": 1}]}
                case "get_group_files_by_folder":
                    data = {"files": [{"group_id": state.file_group, "file_id": "/fixture-file", "busid": 102,
                                       "file_name": "meeting.txt", "file_size": 127, "upload_time": _TIME}],
                            "folders": []}
                case "get_group_file_url":
                    data = {"url": state.file_url}
                case "send_group_msg":
                    data = {"message_id": state.send_message_id}
                case "upload_group_file":
                    data = state.upload
                case "delete_msg" | "group_poke" | "set_msg_emoji_like":
                    data = None
                case _:
                    raise AssertionError(f"Unexpected OneBot action: {action}")
            reply = {"status": "ok", "retcode": 0, "data": data}
            if action in state.rejected:
                reply = {"status": "failed", "retcode": 1200, "message": "Native rejection", "data": None}
            connection.response_waiters[frame["echo"]].set_result(reply)

    connection = adapter.connections[str(_BOT)] = _Connection(adapter, Peer())
    protocol = _direct_protocol()
    account = Account(login, ApiInfo(), [], protocol)
    account.protocol.server = server

    def session(text, *, quote=None):
        content = str(Text(text))
        if quote is not None:
            content = str(Quote(str(quote))) + content
        event = Event(EventType.MESSAGE_CREATED, datetime.now(UTC), login,
                      channel=Channel(str(_GROUP), ChannelType.TEXT), guild=Guild(str(_GROUP)), user=User(str(_MEMBER)),
                      message=MessageObject(str(_ONEBOT_SOURCE_ID), content))
        return Session(account, MessageCreatedEvent(account, event))

    def tools(**qq_settings):
        dispatcher = _Dispatcher()
        register_qq_tools(dispatcher, QQSettings(enabled=True, **qq_settings))
        return dispatcher

    try:
        yield SimpleNamespace(session=session, tools=tools, calls=calls, state=state)
    finally:
        await account.protocol.session.close()
        server._tempdir.cleanup()


@pytest_asyncio.fixture
async def receipt_db(monkeypatch, tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'qq-receipts.sqlite'}")
    tables = [ChatScope.__table__, JournalMessage.__table__, JournalMessageVersion.__table__, JournalReceiptBinding.__table__]
    async with engine.begin() as connection:
        await connection.run_sync(lambda conn: ChatScope.metadata.create_all(conn, tables=tables))
    factory = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(qq_tools, "database_session", factory)

    async def record(group_id=_GROUP, *, platform="milky", message_id=_REPLY_SEQ, bot_id=_BOT):
        async with factory.begin() as db:
            db.add_all([
                ChatScope(id=7, platform=platform, account_id=str(bot_id), channel_id=str(group_id)),
                JournalMessage(id=8, scope_id=7, native_message_id=str(message_id), direction="outgoing",
                               speaker_id=str(bot_id), version=1),
                JournalMessageVersion(id=9, message_id=8, version=1, fingerprint="f" * 64),
                JournalReceiptBinding(scope_id=7, turn_id=10, session_id=11, event_id=12,
                                      native_message_id=str(message_id), fingerprint="f" * 64),
            ])

    try:
        yield record
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_recall_requires_fresh_native_role_exact_receipt_and_native_author(wire, qq_actor, receipt_db):
    tool = qq_actor.tools(allow_recall=True)["qq_recall_quoted_reply"]
    session = qq_actor.session("Could you remove your last reply?", quote=_REPLY_SEQ)
    access = AgentAccessContext(7, 11, 50, "unified-member", is_operator=True)

    wire.state.role = "member"
    with agent_access_scope(access), delivery_tool_scope(), pytest.raises(PermissionError, match="群主或管理员"):
        await tool(session)
    wire.state.role = "admin"
    with agent_access_scope(access), delivery_tool_scope(), pytest.raises(PermissionError, match="发送回执"):
        await tool(session)
    await receipt_db()
    wire.state.fetched_sender = _MEMBER
    with agent_access_scope(access), delivery_tool_scope(), pytest.raises(ForbiddenException):
        await tool(session)
    assert not any(method == "recall_group_message" for method, _ in wire.calls)

    wire.state.fetched_sender = _BOT
    wire.state.recall = None
    with agent_access_scope(access), delivery_tool_scope(), pytest.raises(ServerException):
        await tool(session)
    wire.state.recall = "denied"
    with agent_access_scope(access), delivery_tool_scope(), pytest.raises(ForbiddenException):
        await tool(session)
    wire.state.recall = {}
    with agent_access_scope(access), delivery_tool_scope():
        assert await tool(session) == {"recalled": True}
        assert wire.calls[-1] == ("recall_group_message", {"group_id": _GROUP, "message_seq": _REPLY_SEQ})
        with pytest.raises(PermissionError, match="不要重试"):
            await tool(session)


@pytest.mark.asyncio
async def test_tools_read_only_current_group_and_file_transfer_delivers_no_url_to_model(wire, qq_actor):
    tools = qq_actor.tools(allow_file_transfer=True, allow_interactions=True)
    access = AgentAccessContext(7, 11, 50, "unified-member")
    with agent_access_scope(access):
        session = qq_actor.session("What is new in the group?")
        assert await tools["qq_group_info"](session) == {"group_name": "Fixture group", "description": "Updates"}
        assert await tools["qq_group_essence"](session, page=101, limit=24) == {
            "messages": [{"content": "Highlights", "sender_name": "Speaker", "message_time": _TIME}], "next_page": None,
        }
        assert wire.calls[-1] == ("get_group_essence_messages", {"group_id": _GROUP, "page_index": 101, "page_size": 24})
        assert await tools["qq_group_member"](session, user_id=str(_MEMBER)) == {"card": "Speaker", "role": "admin"}
        assert (await tools["qq_group_announcements"](session))["announcements"] == [
            {"content": "Meeting Friday", "time": _TIME},
        ]
        assert wire.calls[-1] == ("get_group_announcements", {"group_id": _GROUP})
        with pytest.raises(RuntimeError, match="需要 Milky 或 OneBot"):
            await tools["qq_group_announcements"](qq_actor.session("Announcements?", login=replace(wire.login, adapter="qq", platform="qq")))

    download = tools["qq_group_file_download"]
    session = qq_actor.session("Please share the link to meeting.txt")
    with agent_access_scope(access), delivery_tool_scope(), llm_chat_delivery_scope(DeliveryState()):
        with pytest.raises(PermissionError, match="当前群文件夹中没有该文件"):
            await download(session, "other-group-file")
        result = await download(session, "current-file")
        with pytest.raises(PermissionError, match="不要重试"):
            await download(session, "current-file")
    assert result == {"file_name": "meeting.txt", "delivered": True}
    assert wire.calls[-1] == ("send_group_message", {"group_id": _GROUP, "message": [
        _seg("text", text=f"meeting.txt\n{wire.state.file_url}")]})

    upload = tools["qq_group_file_upload"]
    session = qq_actor.session("Share these two reports with our group")
    with agent_access_scope(access), delivery_tool_scope():
        wire.state.role = "member"
        with pytest.raises(PermissionError, match="群主或管理员"):
            await upload(session, "meeting.txt", "Report")
        wire.state.role = "admin"
        assert await upload(session, "meeting.txt", "Report") == {
            "uploaded": True, "file_name": "meeting.txt", "file_id": "file-uploaded",
        }
        with pytest.raises(PermissionError, match="不要重试"):
            await upload(session, "meeting.txt", "Report")
        assert (await upload(session, "notes.txt", "Notes"))["uploaded"] is True
    assert [params for method, params in wire.calls if method == "upload_group_file"] == [
        {"group_id": _GROUP, "parent_folder_id": "/", "file_uri": "base64://UmVwb3J0", "file_name": "meeting.txt"},
        {"group_id": _GROUP, "parent_folder_id": "/", "file_uri": "base64://Tm90ZXM=", "file_name": "notes.txt"},
    ]

    with agent_access_scope(access), delivery_tool_scope():
        interact = tools["qq_trigger_interaction"]
        session = qq_actor.session("Can you give me a poke and like this message?")
        assert await interact(session, "nudge") == {"sent": True, "action": "nudge"}
        assert await interact(session, "like") == {"sent": True, "action": "like"}
        with pytest.raises(PermissionError, match="不要重试"):
            await interact(session, "nudge")
    assert wire.calls[-2:] == [
        ("send_group_nudge", {"group_id": _GROUP, "user_id": _MEMBER}),
        ("send_group_message_reaction", {"group_id": _GROUP, "message_seq": 50, "reaction": "76", "is_add": True}),
    ]


@pytest.mark.asyncio
async def test_qq_client_onebot_scopes_group_reads_and_file_transfers(onebot_actor):
    peer = onebot_actor
    tools = peer.tools(allow_file_transfer=True)
    session = peer.session("Please get the latest group details and share the meeting file link")
    access = AgentAccessContext(7, 11, 50, "unified-member")
    with agent_access_scope(access), delivery_tool_scope(), llm_chat_delivery_scope(DeliveryState()):
        assert await tools["qq_group_info"](session) == {"group_name": "Fixture group", "description": "Updates"}
        assert await tools["qq_group_member"](session, user_id=1234) == {"card": "Speaker", "role": "admin"}
        assert peer.calls[-1] == ("get_group_member_info", {"group_id": _GROUP, "user_id": 1234, "no_cache": True})
        peer.state.member_group = _OTHER_GROUP
        with pytest.raises(PermissionError, match="不在当前群聊"):
            await tools["qq_group_member"](session, user_id=1234)
        peer.state.member_group = _GROUP
        assert (await tools["qq_group_announcements"](session))["announcements"] == [{"content": "Meeting Friday", "time": _TIME}]
        assert peer.calls[-1] == ("_get_group_notice", {"group_id": _GROUP})
        assert await tools["qq_group_essence"](session) == {
            "messages": [{"content": "Highlights", "sender_name": "Speaker", "message_time": _TIME}], "next_page": None,
        }
        assert peer.calls[-2:] == [("get_essence_msg_list", {"group_id": _GROUP}), ("get_msg", {"message_id": -321})]
        assert (await tools["qq_group_files"](session))["folders"] == [
            {"folder_id": "folder-A", "folder_name": "Meetings", "file_count": 1},
        ]
        assert peer.calls[-1] == ("get_group_root_files", {"group_id": _GROUP})
        assert (await tools["qq_group_files"](session, "folder-A"))["files"] == [
            {"file_id": "/fixture-file", "file_name": "meeting.txt", "file_size": 127, "uploaded_time": _TIME},
        ]
        assert peer.calls[-1] == ("get_group_files_by_folder", {"group_id": _GROUP, "folder_id": "folder-A"})
        download = tools["qq_group_file_download"]
        peer.state.file_group = _OTHER_GROUP
        with pytest.raises(PermissionError, match="不在当前群聊"):
            await download(session, "/fixture-file", "folder-A")
        assert not any(method == "get_group_file_url" for method, _ in peer.calls)
        peer.state.file_group = _GROUP
        assert await download(session, "/fixture-file", "folder-A") == {"file_name": "meeting.txt", "delivered": True}
        assert peer.calls[-2] == ("get_group_file_url", {"group_id": _GROUP, "file_id": "/fixture-file", "busid": 102})
        send_action, send_args = peer.calls[-1]
        assert send_action == "send_group_msg" and send_args["group_id"] == _GROUP
        assert send_args["message"] == [_seg("text", text=f"meeting.txt\n{peer.state.file_url}")]

        upload = tools["qq_group_file_upload"]
        assert await upload(session, "notes.txt", "Report") == {
            "uploaded": True, "file_name": "notes.txt", "file_id": "file-uploaded",
        }
        assert peer.calls[-1] == ("upload_group_file", {"group_id": _GROUP, "file": "base64://UmVwb3J0", "name": "notes.txt"})
        peer.state.upload = None
        with pytest.raises(RuntimeError):
            await upload(session, "missing-receipt.txt", "Report")
        with pytest.raises(PermissionError, match="不要重试"):
            await upload(session, "missing-receipt.txt", "Report")
        assert sum(method == "upload_group_file" for method, _ in peer.calls) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("mismatch", ["platform", "account", "group", "speaker", "id", "recalled"])
async def test_qq_client_onebot_never_recalls_mismatched_native_quotes(onebot_actor, receipt_db, mismatch):
    peer = onebot_actor
    await receipt_db(
        platform="onebot" if mismatch == "platform" else "qq-client",
        message_id=_ONEBOT_REPLY_ID,
        bot_id=_BOT + 1 if mismatch == "account" else _BOT,
    )
    if mismatch == "group":
        peer.state.group = _OTHER_GROUP
    elif mismatch == "speaker":
        peer.state.speaker = _MEMBER
    elif mismatch == "id":
        peer.state.message_id += 1
    elif mismatch == "recalled":
        peer.state.recalled = True
    access = AgentAccessContext(7, 11, 50, "unified-member")
    recall = peer.tools(allow_recall=True)["qq_recall_quoted_reply"]
    with agent_access_scope(access), delivery_tool_scope(), pytest.raises(PermissionError):
        await recall(peer.session("Please remove your previous reply", quote=_ONEBOT_REPLY_ID))
    assert all(method != "delete_msg" for method, _ in peer.calls)


@pytest.mark.asyncio
async def test_qq_client_onebot_routes_exact_quote_and_interactions_and_fences_failed_effects(onebot_actor, receipt_db):
    peer = onebot_actor
    await receipt_db(platform="qq-client", message_id=_ONEBOT_REPLY_ID)
    tools = peer.tools(allow_recall=True, allow_interactions=True)
    session = peer.session("Remove your reply, give me a poke and like this message", quote=_ONEBOT_REPLY_ID)
    access = AgentAccessContext(7, 11, 50, "unified-member")
    with agent_access_scope(access), delivery_tool_scope():
        assert await tools["qq_recall_quoted_reply"](session) == {"recalled": True}
        assert peer.calls[-2:] == [("get_msg", {"message_id": _ONEBOT_REPLY_ID}), ("delete_msg", {"message_id": _ONEBOT_REPLY_ID})]
        with pytest.raises(PermissionError, match="不要重试"):
            await tools["qq_recall_quoted_reply"](session)
        interact = tools["qq_trigger_interaction"]
        assert await interact(session, "nudge") == {"sent": True, "action": "nudge"}
        assert peer.calls[-1] == ("group_poke", {"group_id": _GROUP, "user_id": _MEMBER})
        assert await interact(session, "like") == {"sent": True, "action": "like"}
        assert peer.calls[-1] == ("set_msg_emoji_like", {"message_id": _ONEBOT_SOURCE_ID, "emoji_id": 76, "set": True})
    with agent_access_scope(access), delivery_tool_scope():
        before = len(peer.calls)
        peer.state.rejected.add("set_msg_emoji_like")
        with pytest.raises(ActionFailed, match="Native rejection"):
            await interact(session, "like")
        with pytest.raises(PermissionError, match="不要重试"):
            await interact(session, "like")
        assert peer.calls[before:] == [
            ("set_msg_emoji_like", {"message_id": _ONEBOT_SOURCE_ID, "emoji_id": 76, "set": True}),
        ]


@pytest.mark.asyncio
@pytest.mark.parametrize("native_id", [None, 0])
async def test_qq_client_onebot_does_not_confirm_unusable_link_receipts(onebot_actor, native_id):
    peer = onebot_actor
    peer.state.send_message_id = native_id
    download = peer.tools(allow_file_transfer=True)["qq_group_file_download"]
    session = peer.session("Share the meeting file link, please")
    access = AgentAccessContext(7, 11, 50, "unified-member")
    state = DeliveryState()
    with agent_access_scope(access), delivery_tool_scope(), llm_chat_delivery_scope(state):
        with pytest.raises(DeliveryError, match="no confirmed delivery receipt"):
            await download(session, "/fixture-file", "folder-A")
        with pytest.raises(PermissionError, match="不要重试"):
            await download(session, "/fixture-file", "folder-A")
    assert sum(method == "send_group_msg" for method, _ in peer.calls) == 1
    assert state.delivery_attempts == 1
    assert state.confirmed_deliveries == 0
