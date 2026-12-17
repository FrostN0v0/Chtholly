"""Exercise exact model-selected reply targets at the native send boundary."""

from __future__ import annotations

import asyncio
from datetime import timedelta
from contextlib import contextmanager

import pytest
import pytest_asyncio
from satori import Event, Quote, EventType, MessageObject
from arclet.entari.event.base import MessageDeletedEvent
from native_chat_helpers import NOW, scope, native_tools

from plugins.llm_chat import db, reply_record
from plugins.llm_chat.reply_record import register_reply_input, group_reply_targets_scope
from plugins.llm_chat.channel_turns import revoke_source_message
from plugins.llm_chat.core.delivery import DeliveryState, DeliveryRejected, llm_chat_delivery_scope
from plugins.llm_chat.group_delivery import group_delivery_scope
from plugins.llm_chat.tools.send_msg import SendMsgToolContext, register_send_msg
from plugins.llm_chat.conversation_journal import store, runtime

pytest_plugins = ["native_chat_helpers"]


@pytest_asyncio.fixture
async def group_scope(chat_db, monkeypatch):
    monkeypatch.setattr(store, "_READY", False)
    monkeypatch.setattr(db, "get_session", chat_db.factory)
    await store.initialize_journal_store(session_factory=chat_db.factory, now=NOW)
    return await scope(chat_db)


@contextmanager
def live_turn(root, scope_id):
    state = DeliveryState()
    with group_delivery_scope(root), group_reply_targets_scope(root, scope_id), llm_chat_delivery_scope(state):
        yield state


async def no_mention(*_args):
    pytest.fail("A native reply must not resolve or send a mention")


def text(value):
    return [{"type": "text", "text": value}]


def quote_targets(native_transport):
    return [
        [element.id for element in MessageObject("receipt", call["content"]).message if isinstance(element, Quote)]
        for call in native_transport.network.wire
    ]


def deletion(session):
    return MessageDeletedEvent(session.account, Event(
        EventType.MESSAGE_DELETED, NOW + timedelta(seconds=1), session.account.self_info,
        channel=session.channel, message=MessageObject(session.event.message.id, ""), user=session.user,
    ))


async def test_two_members_receive_separate_native_replies_to_their_actual_input(group_scope, native_transport):
    alice = native_transport.session(message="701")
    bob = native_transport.session(
        user="platform-bob", message="702", content='<quote id="700"/>Bob’s reply',
    )
    async with native_tools() as dispatcher:
        send = register_send_msg(dispatcher, SendMsgToolContext(no_mention)).callable_target
        with live_turn(alice, group_scope.id) as state:
            alice_ref, bob_ref = register_reply_input(alice), register_reply_input(bob)
            for manufactured in ("702", "700", "reply_" + "0" * 32):
                with pytest.raises(DeliveryRejected, match="current group inputs"):
                    await send(alice, text("Wrong target"), reply_to_ref=manufactured)
            await send(alice, text("For everyone"))
            await send(alice, text("For Bob"), reply_to_ref=bob_ref)
            await send(alice, text("For Alice"), reply_to_ref=alice_ref)

    assert quote_targets(native_transport) == [[], ["702"], ["701"]]
    assert state.delivered_texts == ["For everyone", "For Bob", "For Alice"]


async def test_reply_refs_are_bound_to_the_original_group_turn(group_scope, native_transport):
    alice = native_transport.session(message="reused-native-id")
    foreign = native_transport.session(channel="other-group", message="reused-native-id")
    same_group_next_turn = native_transport.session(message="next")
    gate = asyncio.Event()
    async with native_tools() as dispatcher:
        send = register_send_msg(dispatcher, SendMsgToolContext(no_mention)).callable_target
        with live_turn(alice, group_scope.id):
            old_ref = register_reply_input(alice)
            assert old_ref is not None
            assert register_reply_input(foreign) is None
            with pytest.raises(DeliveryRejected, match="current group inputs"):
                await send(foreign, text("Wrong group"), reply_to_ref=old_ref)

            async def late_send():
                await gate.wait()
                await send(alice, text("Closed turn"), reply_to_ref=old_ref)

            inherited = asyncio.create_task(late_send())
        gate.set()
        with pytest.raises(DeliveryRejected, match="current group inputs"):
            await inherited
        with live_turn(same_group_next_turn, group_scope.id):
            with pytest.raises(DeliveryRejected, match="current group inputs"):
                await send(same_group_next_turn, text("Stale turn"), reply_to_ref=old_ref)
            await send(same_group_next_turn, text("New turn"), reply_to_ref=register_reply_input(same_group_next_turn))

    assert quote_targets(native_transport) == [["next"]]


async def test_a_persisted_recall_cannot_be_quoted_even_if_seen_before_the_watch(
    group_scope, native_transport, chat_db,
):
    alice = native_transport.session(message="alice")
    bob = native_transport.session(user="platform-bob", message="recalled-bob")
    await runtime.observe_native_event(bob.event, session_factory=chat_db.factory)
    await runtime.observe_native_event(deletion(bob), mutation="delete", session_factory=chat_db.factory)

    async with native_tools() as dispatcher:
        send = register_send_msg(dispatcher, SendMsgToolContext(no_mention)).callable_target
        with live_turn(alice, group_scope.id) as state:
            alice_ref, bob_ref = register_reply_input(alice), register_reply_input(bob)
            with pytest.raises(DeliveryRejected, match="no longer available"):
                await send(alice, text("Do not quote recalled content"), reply_to_ref=bob_ref)
            await send(alice, text("Alice is unaffected"), reply_to_ref=alice_ref)

    assert quote_targets(native_transport) == [["alice"]]
    assert state.delivery_attempts == state.confirmed_deliveries == 1


async def test_recall_during_final_verification_cannot_reach_transport(
    group_scope, native_transport, monkeypatch,
):
    alice = native_transport.session(message="root")
    bob = native_transport.session(user="platform-bob", message="bob-to-recall")
    foreign = native_transport.session(channel="other-group", message="bob-to-recall")
    checked, continue_check = asyncio.Event(), asyncio.Event()
    native_input_current = reply_record.native_input_current

    async def suspended_check(session, scope_id, native_id):
        current = await native_input_current(session, scope_id, native_id)
        if native_id == "bob-to-recall" and not checked.is_set():
            checked.set()
            await continue_check.wait()
        return current

    monkeypatch.setattr(reply_record, "native_input_current", suspended_check)
    async with native_tools() as dispatcher:
        send = register_send_msg(dispatcher, SendMsgToolContext(no_mention)).callable_target
        with live_turn(alice, group_scope.id) as state:
            alice_ref, bob_ref = register_reply_input(alice), register_reply_input(bob)
            revoke_source_message(deletion(foreign))
            pending = asyncio.create_task(send(alice, text("Answer for Bob"), reply_to_ref=bob_ref))
            try:
                async with asyncio.timeout(2):
                    await checked.wait()
                revoke_source_message(deletion(bob))
                continue_check.set()
                with pytest.raises(DeliveryRejected, match="no longer available"):
                    await pending
            finally:
                if not pending.done():
                    pending.cancel()
                    await asyncio.gather(pending, return_exceptions=True)
            await send(alice, text("Answer for Alice"), reply_to_ref=alice_ref)

    assert quote_targets(native_transport) == [["root"]]
    assert state.delivered_texts == ["Answer for Alice"]
