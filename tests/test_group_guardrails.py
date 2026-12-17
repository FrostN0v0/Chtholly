"""Group quotas and approval decisions at the actual message delivery boundary."""

from __future__ import annotations

import asyncio
import base64
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock

import httpx
import pytest
import pytest_asyncio
from arclet.entari import MessageChain, MessageCreatedEvent, Session
from arclet.entari.config import EntariConfig
from arclet.entari.event.api import SendRequest
from arclet.entari.session import EntariProtocol
from arclet.letoderea import Scope
from entari_plugin_webui.api.deps import require_auth
from fastapi import FastAPI
from satori import Channel, ChannelType, Event, EventType, Image, Login, User
from satori.client import Account, ApiInfo
from satori.const import Api
from satori.model import MessageObject
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from plugins.llm_chat import guardrails
from plugins.llm_chat.core.delivery import DeliveryError, DeliveryRejected, DeliveryState, llm_chat_delivery_scope
from plugins.llm_chat.group_delivery import group_delivery_scope, install_group_delivery, send_guarded_group_output
from plugins.llm_chat.guardrails import GroupBudgetExceeded, daily_group_usage, guarded_model_call, guardrail_turn
from plugins.llm_chat.guardrails.settings import GroupGuardrailSettings, GuardrailSettings
from plugins.llm_chat.guardrails.webui import create_review_router
from plugins.llm_chat.prepared_media import prepare_media, prepared_media_scope
from plugins.llm_chat.tools.send_msg import SendMsgToolContext, register_send_msg
from plugins.llm_chat.turn_lifecycle import ActiveChatTurn


class _Dispatcher:
    plugin = SimpleNamespace(module=SimpleNamespace(__name__=__name__))

    def __call__(self, function):
        return function


async def _no_participant(_session, _reference):
    return None


_send_msg = cast(Any, register_send_msg(cast(Any, _Dispatcher()), SendMsgToolContext(_no_participant)))
_PNG = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+/l+AAAAAASUVORK5CYII=")
_URL = "/api/llm-chat/reviews/messages"


@pytest_asyncio.fixture
async def guard(tmp_path, monkeypatch):
    if not hasattr(EntariConfig, "instance"):
        config = tmp_path / "entari.yml"
        config.write_text("basic: {}\nplugins: {}\n", encoding="utf-8")
        monkeypatch.setattr(EntariConfig, "instance", EntariConfig.load(config), raising=False)
    instant = [datetime(2026, 1, 1, 23, 59, tzinfo=UTC)]
    engine = create_async_engine(f"sqlite+aiosqlite:///{(tmp_path / 'guardrail.sqlite').as_posix()}")
    factory = async_sessionmaker(engine, expire_on_commit=False)
    account = Account(Login(sn=0, platform="qq-client", adapter="onebot", user=User("bot")), ApiInfo(), [], EntariProtocol)
    wire: list[MessageChain] = []
    ack = [True]
    requests = {}
    observer = Scope.of()

    async def capture(event: SendRequest) -> None:
        if event.account is account:
            requests[str(event.message)] = event.message

    observer.register(capture, event=SendRequest, priority=-1000)

    async def call_api(action, params):
        if action == Api.CHANNEL_GET:
            return {"id": params["channel_id"], "type": ChannelType.TEXT.value}
        assert action == Api.MESSAGE_CREATE
        wire.append(requests[params["content"]])
        return [{"id": str(len(wire)), "content": params["content"]}] if ack[0] else []

    monkeypatch.setattr(account.protocol, "call_api", call_api)
    disposers = [install_group_delivery()]

    def install(**policy):
        settings = GuardrailSettings(enabled=True, groups={"group": GroupGuardrailSettings(**policy)})
        dispose = guardrails.install_guardrails(SimpleNamespace(guardrails=settings), session_factory=factory,
                                               clock=lambda: instant[0])
        disposers.append(dispose)
        return dispose

    def source(message_id: str, member: str = "member") -> Session:
        event = Event(EventType.MESSAGE_CREATED, datetime.now(), account.self_info,
                      channel=Channel("group", ChannelType.TEXT), user=User(member),
                      message=MessageObject(message_id, "request"))
        return Session(account, MessageCreatedEvent(account, event))

    def client() -> httpx.AsyncClient:
        app = FastAPI()
        assert guardrails._RUNTIME is not None
        app.include_router(create_review_router(guardrails._RUNTIME.reviews))
        app.dependency_overrides[require_auth] = lambda: object()
        return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://webui.test")

    workers: list[asyncio.Task] = []

    def spawn(coroutine):
        task = asyncio.create_task(coroutine)
        workers.append(task)
        return task

    try:
        yield SimpleNamespace(install=install, source=source, client=client, instant=instant, wire=wire, ack=ack,
                              spawn=spawn)
    finally:
        for task in workers:
            if not task.done():
                task.cancel()
        await asyncio.gather(*workers, return_exceptions=True)
        for dispose in reversed(disposers):
            await dispose()
        removals = observer.dispose()
        if removals:
            await asyncio.gather(*removals)
        await account.protocol.session.close()
        await engine.dispose()


async def _pending(client: httpx.AsyncClient, source: str) -> str:
    async with asyncio.timeout(2):
        while True:
            rows = (await client.get(_URL, params={"pending": "true"})).json()["items"]
            for row in rows:
                if row["source_id"] == source and row["can_reject"]:
                    return row["ref"]


async def _decision(client: httpx.AsyncClient, ref: str, action: str, **kwargs):
    return await client.post(f"{_URL}/{ref}/decision", headers={"Origin": "http://webui.test"},
                             json={"action": action, **kwargs})


def _final(session: Session, state: DeliveryState) -> ActiveChatTurn:
    return ActiveChatTurn(channel_id=session.channel.id, user_message_id=1, delivery_state=state,
                          append_history=AsyncMock(), delete_history=AsyncMock(), warn=pytest.fail)


async def _send_final(session: Session, text: str) -> bool:
    async with guardrail_turn(session) as admitted:
        assert admitted
        with group_delivery_scope(session):
            return await _final(session, DeliveryState()).deliver_model_reply(session, text)


async def test_first_turn_is_admitted_before_bounded_fifo_and_cancellation_releases_waiter(guard) -> None:
    guard.install(group_concurrency=2, member_concurrency=1, queue_capacity=2)
    entered: list[str] = []
    queued_second, queued_other, release = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def run(name, member, ready):
        ready.set()
        async with guardrail_turn(guard.source(name, member)) as admitted:
            assert admitted
            entered.append(name)
            await release.wait()

    async with guardrail_turn(guard.source("first")) as admitted:
        assert admitted
        entered.append("first")
        second = guard.spawn(run("second", "member", queued_second))
        await queued_second.wait()
        other = guard.spawn(run("other", "different", queued_other))
        await queued_other.wait()
        try:
            async with guardrail_turn(guard.source("overflow", "third")) as allowed:
                assert not allowed
            assert entered == ["first"]  # The second same-member request is the FIFO head.
            second.cancel()
            with pytest.raises(asyncio.CancelledError):
                await second
            release.set()
            await asyncio.wait_for(other, 1)
            assert entered == ["first", "other"]
        finally:
            for worker in (second, other):
                if not worker.done():
                    worker.cancel()
            await asyncio.gather(second, other, return_exceptions=True)
    async with guardrail_turn(guard.source("next")) as admitted:
        assert admitted


async def test_actual_usage_blocks_further_provider_calls_and_persists_across_utc_days(guard) -> None:
    dispose = guard.install(daily_token_limit=8)
    provider = AsyncMock(return_value={"usage": {"prompt_tokens": 5, "completion_tokens": 4}})

    async def call():
        return await guarded_model_call(provider, usage=lambda response: response["usage"])

    async with guardrail_turn(guard.source("first")) as admitted:
        assert admitted
        await call()
        with pytest.raises(GroupBudgetExceeded):
            await call()
    assert provider.await_count == 1
    assert await daily_group_usage("qq-client", "bot", "group") == 9
    await dispose()
    guard.install(daily_token_limit=8)
    async with guardrail_turn(guard.source("still-today")) as admitted:
        assert not admitted
    yesterday = guard.instant[0].date()
    guard.instant[0] += timedelta(minutes=2)
    async with guardrail_turn(guard.source("next-day")) as admitted:
        assert admitted
        await call()
    assert provider.await_count == 2
    assert await daily_group_usage("qq-client", "bot", "group", day=yesterday) == 9
    assert await daily_group_usage("qq-client", "bot", "group") == 9


async def test_final_delivery_waits_for_review_and_sends_only_the_modified_text(guard) -> None:
    guard.install(review="all")
    async with guard.client() as client:
        first = guard.spawn(_send_final(guard.source("first"), "Original reply"))
        ref = await _pending(client, "first")
        assert guard.wire == []
        cross_site = await client.post(f"{_URL}/{ref}/decision", headers={"Origin": "http://elsewhere.test"},
                                       json={"action": "approve"})
        assert cross_site.status_code == 403
        assert guard.wire == []
        result, duplicate = await asyncio.gather(_decision(client, ref, "modify", text="Edited reply"),
                                                 _decision(client, ref, "modify", text="Edited reply"))
        assert sorted([result.status_code, duplicate.status_code]) == [200, 409]
        assert await asyncio.wait_for(first, 1)
        assert [chain.extract_plain_text() for chain in guard.wire] == ["Edited reply"]
        second = guard.spawn(_send_final(guard.source("second"), "Must not send"))
        rejected = await _pending(client, "second")
        assert (await _decision(client, rejected, "reject")).status_code == 200
        with pytest.raises(DeliveryRejected):
            await asyncio.wait_for(second, 1)
        assert (await _decision(client, rejected, "approve")).status_code == 409
        assert [chain.extract_plain_text() for chain in guard.wire] == ["Edited reply"]


async def test_send_msg_image_requires_admin_review_and_unknown_receipt_cannot_replay(guard) -> None:
    guard.install(review="images")
    source = guard.source("media")
    state = DeliveryState()
    guard.ack[0] = False

    async def send():
        # Even without a group pacing scope, the shared native send is reviewed.
        with llm_chat_delivery_scope(state):
            async with prepared_media_scope():
                record = prepare_media(source, Image.of(raw=_PNG, mime="image/png"),
                                       byte_count=len(_PNG), tool_name="prepare_image")
                return await _send_msg(source, [{"type": "media", "media_ref": record["media_ref"]}])

    async with guard.client() as client:
        work = guard.spawn(send())
        ref = await _pending(client, "media")
        assert guard.wire == []
        image = await client.get(f"{_URL}/{ref}/images/1")
        assert image.json()["image"] == Image.of(raw=_PNG, mime="image/png").src
        client._transport.app.dependency_overrides[require_auth] = lambda: None
        assert (await _decision(client, ref, "approve")).status_code == 401
        client._transport.app.dependency_overrides[require_auth] = lambda: object()
        assert (await _decision(client, ref, "approve")).status_code == 200
        with pytest.raises(DeliveryError, match="unknown"):
            await asyncio.wait_for(work, 1)
        assert (await _decision(client, ref, "approve")).status_code == 409
        assert len(guard.wire) == 1
        assert state.delivery_attempts == 1 and state.confirmed_deliveries == 0
        rows = (await client.get(_URL)).json()["items"]
        assert [(row["ref"], row["status"]) for row in rows] == [(ref, "unknown")]


async def test_expired_and_cancelled_reviews_never_resume_in_a_new_runtime(guard) -> None:
    dispose = guard.install(review="all", review_timeout_seconds=1)
    async with guard.client() as client:
        expiring = guard.spawn(_send_final(guard.source("expiring"), "Expired reply"))
        expired_ref = await _pending(client, "expiring")
        with pytest.raises(DeliveryRejected, match="expired"):
            await asyncio.wait_for(expiring, 2)
        assert (await _decision(client, expired_ref, "approve")).status_code == 409
        recalled = guard.spawn(_send_final(guard.source("recalled"), "Cancelled reply"))
        recalled_ref = await _pending(client, "recalled")
        recalled.cancel()
        with pytest.raises(asyncio.CancelledError):
            await recalled
        await dispose()
    guard.install(review="all")
    async with guard.client() as client:
        assert (await _decision(client, recalled_ref, "approve")).status_code == 409
        rows = (await client.get(_URL)).json()["items"]
        assert {row["ref"]: row["status"] for row in rows} == {expired_ref: "expired", recalled_ref: "cancelled"}
    assert guard.wire == []


async def test_background_output_revalidates_authority_after_review(guard) -> None:
    guard.install(review="all")
    calls: list[str] = []
    valid = True

    async def validate() -> None:
        calls.append("validated")
        if not valid:
            raise DeliveryRejected("Source is no longer valid")

    async with guard.client() as client:
        work = guard.spawn(send_guarded_group_output(guard.source("notification"), "Result is ready",
                                                    before_start=validate))
        ref = await _pending(client, "notification")
        assert calls == [] and guard.wire == []
        valid = False
        assert (await _decision(client, ref, "approve")).status_code == 200
        with pytest.raises(DeliveryRejected, match="Source is no longer valid"):
            await asyncio.wait_for(work, 1)
        assert calls == ["validated"] and guard.wire == []


async def test_new_runtime_never_restores_orphaned_pending_review(guard) -> None:
    stop_old = guard.install(review="all")
    async with guard.client() as old_client:
        work = guard.spawn(_send_final(guard.source("interrupted"), "Interrupted reply"))
        ref = await _pending(old_client, "interrupted")
    guard.install(review="all")
    async with guard.client() as new_client:
        rows = (await new_client.get(_URL)).json()["items"]
        assert [(row["ref"], row["status"]) for row in rows] == [(ref, "interrupted")]
        assert (await _decision(new_client, ref, "approve")).status_code == 409
        assert guard.wire == []
    await stop_old()
    with pytest.raises(asyncio.CancelledError):
        await work
