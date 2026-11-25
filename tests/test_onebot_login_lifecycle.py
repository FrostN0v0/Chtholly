"""Verify OneBot login identity over the actual gateway and Satori WebSockets."""

import asyncio
from contextlib import AsyncExitStack, asynccontextmanager

import pytest
from aiohttp import ClientSession, web
from launart import Launart
from satori.const import EventType
from satori.model import Login, Opcode
from satori.server import Server
from aiohttp.test_utils import TestServer as PeerServer
from satori.adapters.onebot11.forward import OneBot11ForwardConfig, OneBot11ForwardAdapter
from satori.adapters.onebot11.reverse import OneBot11ReverseConfig, OneBot11ReverseAdapter


@asynccontextmanager
async def forward_gateway():
    connected = asyncio.get_running_loop().create_future()
    requests = asyncio.Queue()

    async def gateway(request):
        socket = web.WebSocketResponse()
        await socket.prepare(request)
        connected.set_result((socket.send_json, requests.get))
        async for frame in socket:
            requests.put_nowait(frame.json())
        return socket

    app = web.Application()
    app.router.add_get("/", gateway)
    async with PeerServer(app) as peer:
        yield str(peer.make_url("/").with_scheme("ws")), connected


@asynccontextmanager
async def satori_server(adapter):
    server = Server(port=0, uvicorn_options={"loop": "asyncio", "access_log": False})
    server.apply(adapter)
    manager = Launart()
    manager.add_component(server.asgi_service)
    manager.add_component(server)
    running = asyncio.create_task(manager.launch())
    try:
        await adapter.status.wait_for("blocking")
        listener = server.asgi_service.server
        while not listener.started:
            await asyncio.sleep(0.01)
        port = listener.servers[0].sockets[0].getsockname()[1]
        yield f"http://127.0.0.1:{port}"
    finally:
        manager.status.exiting = True
        if group := manager.task_group:
            group.stop = True
            if group.blocking_task is not None:
                group.blocking_task.cancel()
        await asyncio.wait_for(running, 10)


async def exchange(peer, events, user_id, event_type):
    send, receive = peer
    await send({"post_type": "meta_event", "meta_event_type": "lifecycle", "sub_type": "connect", "self_id": user_id})
    request = await receive()
    assert request["action"] == "get_login_info"
    await send({"status": "ok", "echo": request["echo"], "data": {"nickname": f"bot-{user_id}"}})
    frame = await events.receive_json()
    assert frame["op"] == Opcode.EVENT
    assert frame["body"]["type"] == event_type
    login = Login.parse(frame["body"]["login"])
    assert (login.platform, login.adapter, login.user.id) == ("qq-client", "onebot", str(user_id))
    return login.identifier


@pytest.mark.parametrize("direction", ["forward", "reverse"])
async def test_meta_and_updates_preserve_published_account_identifiers(direction):
    async with asyncio.timeout(15), AsyncExitStack() as stack:
        if direction == "forward":
            endpoint, connected = await stack.enter_async_context(forward_gateway())
            adapter = OneBot11ForwardAdapter(OneBot11ForwardConfig(endpoint))
        else:
            connected = None
            adapter = OneBot11ReverseAdapter(OneBot11ReverseConfig())
        base = await stack.enter_async_context(satori_server(adapter))
        client = await stack.enter_async_context(ClientSession())
        events = await stack.enter_async_context(client.ws_connect(f"{base}/v1/events"))
        await events.send_json({"op": Opcode.IDENTIFY, "body": {}})
        assert (await events.receive_json())["op"] == Opcode.READY
        published = {}
        for user_id in (101, 202):
            if connected is None:
                socket = await stack.enter_async_context(
                    client.ws_connect(f"{base}/onebot/v11/ws", headers={"X-Self-ID": str(user_id)})
                )
                peer = socket.send_json, socket.receive_json
            else:
                peer = await connected
            published[str(user_id)] = await exchange(peer, events, user_id, EventType.LOGIN_ADDED)
        async with client.post(f"{base}/v1/meta") as response:
            response.raise_for_status()
            logins = [Login.parse(item) for item in (await response.json())["logins"]]
        assert {login.user.id: login.identifier for login in logins} == published
        assert await exchange(peer, events, 202, EventType.LOGIN_UPDATED) == published["202"]
