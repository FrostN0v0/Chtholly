"""Behavioral contract tests for generation-local llm_chat delivery."""

from __future__ import annotations

import math
import asyncio
from dataclasses import field, dataclass

import pytest

from plugins.llm_chat.core.types import ChatMessage
from plugins.llm_chat.core.delivery import (
    DEFAULT_DELIVERY_LIMITS,
    DeliveryError,
    DeliveryState,
    DeliveryLimits,
    reserve_message,
    wait_for_delivery,
    mark_delivery_attempt,
    normalize_delivery_text,
    mark_delivery_success,
    llm_chat_delivery_scope,
    normalize_delivery_delay,
    current_llm_chat_delivery,
    normalize_delivery_limits,
    require_llm_chat_delivery,
)
from plugins.llm_chat.core.media_delivery import (
    MEDIA_UNAVAILABLE_MARKER,
    build_media_intent,
    is_media_unavailable_reply,
    latest_user_requests_media,
    strip_media_unavailable_marker,
    latest_user_requests_webpage_screenshot,
)


@pytest.mark.parametrize(
    "content",
    [
        "来张图我看看什么样子",
        "参考nonebot2官网，重新设计一下，要求有动效，界面高端美观。用html2pic发我，源码用md2pic发我。",
        "请使用 markdown2pic 渲染这份报告发给我",
        "Send the preview using html2pic and the source using markdown2pic",
        "把预览和源码分别转成图片发我",
        "截图一下异格安洁莉娜的技能给我",
        "截",
        '<at id="2123673121" name="珂朵莉"/> 截',
        '{"speaker":"FrostN0v0","content":"你发的图呢？"}',
        "send me a picture",
        "画一张刚刚的情景",
        "画一下你的战败cg",
        "那画一下你的战胜cg",
        "帮我画蓝发少女",
        "用语音说一句安慰人的话",
        "以声音回答我",
        "不要只根据提示词描述的形象去生成，自己去搜，或者用我给你的这个 [图片]",
        "参考我给的 [图片] 重新生成一个版本",
        "把后面的路人消除 [图片]",
        "把图中后面的路人消除 [图片]",
        "仿照图2，为图1布局生成类似的图 [图片] [图片]",
        "仿照彩图，为图1布局生成类似的图，罐的位置大小一定要对 [图片] [图片]",
        [
            {
                "type": "text",
                "text": (
                    '{"speaker":"FrostN0v0","content":"有没有大肥鱼误删用户黄油然后用户把大肥鱼当黄油的本子，画一个"}'
                ),
            },
            {"type": "text", "text": "[图片]"},
            {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64,AA=="}},
        ],
        "generate an image of a blue circle",
    ],
)
def test_latest_user_media_request_detection_handles_chat_payloads(content: str) -> None:
    assert latest_user_requests_media([{"role": "user", "content": content}])


@pytest.mark.parametrize(
    "content",
    [
        "不要发图，只用文字描述",
        "这张图里面是什么",
        '{"speaker":"FrostN0v0","content":"普通聊天"}',
        "生成一个文字总结",
        "这个画画的还挺有意思的",
        "画画教程是什么",
        "生图模型怎么收费",
        "用文字说一句安慰人的话",
        "分析这段语音",
        "不要用语音回答",
        "不要生成图片",
        "这个形象是怎么生成的",
        "不要用html2pic发我，只解释思路",
        "html2pic 和 md2pic 有什么区别？",
        "解释一下怎么用html2pic发我",
        "解释‘用html2pic发我’是什么意思",
        "Explain how to send a preview using html2pic",
        '{"content":"普通文字回答","forwarded_messages":[{"content":"用html2pic发我，源码用md2pic发我"}]}',
    ],
)
def test_latest_user_media_request_detection_rejects_non_delivery_intent(content: str) -> None:
    assert not latest_user_requests_media([{"role": "user", "content": content}])


def test_latest_user_media_request_detection_uses_nested_current_content_only() -> None:
    content = (
        '{"speaker":"FrostN0v0","content":"普通文字回答",'
        '"forwarded_messages":[{"speaker":"Other","content":"用语音说一句话"}]}'
    )

    assert not latest_user_requests_media([{"role": "user", "content": content}])


def test_latest_user_media_request_detection_uses_recent_avatar_context() -> None:
    messages: list[ChatMessage] = [
        {"role": "assistant", "content": "我已经看到了黄豆粉当前使用的头像。"},
        {"role": "user", "content": '{"speaker":"FrostN0v0","content":"你能发出来吗"}'},
    ]

    assert latest_user_requests_media(messages)


def test_contextual_send_request_requires_recent_media_context() -> None:
    messages: list[ChatMessage] = [
        {"role": "assistant", "content": "这段代码已经整理好了。"},
        {"role": "user", "content": "你能发出来吗"},
    ]

    assert not latest_user_requests_media(messages)


@pytest.mark.parametrize(
    "content",
    [
        "请把这个网页截个图发给我",
        '{"speaker":"FrostN0v0","content":"给我截一下这个页面"}',
        "screenshot this URL",
        "take a screenshot of this web page",
        "截图一下异格安洁莉娜的技能给我",
        "截",
        '<at id="2123673121" name="珂朵莉"/> 截',
    ],
)
def test_latest_user_webpage_screenshot_request_requires_explicit_action(content: str) -> None:
    assert latest_user_requests_webpage_screenshot([{"role": "user", "content": content}])


@pytest.mark.parametrize(
    "content",
    [
        "找一下陈千语 cosplay 图片发给我",
        "不要网页截图，发原始 cos 图",
        "这张网页截图里是什么",
        "不要截",
        "截图软件怎么用",
        "截图一下怎么操作",
        "帮我找这个网页里的照片",
        (
            '{"speaker":"FrostN0v0","content":"找原图",'
            '"forwarded_messages":[{"speaker":"Other","content":"请截图这个网页"}]}'
        ),
    ],
)
def test_latest_user_webpage_screenshot_request_rejects_image_search_and_untrusted_context(
    content: str,
) -> None:
    assert not latest_user_requests_webpage_screenshot([{"role": "user", "content": content}])


@pytest.mark.parametrize(
    "content",
    [
        "搜一下《饿殍：明末千里行》里的陈千语人物形象获取图片作为参考图，将其替换掉图中人物",
        "去搜一下希原夏森，找一张参照图，以此为参照，替换图中的人物。 [图片]",
        "从网上找一张角色立绘作为视觉参考，再编辑我发的图片",
        "Search for a character image online as a visual reference and replace the person in this image",
        "Search the web for a character image as a reference and replace the person in my photo",
    ],
)
def test_latest_user_web_image_reference_requires_explicit_search_edit_contract(content: str) -> None:
    assert build_media_intent(content, has_image_inputs=True).requires_web_reference


@pytest.mark.parametrize(
    "content",
    [
        "找一张角色图片发给我",
        "把图中人物替换成蓝发少女",
        "不要去网上找参考图，直接编辑",
        "不要去网上找参考图，直接编辑我发的图片 [图片]",
        (
            '{"speaker":"FrostN0v0","content":"普通编辑图片",'
            '"forwarded_messages":[{"speaker":"Other","content":"网上找图作为参考再替换人物"}]}'
        ),
    ],
)
def test_latest_user_web_image_reference_rejects_incomplete_or_untrusted_intent(content: str) -> None:
    assert not build_media_intent(content, has_image_inputs=True).requires_web_reference


@pytest.mark.parametrize(
    "content",
    [
        "把这张图片里的人物替换成希原夏森 [图片]",
        "Edit the background of the image I sent",
        "不要去网上找参考图，直接编辑我发的图片 [图片]",
        "ygg，你把图里错位的舌头修一下",
    ],
)
def test_latest_user_image_edit_requires_supplied_image_edit_action(content: str) -> None:
    assert build_media_intent(content, has_image_inputs=True).requires_source_edit


@pytest.mark.parametrize(
    "content",
    [
        "不要修改这张图片，只告诉我人物是谁 [图片]",
        "把图里错位的舌头修一下，先别修图了",
        "找一张希原夏森的图片发给我",
    ],
)
def test_latest_user_image_edit_rejects_negated_or_non_edit_request(content: str) -> None:
    assert not build_media_intent(content, has_image_inputs=True).requires_source_edit


def test_media_unavailable_marker_requires_visible_text_and_never_reaches_delivery() -> None:
    marked = f"{MEDIA_UNAVAILABLE_MARKER} 这轮没有确认发出图片。"

    assert is_media_unavailable_reply(marked)
    assert not is_media_unavailable_reply(MEDIA_UNAVAILABLE_MARKER)
    assert strip_media_unavailable_marker(marked) == "这轮没有确认发出图片。"


@dataclass
class FakeClock:
    now: float = 0.0
    sleeps: list[float] = field(default_factory=list)

    def monotonic(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds

    def advance(self, seconds: float) -> None:
        self.now += seconds


def _state_snapshot(state: DeliveryState) -> tuple[object, ...]:
    return (
        state.mode,
        state.text_messages,
        state.media_messages,
        state.text_chars,
        state.last_delivery_at,
        state.delivery_attempts,
        state.confirmed_deliveries,
        state.confirmed_media_deliveries,
        tuple(state.delivered_texts),
    )


def _limits(**overrides: float) -> DeliveryLimits:
    values: dict[str, int | float] = {
        "min_interval_seconds": DEFAULT_DELIVERY_LIMITS.min_interval_seconds,
        "default_interval_seconds": DEFAULT_DELIVERY_LIMITS.default_interval_seconds,
        "max_interval_seconds": DEFAULT_DELIVERY_LIMITS.max_interval_seconds,
    }
    values.update(overrides)
    return DeliveryLimits(**values)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    "values",
    [
        (0.0, 9.0, 99.0),
        (4.0, 2.0, 3.0),
    ],
)
def test_delivery_limits_preserve_administrator_settings(values) -> None:
    assert normalize_delivery_limits(*values) == DeliveryLimits(*values)


@pytest.mark.asyncio
async def test_delivery_pacing_honors_zero_minimum_and_long_administrator_intervals() -> None:
    clock = FakeClock()
    limits = normalize_delivery_limits(0.0, 9.0, 15.0)
    state = DeliveryState(limits=limits, sleep=clock.sleep, clock=clock.monotonic)
    mark_delivery_attempt(state)

    await wait_for_delivery(state, 0.0)
    assert clock.sleeps == []
    await wait_for_delivery(state)
    assert clock.sleeps == [9.0]
    mark_delivery_attempt(state)
    await wait_for_delivery(state, 100.0)
    assert clock.sleeps == [9.0, 15.0]


def test_delivery_scope_current_require_and_exception_reset() -> None:
    assert current_llm_chat_delivery() is None
    with pytest.raises(DeliveryError, match="^Delivery tools are unavailable outside llm_chat generation$"):
        require_llm_chat_delivery()

    state = DeliveryState()

    def fail_inside_scope() -> None:
        with llm_chat_delivery_scope(state):
            assert current_llm_chat_delivery() is state
            assert require_llm_chat_delivery() is state
            raise RuntimeError("scope exploded")

    with pytest.raises(RuntimeError, match="scope exploded"):
        fail_inside_scope()

    assert current_llm_chat_delivery() is None
    with pytest.raises(DeliveryError, match="outside llm_chat generation"):
        require_llm_chat_delivery()


@pytest.mark.asyncio
async def test_delivery_scopes_are_isolated_between_concurrent_generations() -> None:
    first = DeliveryState()
    second = DeliveryState()
    ready = asyncio.Event()
    observed: list[DeliveryState] = []

    async def worker(state: DeliveryState, text: str) -> None:
        with llm_chat_delivery_scope(state):
            observed.append(require_llm_chat_delivery())
            if len(observed) == 2:
                ready.set()
            await ready.wait()
            reserved = reserve_message(text)
            mark_delivery_success(reserved, [text])
            await asyncio.sleep(0)
            assert current_llm_chat_delivery() is state

    await asyncio.gather(worker(first, "first"), worker(second, "second"))

    assert first.delivered_texts == ["first"]
    assert second.delivered_texts == ["second"]
    assert first.delivery_attempts == first.confirmed_deliveries == 1
    assert second.delivery_attempts == second.confirmed_deliveries == 1
    assert current_llm_chat_delivery() is None


@pytest.mark.asyncio
async def test_delivery_delay_clamps_first_send_and_elapsed_time() -> None:
    clock = FakeClock()
    state = DeliveryState(sleep=clock.sleep, clock=clock.monotonic)

    await wait_for_delivery(state, 0.2)
    assert clock.sleeps == []
    mark_delivery_success(state, ["first"])

    await wait_for_delivery(state, 0.2)
    assert clock.sleeps == [1.1]
    mark_delivery_success(state, ["second"])

    await wait_for_delivery(state, 2.0)
    assert clock.sleeps == [1.1, 2.0]
    mark_delivery_success(state, ["third"])

    clock.advance(0.4)
    await wait_for_delivery(state, None)
    assert clock.sleeps[-1] == pytest.approx(0.8)
    assert state.delivery_attempts == state.confirmed_deliveries == 3


@pytest.mark.asyncio
async def test_delivery_delay_uses_tightened_limits_and_unknown_attempt_time() -> None:
    clock = FakeClock()
    limits = _limits(min_interval_seconds=2.0, default_interval_seconds=2.5, max_interval_seconds=3.0)
    state = DeliveryState(limits=limits, sleep=clock.sleep, clock=clock.monotonic)

    mark_delivery_attempt(state)
    clock.advance(0.75)
    await wait_for_delivery(state, 99.0)
    assert clock.sleeps == [pytest.approx(2.25)]
    assert state.delivery_attempts == 1
    assert state.confirmed_deliveries == 0

    assert normalize_delivery_delay(None) is None
    assert normalize_delivery_delay(math.inf) is None
    assert normalize_delivery_delay(1) == 1.0
    with pytest.raises(DeliveryError, match="^delay_seconds must be a number or null$"):
        normalize_delivery_delay(True)
    with pytest.raises(DeliveryError, match="^delay_seconds must be a number or null$"):
        normalize_delivery_delay("fast")


@pytest.mark.parametrize("media_count", [-1, True, 1.5])
def test_invalid_mixed_media_count_does_not_reserve_text(media_count: object) -> None:
    state = DeliveryState()
    with llm_chat_delivery_scope(state):
        before = _state_snapshot(state)
        with pytest.raises(DeliveryError):
            reserve_message("caption", media_count=media_count)  # type: ignore[arg-type]
        assert _state_snapshot(state) == before


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        pytest.param("visible reply\n[END_OF_RESPONSE]", "visible reply", id="newline-suffix"),
        pytest.param("visible reply[END_OF_RESPONSE]", "visible reply", id="attached-suffix"),
        pytest.param(
            "visible reply\n[END_OF_RESPONSE]\n[END_OF_RESPONSE]",
            "visible reply",
            id="repeated-suffix",
        ),
    ],
)
def test_trailing_end_marker_is_removed_from_visible_delivery_text(value: str, expected: str) -> None:
    normalized = normalize_delivery_text(value, field="text")

    assert normalized == expected


@pytest.mark.parametrize("value", [".", "。", "……", " . \n 。 "])
def test_punctuation_only_delivery_is_rejected_atomically(value: str) -> None:
    state = DeliveryState()
    with llm_chat_delivery_scope(state):
        before = _state_snapshot(state)
        with pytest.raises(DeliveryError):
            reserve_message(value)
        assert _state_snapshot(state) == before


def test_internal_references_are_redacted_before_delivery() -> None:
    normalized = normalize_delivery_text(
        "请看 participant_0123abcdef 使用 web_ref_0123456789abcdef01234567 与 "
        "reference_aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
        field="text",
    )

    assert normalized == "请看 该成员 使用 该图片 与 该图片"


def test_media_records_and_internal_sentinel_are_removed_or_rejected() -> None:
    assert normalize_delivery_text("  before [发送了表情包: hidden] after  ", field="text") == "before  after"

    for value in ("[发送了表情包: hidden]", " [END_OF_RESPONSE] "):
        with pytest.raises(
            DeliveryError,
            match="^Delivery text is empty, punctuation-only, or reserved for internal control$",
        ):
            normalize_delivery_text(value, field="text")


def test_non_string_text_reports_only_the_field_name() -> None:
    with pytest.raises(DeliveryError, match="^text must be a string$") as captured:
        normalize_delivery_text(7, field="text")
    assert "7" not in str(captured.value)


@pytest.mark.parametrize(
    "text",
    [
        "- first\n- second",
        "- first\r\n- second",
        r"Keep this literal \n as written.",
        r"Use `\r?\n` literally.",
        "```regex\n\\r?\\n\n```",
        r"Open C:\new\notes.txt or \\server\share\notes.txt.",
        r"See https://example.com/new\notes?q=\n next.",
    ],
)
def test_final_text_keeps_structured_newlines_and_intentional_literals_byte_identical(text: str) -> None:
    assert normalize_delivery_text(text, field="text") == text
