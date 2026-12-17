"""Conversation bubbles, model-authored replies and useful final supplements."""

from __future__ import annotations

import json
import asyncio

import pytest
from arclet.entari import MessageChain
from arclet.entari.const import ITEM_SESSION
from arclet.letoderea import Contexts
from native_chat_helpers import install_provider, native_tools, response, tool_call

from plugins.llm_chat.agent_context import AgentAccessContext
from plugins.llm_chat.core.delivery import DeliveryState, DeliveryLimits
from plugins.llm_chat.core.tool_trace import ToolTraceRecorder
from plugins.llm_chat.generation import response_content, generate_chat_response
from plugins.llm_chat.turn_lifecycle import ActiveChatTurn
from plugins.llm_chat.group_delivery import group_delivery_scope
from plugins.llm_chat.tools.send_msg import SendMsgToolContext, register_send_msg
from plugins.llm_chat.web.policy import WebAccessLimits

pytest_plugins = ["native_chat_helpers"]


def _turn(session):
    history = []

    async def append(*row):
        history.append(row[-1])

    async def delete(_message_id):
        raise AssertionError("A turn with confirmed output must not roll back its input")

    state = DeliveryState(limits=DeliveryLimits(0, 0, 0))
    return ActiveChatTurn(session.channel.id, 1, state, append, delete, lambda _text: None), history


def _texts(transport):
    return [MessageChain.of(item["content"]).extract_plain_text() for item in transport.network.wire]


@pytest.mark.parametrize(
    ("candidate", "visible"),
    [
        ("回来就好。\r\n\r\n坐一会儿吧。", ["回来就好。", "坐一会儿吧。"]),
        ("先照这个来：\r\n- 第一项\r\n- 第二项", ["先照这个来：\r\n- 第一项\r\n- 第二项"]),
        ("    first()\n    second()", ["    first()\n    second()"]),
        (
            "这里是原样写法：\n```py\nvalue = r'\\n'\nprint(value)\n```",
            ["这里是原样写法：\n```py\nvalue = r'\\n'\nprint(value)\n```"],
        ),
        ("位置 | 时间\n--- | ---\n公园 | 10:00", ["位置 | 时间\n--- | ---\n公园 | 10:00"]),
    ],
)
async def test_final_reply_keeps_structured_blocks_and_splits_prose(native_transport, candidate, visible):
    session = native_transport.session()
    turn, history = _turn(session)
    assert await turn.deliver_model_reply(session, candidate)
    await turn.persist_delivered_text()
    assert _texts(native_transport) == visible
    assert len(native_transport.network.receipts) == len(visible)
    assert history == ["\n\n".join(visible)]


async def test_structured_tool_send_keeps_order_and_explicit_line_break(native_transport, monkeypatch):
    session = native_transport.session()
    state = DeliveryState()

    async def no_mention(_session, _reference):
        raise AssertionError("This list has no mention")

    segments = [
        {"type": "text", "text": "- 一"}, {"type": "break"},
        {"type": "text", "text": "- 二 "}, {"type": "style", "style": "code", "text": "f(2)"},
    ]
    install_provider(monkeypatch, [
        response(calls=[tool_call("send_msg", {"segments": segments}, "list")]),
        response("[END_OF_RESPONSE]"),
    ])
    async with native_tools() as dispatcher:
        register_send_msg(dispatcher, SendMsgToolContext(no_mention))
        await generate_chat_response(
            [{"role": "user", "content": "列出两项和调用方式。"}],
            system="Preserve the supplied list and inline code.", model="test-model", channel_id=session.channel.id,
            ctx=Contexts({ITEM_SESSION: session}), web_limits=WebAccessLimits(0, 0, 0), delivery_state=state,
        )
    (wire,) = native_transport.network.wire
    chain = MessageChain.of(wire["content"])
    assert [segment.tag for segment in chain] == ["text", "br", "text", "code"]
    assert state.delivered_texts == ["- 一\n- 二 f(2)"]


async def test_final_multibubble_unknown_send_never_reaches_the_remainder(native_transport):
    session = native_transport.session()
    turn, history = _turn(session)
    native_transport.network.hold = "这句结果未知"

    task = asyncio.create_task(turn.deliver_model_reply(session, "第一句已送达\n这句结果未知\n第三句不应发送"))
    try:
        await asyncio.wait_for(native_transport.network.entered.wait(), 2)
        native_transport.network.outcome = "unknown"
        native_transport.network.release.set()
        with pytest.raises(TimeoutError):
            await task
    finally:
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    assert _texts(native_transport) == ["第一句已送达", "这句结果未知"]
    assert len(native_transport.network.receipts) == 1
    assert history == ["第一句已送达"]


@pytest.mark.parametrize(
    ("final", "supplement"),
    [
        ("也就是说，从车站走到会场大约十分钟，走路就能到。", ""),
        (
            "也就是说，从车站走到会场大约十分钟，走路就能到。\n到了门口，我在右边那棵树下等你呀。",
            "到了门口，我在右边那棵树下等你呀。",
        ),
        ("从车站走到会场大约要二十分钟，走路就能到。", "从车站走到会场大约要二十分钟，走路就能到。"),
        ("从车站走到会场大约要十分钟，骑车就能到。", "从车站走到会场大约要十分钟，骑车就能到。"),
    ],
)
async def test_confirmed_native_send_suppresses_rephrased_tail_only(native_transport, monkeypatch, final, supplement):
    sent = "从车站走到会场大约要十分钟，走路就能到。"
    session = native_transport.session()
    turn, history = _turn(session)

    async def no_mention(_session, _reference):
        raise AssertionError("This text has no mention")

    async def complete(candidate):
        assert await turn.deliver_model_reply(session, response_content(candidate))
        await turn.persist_delivered_text()

    install_provider(monkeypatch, [
        response(calls=[tool_call("send_msg", {"segments": [{"type": "text", "text": sent}]}, "reply")]),
        response(final),
    ])
    async with native_tools() as dispatcher:
        register_send_msg(dispatcher, SendMsgToolContext(no_mention))
        await generate_chat_response(
            [{"role": "user", "content": "从车站怎么走过来？"}],
            system="Answer naturally.", model="test-model", channel_id=session.channel.id,
            ctx=Contexts({ITEM_SESSION: session}), web_limits=WebAccessLimits(0, 0, 0),
            delivery_state=turn.delivery_state, complete=complete,
        )
    expected = [sent, supplement] if supplement else [sent]
    assert _texts(native_transport) == expected
    assert len(native_transport.network.receipts) == len(expected)
    assert history == ["\n\n".join(expected)]


async def test_long_research_sends_only_the_model_answer(native_transport, monkeypatch):
    session = native_transport.session()
    turn, history = _turn(session)
    trace = ToolTraceRecorder()
    queries = [str(i) for i in range(10)]
    queried = []

    async def web_search(query: str):
        queried.append(query)
        await asyncio.sleep(0)
        return {"evidence": query}

    answer = "查到了，东门换了位置，改从西门进去就好。"

    def after_search(payload):
        results = [json.loads(message["content"]) for message in payload["messages"] if message["role"] == "tool"]
        assert len(results) == len(queries)
        assert all(result["ok"] is True for result in results)
        assert native_transport.network.wire == []
        return response(answer)

    async def complete(candidate):
        assert await turn.deliver_model_reply(session, response_content(candidate))
        await turn.persist_delivered_text()

    install_provider(monkeypatch, [
        response(calls=[tool_call("web_search", {"query": query}, f"lookup-{query}") for query in queries]),
        after_search,
    ])
    async with native_tools() as dispatcher:
        web_search.__module__ = dispatcher.plugin.module.__name__
        dispatcher(web_search)
        with group_delivery_scope(session):
            await generate_chat_response(
                [{"role": "user", "content": "现在从哪个门进去？"}],
                system="Answer from the verified facts.", model="test-model", channel_id=session.channel.id,
                ctx=Contexts({ITEM_SESSION: session}), web_limits=WebAccessLimits(10, 0, 10),
                delivery_state=turn.delivery_state, tool_trace=trace, complete=complete, native_session=session,
                agent_access=AgentAccessContext(1, 1, 1, "alice", raw_user_text="现在从哪个门进去？"),
            )

    assert sorted(queried) == sorted(queries)
    assert [(event.status, event.effect) for event in trace.events] == [("succeeded", "observed")] * len(queries)
    assert _texts(native_transport) == [answer]
    assert len(native_transport.network.receipts) == 1
    assert history == [answer]
