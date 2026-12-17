"""Consumer boundaries of topic workspaces, including an opt-in real Docker exercise."""

from __future__ import annotations

import asyncio
import os
from dataclasses import replace
from urllib.parse import urlsplit

import pytest
from aiohttp import ClientSession, web
from aiohttp.test_utils import TestServer

from utils.topic_workspace import store as state
from utils.topic_workspace.protocol import WorkspaceError, decode, encode
from utils.topic_workspace.publication import PublicationGateway
from utils.topic_workspace.relay_grant import RelayGrant
from utils.topic_workspace.store import WorkspaceKey, WorkspaceStore


ALICE = WorkspaceKey("qq", "bot-a", "group-a", 10, 20, "alice")
OTHER_GROUP = WorkspaceKey("qq", "bot-a", "group-b", 11, 21, "alice")


def test_persistent_jobs_and_files_are_scoped_to_native_account_topic_and_member(tmp_path):
    store = WorkspaceStore(tmp_path, 1024, 1)
    store.acquire()
    try:
        store.initialize()
        store.upload(ALICE, "report.html", b"<h1>A</h1>")
        ref = store.submit(ALICE, "sh", "cat report.html", 0, False, 20, "42", False, 2)
        for intruder in (OTHER_GROUP, replace(ALICE, member="bob"), replace(ALICE, account="bot-b"), replace(ALICE, topic=22)):
            with pytest.raises(WorkspaceError, match="unavailable"):
                store.status(intruder, ref)
            with pytest.raises(WorkspaceError, match="unavailable"):
                store.cancel(intruder, ref)
            with pytest.raises(WorkspaceError, match="unavailable"):
                store.source_files(intruder, ["report.html"])
        assert store.withdraw("qq", "bot-a", "group-b", "42") == []
        assert store.status(ALICE, ref)["status"] == "queued"
        assert decode(store.source_files(ALICE, ["report.html"])[0]["content"], 100) == b"<h1>A</h1>"
        assert store.cancel(ALICE, ref) == "cancelled"
        assert store.claim() is None
        assert [item["event"] for item in store.status(ALICE, ref)["events"]] == ["queued", "cancelled"]
        linked = store.submit(ALICE, "py", "print(1)", 0, False, 20, "43", True, 2, ("supplement",))
        unrelated = store.submit(OTHER_GROUP, "sh", "true", 0, False, 20, "supplement", False, 2)
        assert store.withdraw("qq", "bot-a", "group-a", "supplement") == [linked]
        assert store.status(ALICE, linked)["notice"] == "suppressed"
        assert store.status(OTHER_GROUP, unrelated)["status"] == "queued"
    finally:
        store.release()


def test_restart_never_reclaims_outstanding_work_or_replays_unknown_receipts(tmp_path, monkeypatch):
    now = 1000
    monkeypatch.setattr(state, "time", lambda: now)
    original = WorkspaceStore(tmp_path, 1024, 1)
    original.acquire()
    try:
        namespace = original.initialize()
        running = original.submit(ALICE, "sh", "true", 0, False, 30, "10", True, 3)
        assert original.claim()[0].ref == running
        assert original.started(running)
        queued = original.submit(OTHER_GROUP, "py", "print(1)", 0, False, 2, "11", True, 3)
        assert original.withdraw("qq", "bot-z", "group-a", "10") == []
        recipient = replace(ALICE, member="charlie")
        notifying = original.submit(recipient, "sh", "true", 0, False, 20, "12", True, 3)
        original.settle(notifying, "succeeded", {"stdout": "a private report"})
        assert original.notice(notifying, "pending", "started")
    finally:
        original.release()

    now += 3
    restarted = WorkspaceStore(tmp_path, 1024, 1)
    restarted.acquire()
    try:
        assert restarted.initialize() == namespace
        restarted.recover()
        assert restarted.status(ALICE, running)["status"] == "interrupted"
        assert restarted.status(ALICE, running)["notice"] == "suppressed"
        assert restarted.status(OTHER_GROUP, queued)["status"] == "timed_out"
        assert restarted.status(recipient, notifying)["notice"] == "unknown"
        assert restarted.notice_job(notifying) is None
        assert restarted.claim() is None
    finally:
        restarted.release()


@pytest.mark.asyncio
async def test_relay_rejects_mismatched_scope_and_enforces_quota_and_expiry(monkeypatch):
    import utils.topic_workspace.relay_grant as relay_module

    now = 10.0
    monkeypatch.setattr(relay_module, "monotonic", lambda: now)
    requests, receipts = [], []

    async def complete(prompt):
        requests.append(prompt)
        return "bounded response"

    async def used():
        receipts.append("used")

    grant = RelayGrant("one-job", ALICE, 8, 1)
    for job, owner, token in (("other-job", ALICE, grant.token), ("one-job", OTHER_GROUP, grant.token),
                              ("one-job", ALICE, "f" * 48)):
        assert "error" in await grant.request(job, owner, token, "question", complete, used)
    assert await grant.request("one-job", ALICE, grant.token, "authorized", complete, used) == {"text": "bounded response"}
    assert "error" in await grant.request("one-job", ALICE, grant.token, "over quota", complete, used)
    expires = RelayGrant("next-job", ALICE, 8, 2)
    now += 9
    assert "error" in await expires.request("next-job", ALICE, expires.token, "late", complete, used)
    assert requests == ["authorized"]
    assert receipts == ["used"]


@pytest.mark.asyncio
async def test_public_host_routes_only_approved_job_port_and_revocation_is_immediate():
    gateway = PublicationGateway("workspace-preview.net", [8080])
    seen = []

    async def service(ref, request, deadline):
        seen.append((ref, request))
        return {"status": 200, "content_type": "text/plain", "body": encode(b"isolated service"),
                "location": "http://127.0.0.1:8099", "set-cookie": "should-not-be-forwarded"}

    app = web.Application()

    async def route(request):
        return await gateway.dispatch(request, service)

    app.router.add_route("*", "/{rest:.*}", route)
    async with TestServer(app) as server, ClientSession() as client:
        gateway.runner = server.runner
        with pytest.raises(WorkspaceError, match="not authorized"):
            gateway.publish("one-job", 8099, 20)
        link = gateway.publish("one-job", 8080, 20)
        authority = urlsplit(link).netloc
        async with client.get(server.make_url("/private"), headers={"Host": "bot-admin.com"}) as response:
            assert response.status == 404
        async with client.post(server.make_url("/stable?port=8099"), headers={
            "Host": authority, "X-Forwarded-Host": "127.0.0.1:8099", "Authorization": "host key",
            "Cookie": "sid=private", "Content-Type": "text/plain",
        }, data=b"payload") as response:
            assert await response.text() == "isolated service"
            assert "Location" not in response.headers
            assert "Set-Cookie" not in response.headers
        assert seen == [("one-job", {"method": "POST", "port": 8080, "path": "/stable?port=8099",
                                    "body": encode(b"payload"), "content_type": "text/plain"})]
        assert gateway.revoke("one-job")
        async with client.get(server.make_url("/again"), headers={"Host": authority}) as response:
            assert response.status == 404
        assert len(seen) == 1


@pytest.mark.asyncio
async def test_missing_docker_image_does_not_execute_local_commands_or_queue_work(tmp_path):
    from plugins.llm_chat.workspaces.runtime import WorkspaceRuntime
    from plugins.llm_chat.workspaces.settings import WorkspaceSettings

    async def complete(job, prompt, files):
        pytest.fail("no model may run without an isolated backend")

    runtime = WorkspaceRuntime(WorkspaceSettings(enabled=True), tmp_path, complete, lambda _: None)
    try:
        with pytest.raises(WorkspaceError, match="No local Docker workspace image is configured"):
            await runtime.submit(ALICE, "print('should not run')", "py", 0, False, 0, "test", None)
        assert await runtime.status(ALICE, "") == {"jobs": []}
    finally:
        await runtime.close()


def test_completion_authorization_never_changes_the_requested_audience():
    from plugins.llm_chat.agent_context import AgentAccessContext
    from plugins.llm_chat.workspaces.native import permitted

    def access(text):
        return AgentAccessContext(1, 2, 3, "alice", authorized_work=text)

    assert permitted(access("跑完后在本群通知我"), "notification", group=True)
    assert not permitted(access("跑完后私聊通知我"), "notification", group=True)
    assert not permitted(access("跑完后在本群通知我"), "notification")
    assert not permitted(access("跑完后不要在本群通知我"), "notification", group=True)


@pytest.mark.asyncio
@pytest.mark.skipif(not os.environ.get("TOPIC_WORKSPACE_TEST_IMAGE"), reason="requires a prebuilt local Linux Docker image")
async def test_real_docker_executes_persists_and_terminates_workspace_jobs(tmp_path):
    from plugins.llm_chat.workspaces.runtime import WorkspaceRuntime
    from plugins.llm_chat.workspaces.settings import WorkspaceSettings

    async def complete(job, prompt, files):
        assert job.owner == ALICE
        assert prompt == "hello"
        return "scoped model reply"

    runtime = WorkspaceRuntime(WorkspaceSettings(enabled=True, image=os.environ["TOPIC_WORKSPACE_TEST_IMAGE"],
                                                 runtime=os.environ.get("TOPIC_WORKSPACE_TEST_RUNTIME", ""),
                                                 docker_socket=os.environ.get("TOPIC_WORKSPACE_TEST_SOCKET", ""),
                                                 max_parallel_jobs=1, memory_mb=128, relay_model="test-model"),
                               tmp_path, complete, print)

    async def submit(owner, command, language="sh", deadline=30, relay=False, notice=None):
        reply = await runtime.submit(owner, command, language, 0, relay, deadline, "original", notice)
        return reply["job_ref"]

    async def until(ref, *statuses):
        async with asyncio.timeout(16):
            while (report := await runtime.status(ALICE, ref))["status"] not in statuses:
                await asyncio.sleep(0.05)
            return report

    notices = []

    async def prepare(job):
        assert job.owner == ALICE

        async def send(before_start):
            await before_start()
            notices.append(job.status)
            return True

        return send

    try:
        await runtime.upload(ALICE, "input.txt", b"native-material")
        shell = await submit(ALICE, "cat input.txt; printf hello | workspace-relay; printf saved > persisted.txt",
                             relay=True, notice=prepare)
        result = await until(shell, "succeeded", "failed", "timed_out")
        assert result["status"] == "succeeded", result
        assert result["result"]["stdout"] == "native-materialscoped model reply\n"
        async with asyncio.timeout(2):
            while (await runtime.status(ALICE, shell))["notice"] != "confirmed":
                await asyncio.sleep(0.02)
        assert notices == ["succeeded"]
        py = await submit(ALICE, "import os, pathlib, socket; "
                          "assert {name for _, name in socket.if_nameindex()} == {'lo'}; "
                          "assert not os.path.exists('/var/run/docker.sock'); "
                          "print(pathlib.Path('persisted.txt').read_text())", "py")
        assert (await until(py, "succeeded", "failed"))["result"]["stdout"] == "saved\n"
        running = await submit(ALICE, "sleep 30")
        assert (await until(running, "running"))["status"] == "running"
        queued = await submit(OTHER_GROUP, "sleep 30")
        with pytest.raises(WorkspaceError, match="unavailable"):
            await runtime.cancel(OTHER_GROUP, running)
        assert (await runtime.cancel(OTHER_GROUP, queued))["status"] == "cancelled"
        assert (await runtime.cancel(ALICE, running))["status"] == "cancelled"
        deadline = await submit(ALICE, "sleep 30", deadline=5)
        assert (await until(deadline, "timed_out"))["status"] == "timed_out"
    finally:
        await runtime.close()
