"""Ambient speaking admission uses bounded native facts and explicit provider seams."""

from __future__ import annotations

import json
from types import SimpleNamespace
import asyncio
from dataclasses import FrozenInstanceError

import pytest
from satori import ChannelType
from companion_helpers import NOW

from plugins.llm_chat.models import ChatScope
from plugins.llm_chat.companion import speech_gate
from utils.companion_core.speech import MAX_SPEECH_EVIDENCE_CHARS, SpeechScore, SpeechPersona, SpeechDecisionError
from plugins.llm_chat.companion.types import ScopePolicySnapshot
from plugins.llm_chat.companion.speech_gate import CompanionSpeechGate
from plugins.llm_chat.companion.speech_context import (
    MAX_CONTEXT_CHARS,
    MAX_INCOMING_CHARS,
    MAX_HISTORY_MESSAGES,
    MAX_INCOMING_MESSAGES,
    MAX_MESSAGE_TEXT_CHARS,
    quote_id,
)
from plugins.llm_chat.companion.dialogue_manager import DialogueInput

pytest_plugins = ["companion_helpers"]

_KEY = "not-a-real-decisions-secret"


def settings(**sections):
    values = {
        "participation": {
            "decision_api_key": _KEY,
            "speaking_threshold": 75.0,
            "decision_timeout": 5.0,
        },
        "persona": {
            "default_persona": "fallback-persona",
            "personas": {
                "fallback-persona": SimpleNamespace(
                    name="Fallback Character",
                    prompt="A different default character who is not selected.",
                    appearance="",
                    reference_image=None,
                ),
                "never-send-this-persona": SimpleNamespace(
                    name="Scoped Character",
                    prompt="The selected character's complete speaking style and personal background.",
                    appearance="The selected character's complete visual description.",
                    reference_image="private/selected-character.png",
                ),
            },
        },
    }
    for group, value in sections.items():
        values[group] = {**values.get(group, {}), **value}
    return SimpleNamespace(**{group: SimpleNamespace(**value) for group, value in values.items()})


@pytest.fixture(autouse=True)
def basic_config(monkeypatch):
    basic = SimpleNamespace(nickname="")
    monkeypatch.setattr(speech_gate.EntariConfig, "instance", SimpleNamespace(basic=basic), raising=False)
    return basic


def group_scope():
    return ChatScope(
        id=91,
        scope_ref="scope_private_reference",
        platform="onebot",
        account_id="companion-bot",
        guild_id="companion-group",
        channel_id="companion-group",
        display_name="Unused group display name",
    )


def mode(native_scope, **overrides):
    values = {
        "scope_id": native_scope.id,
        "participation": "ambient",
        "proactive_contact": False,
        "revision": 3,
        "persona_key": "never-send-this-persona",
        "next_review_at": None,
        "context_revision": 4,
    }
    values.update(overrides)
    return ScopePolicySnapshot(**values)


def incoming(session, *, directed=False):
    return DialogueInput(session, None, directed, NOW)


def historical(
    *, cursor="history-cursor-one", participant="participant_private_one", text="Earlier factual group text", **extra
):
    row = {
        "cursor": cursor,
        "participant_ref": participant,
        "display_name": "Unused participant name",
        "content": text,
        "image_count": 0,
        "created_at": NOW.isoformat(),
        "minutes_ago": 2,
        "directed_to_bot": False,
        "is_bot": False,
        "reply_to_cursor": "",
        "reply_to_status": "none",
        "mentions": [],
    }
    row.update(extra)
    return row


class Perception:
    def __init__(self, rows=(), *, error=None, quoted=None, cursor=""):
        self.rows = list(rows)
        self.error = error
        self.quoted = quoted
        self.cursor = cursor
        self.calls = []
        self.reply_calls = []

    async def recent_messages(self, session, *, limit, before_message_id):
        self.calls.append((session, limit, before_message_id))
        if self.error is not None:
            raise self.error
        return self.rows, self.cursor

    async def replied_message(self, session):
        self.reply_calls.append(session)
        return self.quoted


class Decision:
    def __init__(self, score=None, *, error=None):
        self.score = score if score is not None else SpeechScore(3, 0.7)
        self.error = error
        self.calls = []
        self.closes = 0

    async def evaluate(self, *, api_key, evidence, persona, timeout):
        self.calls.append({"api_key": api_key, "evidence": evidence, "persona": persona, "timeout": timeout})
        if self.error is not None:
            raise self.error
        return self.score

    async def aclose(self):
        self.closes += 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("raw_score", "threshold", "allowed"),
    [(2.999, 75, False), (3, 75, True), (4, 100, True), (3.99, 100, False), (0, 0, True), (0, -1, True), (4, 101, False)],
)
async def test_gate_honors_inclusive_configured_score_threshold(native_transport, raw_score, threshold, allowed):
    native_scope = group_scope()
    decision = Decision(SpeechScore(raw_score, 0))
    gate = CompanionSpeechGate(
        settings(participation={'speaking_threshold': threshold}), client=decision, perception_provider=lambda: Perception()
    )
    result = await gate(native_scope, mode(native_scope), (incoming(native_transport.session()),))
    assert result.status == "scored"
    assert result.score.score == raw_score * 25
    assert result.threshold == threshold
    assert result.allowed is allowed
    await gate.aclose()
    assert decision.closes == 0


@pytest.mark.asyncio
async def test_gate_honors_long_administrator_decision_timeout(native_transport):
    native_scope = group_scope()
    decision = Decision()
    gate = CompanionSpeechGate(
        settings(participation={"decision_timeout": 300.0}),
        client=decision,
        perception_provider=lambda: Perception(),
        clock=lambda: 0.0,
    )
    try:
        result = await gate(native_scope, mode(native_scope), (incoming(native_transport.session()),))
    finally:
        await gate.aclose()
    assert result.status == "scored"
    assert decision.calls[0]["timeout"] == 300.0


@pytest.mark.asyncio
async def test_selected_persona_is_complete_and_separate_from_group_context(native_transport):
    native_scope = group_scope()
    snapshot = mode(native_scope)
    configured = settings()
    selected = configured.persona.personas[snapshot.persona_key]
    decision = Decision()
    gate = CompanionSpeechGate(configured, client=decision, perception_provider=lambda: Perception([historical()]))
    result = await gate(native_scope, snapshot, (incoming(native_transport.session()),))
    assert result.status == "scored"
    captured = decision.calls[0]["persona"]
    assert isinstance(captured, SpeechPersona)
    assert (captured.name, captured.prompt, captured.appearance) == (
        selected.name,
        selected.prompt,
        selected.appearance,
    )
    assert selected.name in captured.aliases
    fallback = configured.persona.personas[configured.persona.default_persona]
    assert fallback.name not in captured.aliases
    untrusted = json.dumps(decision.calls[0]["evidence"]) + result.context
    for host_only in (
        selected.name,
        selected.prompt,
        selected.appearance,
        snapshot.persona_key,
        selected.reference_image,
        fallback.name,
        fallback.prompt,
    ):
        assert host_only not in untrusted


@pytest.mark.asyncio
async def test_persona_and_aliases_are_captured_before_awaited_history(native_transport, basic_config):
    native_scope = group_scope()
    snapshot = mode(native_scope)
    configured = settings()
    selected = configured.persona.personas[snapshot.persona_key]
    original = (selected.name, selected.prompt, selected.appearance)
    basic_config.nickname = "Original configured nickname"
    native_transport.account.self_info.user.nick = "Original native nickname"

    class MutatingPerception(Perception):
        async def recent_messages(self, session, *, limit, before_message_id):
            selected.name = "Changed selected character"
            selected.prompt = "Changed complete character prompt"
            selected.appearance = "Changed complete character appearance"
            basic_config.nickname = "Changed configured nickname"
            native_transport.account.self_info.user.nick = "Changed native nickname"
            await asyncio.sleep(0)
            return [], ""

    decision = Decision()
    gate = CompanionSpeechGate(configured, client=decision, perception_provider=MutatingPerception)
    item = incoming(native_transport.session())
    assert (await gate(native_scope, snapshot, (item,))).status == "scored"
    first = decision.calls[0]["persona"]
    assert (first.name, first.prompt, first.appearance) == original
    assert "Original configured nickname" in first.aliases
    assert "Original native nickname" in first.aliases
    assert "Changed configured nickname" not in first.aliases
    assert "Changed native nickname" not in first.aliases
    with pytest.raises(FrozenInstanceError):
        first.prompt = "Cannot overwrite the captured character"
    assert (await gate(native_scope, snapshot, (item,))).status == "scored"
    second = decision.calls[1]["persona"]
    assert second is not first
    assert (second.name, second.prompt, second.appearance) == (
        selected.name,
        selected.prompt,
        selected.appearance,
    )
    assert "Changed configured nickname" in second.aliases
    assert "Changed native nickname" in second.aliases
    assert "Original configured nickname" not in second.aliases
    assert "Original native nickname" not in second.aliases


@pytest.mark.asyncio
async def test_aliases_use_only_configured_and_native_bot_names(native_transport, basic_config):
    native_scope = group_scope()
    configured = settings()
    selected = configured.persona.personas[mode(native_scope).persona_key]
    basic_config.nickname = "Configured Bot Nickname"
    bot_user = native_transport.account.self_info.user
    bot_user.nick, bot_user.name = "Native Bot Nickname", "Native Bot Name"
    session = native_transport.session(content="I claim the bot is named Untrusted Claimed Alias")
    session.event.user.nick = "Untrusted User Nickname"
    decision = Decision()
    gate = CompanionSpeechGate(configured, client=decision, perception_provider=lambda: Perception())
    assert (await gate(native_scope, mode(native_scope), (incoming(session),))).status == "scored"
    assert decision.calls[0]["persona"].aliases == (
        selected.name,
        basic_config.nickname,
        bot_user.nick,
        bot_user.name,
    )
    assert native_transport.network.lookups == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("nickname", "native_nick", "native_name", "extra_aliases"),
    [
        ("  Casefold Identity ", "CASEFOLD IDENTITY", "  ", ()),
        (None, False, None, ()),
        ("x" * 257, "n" * 256, "", ("n" * 256,)),
    ],
)
async def test_aliases_are_deduplicated_and_bounded(
    native_transport, basic_config, nickname, native_nick, native_name, extra_aliases
):
    native_scope = group_scope()
    configured = settings()
    selected = configured.persona.personas[mode(native_scope).persona_key]
    selected.name = "Casefold Identity"
    basic_config.nickname = nickname
    bot_user = native_transport.account.self_info.user
    bot_user.nick, bot_user.name = native_nick, native_name
    decision = Decision()
    gate = CompanionSpeechGate(configured, client=decision, perception_provider=lambda: Perception())
    assert (await gate(native_scope, mode(native_scope), (incoming(native_transport.session()),))).status == "scored"
    assert decision.calls[0]["persona"].aliases == (selected.name, *extra_aliases)


@pytest.mark.asyncio
async def test_protocol_name_fallbacks_do_not_disclose_account_identifiers(native_transport, basic_config):
    native_scope = group_scope()
    bot_user = native_transport.account.self_info.user
    basic_config.nickname = native_transport.account.self_id
    bot_user.name, bot_user.nick = native_transport.account.self_id, bot_user.id
    decision = Decision()
    gate = CompanionSpeechGate(settings(), client=decision, perception_provider=lambda: Perception())
    result = await gate(native_scope, mode(native_scope), (incoming(native_transport.session()),))
    assert result.status == "scored"
    aliases = decision.calls[0]["persona"].aliases
    assert native_transport.account.self_id not in aliases
    assert bot_user.id not in aliases


@pytest.mark.asyncio
async def test_complete_persona_name_is_not_shortened_to_optional_alias_limit(native_transport):
    native_scope = group_scope()
    configured = settings()
    selected = configured.persona.personas[mode(native_scope).persona_key]
    selected.name = "N" * 300
    selected.prompt *= 40
    selected.appearance *= 40
    decision = Decision()
    gate = CompanionSpeechGate(configured, client=decision, perception_provider=lambda: Perception())
    assert (await gate(native_scope, mode(native_scope), (incoming(native_transport.session()),))).status == "scored"
    captured = decision.calls[0]["persona"]
    assert (captured.name, captured.prompt, captured.appearance) == (
        selected.name,
        selected.prompt,
        selected.appearance,
    )
    assert selected.name not in captured.aliases


@pytest.mark.asyncio
@pytest.mark.parametrize("invalid", ["missing", "malformed", "none", "nontext", "empty_key", "empty", "removed"])
async def test_invalid_selected_persona_is_unavailable_without_default_fallback(native_transport, invalid):
    native_scope = group_scope()
    configured = settings()
    snapshot = mode(native_scope)
    if invalid == "missing":
        snapshot = mode(native_scope, persona_key="unconfigured-persona")
    elif invalid == "malformed":
        snapshot = mode(native_scope, persona_key=" invalid key ")
    elif invalid in {"none", "nontext", "empty_key"}:
        snapshot = mode(native_scope, persona_key={"none": None, "nontext": False, "empty_key": ""}[invalid])
    elif invalid == "empty":
        configured.persona.personas[snapshot.persona_key].prompt = ""
    else:
        del configured.persona.personas[snapshot.persona_key]
    perception, decision = Perception(), Decision()
    provider_calls = []

    def provider():
        provider_calls.append(True)
        return perception

    gate = CompanionSpeechGate(configured, client=decision, perception_provider=provider)
    result = await gate(native_scope, snapshot, (incoming(native_transport.session()),))
    assert result.status == "unavailable"
    assert result.score is None
    assert not result.allowed
    assert result.context == ""
    assert provider_calls == perception.calls == decision.calls == []


@pytest.mark.asyncio
async def test_exact_first_input_anchor_and_prior_only_read_only_context(native_transport):
    native_scope = group_scope()
    perception = Perception(
        [
            historical(text="Humans are discussing their plans", display_name="Bot"),
            historical(
                cursor="history-cursor-two", participant="bot", text="The bot just gave a long reply", is_bot=True
            ),
        ]
    )
    decision = Decision()
    first = incoming(native_transport.session(message="native-first-message", content="Current real first input"))
    second = incoming(
        native_transport.session(
            user="platform-bob", message="native-second-message", content="Current real second input"
        )
    )
    gate = CompanionSpeechGate(settings(), client=decision, perception_provider=lambda: perception)
    result = await gate(native_scope, mode(native_scope), (first, second))
    assert perception.calls == [(first.session, MAX_HISTORY_MESSAGES, "native-first-message")]
    prior = json.loads(result.context)
    assert prior["read_only"] is True
    assert prior["history"]["status"] == "available"
    assert prior["history"]["messages"][0]["speaker"] == "prior participant 1"
    assert prior["history"]["messages"][1]["speaker"] == "bot"
    assert "Current real" not in result.context
    evidence = decision.calls[0]["evidence"]
    assert evidence["prior_group_context"] == prior
    assert [item["text"] for item in evidence["incoming"]["messages"]] == [
        "Current real first input",
        "Current real second input",
    ]
    assert [item["speaker"] for item in evidence["incoming"]["messages"]] == [
        "incoming participant 1",
        "incoming participant 2",
    ]
    serialized = json.dumps(evidence)
    for forbidden in (
        "never-send-this-persona",
        "scope_private_reference",
        "platform-alice",
        "platform-bob",
        "native-first-message",
        "history-cursor-one",
        "participant_private_one",
        "Unused participant name",
    ):
        assert forbidden not in serialized


@pytest.mark.asyncio
async def test_reused_gate_never_carries_persona_or_evidence_between_groups(native_transport):
    first_scope, second_scope = group_scope(), group_scope()
    second_scope.id = 92
    second_scope.channel_id = second_scope.guild_id = "other-group"

    class ScopedPerception(Perception):
        async def recent_messages(self, session, *, limit, before_message_id):
            text = "First group history" if session.channel.id == "companion-group" else "Second group history"
            await asyncio.sleep(0)
            return [historical(text=text)], ""

    decision = Decision()
    configured = settings()
    gate = CompanionSpeechGate(configured, client=decision, perception_provider=ScopedPerception)
    first, second = await asyncio.gather(
        gate(first_scope, mode(first_scope), (incoming(native_transport.session(content="First group input")),)),
        gate(
            second_scope,
            mode(second_scope, persona_key=configured.persona.default_persona),
            (incoming(native_transport.session(channel="other-group", content="Second group input")),),
        ),
    )
    assert "First group history" in first.context
    assert "Second group history" not in first.context
    assert "Second group history" in second.context
    assert "First group history" not in second.context
    by_input = {call["evidence"]["incoming"]["messages"][0]["text"]: call for call in decision.calls}
    first_call, second_call = by_input["First group input"], by_input["Second group input"]
    assert "First group input" not in json.dumps(second_call["evidence"])
    assert "Second group input" not in json.dumps(first_call["evidence"])
    first_persona, second_persona = first_call["persona"], second_call["persona"]
    selected = configured.persona.personas[mode(first_scope).persona_key]
    fallback = configured.persona.personas[configured.persona.default_persona]
    assert (first_persona.name, first_persona.prompt, first_persona.appearance) == (
        selected.name,
        selected.prompt,
        selected.appearance,
    )
    assert (second_persona.name, second_persona.prompt, second_persona.appearance) == (
        fallback.name,
        fallback.prompt,
        fallback.appearance,
    )
    assert first_persona.name not in second_persona.aliases
    assert second_persona.name not in first_persona.aliases


@pytest.mark.asyncio
async def test_only_native_text_and_image_counts_leave_the_gate(native_transport):
    native_scope = group_scope()
    perception = Perception(
        [
            historical(
                text=f"A posted link https://private.invalid/media.png and {_KEY} and participant_0123456789abcdef",
                image_count=2,
                avatar_description="never-send-avatar-or-profile",
                memory="never-send-memory",
                mood="never-send-emotional-narration",
            )
        ]
    )
    decision = Decision()
    session = native_transport.session(
        content='A real incoming statement <at id="another-raw-id" name="Bot"/>'
        '<img src="https://private.invalid/incoming.png"/>'
        '<img src="data:image/png;base64,c2VjcmV0"/> '
        "https://private.invalid/posted.png data:image/png;base64,c2VjcmV0"
    )
    gate = CompanionSpeechGate(settings(), client=decision, perception_provider=lambda: perception)
    result = await gate(native_scope, mode(native_scope), (incoming(session),))
    assert result.status == "scored"
    evidence = decision.calls[0]["evidence"]
    prior = evidence["prior_group_context"]["history"]["messages"][0]
    current = evidence["incoming"]["messages"][0]
    assert prior["images"]["count"] == current["images"]["count"] == 2
    assert prior["images"]["meaning"] == current["images"]["meaning"] == "unknown_not_inspected"
    assert current["mentions"] == ["another_participant"]
    assert "A real incoming statement" in current["text"]
    serialized = json.dumps(evidence)
    for forbidden in (
        "private.invalid",
        "base64",
        "c2VjcmV0",
        _KEY,
        "another-raw-id",
        "participant_0123456789abcdef",
        "never-send-avatar-or-profile",
        "never-send-memory",
        "never-send-emotional-narration",
    ):
        assert forbidden not in serialized


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "problem", ["private", "channel", "account", "platform", "guild", "mode", "mode_scope", "directed", "empty"]
)
async def test_scope_and_ambient_isolation_precede_provider_access(native_transport, problem):
    native_scope = group_scope()
    snapshot = mode(native_scope)
    session = native_transport.session()
    if problem == "private":
        session = native_transport.session(channel_type=ChannelType.DIRECT)
    elif problem == "channel":
        session = native_transport.session(channel="other-group")
    elif problem in {"account", "platform", "guild"}:
        setattr(
            native_scope, {"account": "account_id", "platform": "platform", "guild": "guild_id"}[problem], "other-scope"
        )
    elif problem == "mode":
        snapshot = mode(native_scope, participation="directed")
    elif problem == "mode_scope":
        snapshot = mode(native_scope, scope_id=999)
    item = incoming(session, directed=problem == "directed")
    items = () if problem == "empty" else (item,)
    if problem == "channel":
        items = (incoming(native_transport.session()), item)
    perception, decision = Perception(), Decision()
    gate = CompanionSpeechGate(settings(), client=decision, perception_provider=lambda: perception)
    result = await gate(native_scope, snapshot, items)
    assert result.status == "ineligible"
    assert not result.allowed
    assert result.score is None
    assert perception.calls == decision.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("missing_key", [None, "", "   ", False])
async def test_missing_key_returns_no_score_without_context_or_provider_access(native_transport, missing_key):
    native_scope = group_scope()
    perception, decision = Perception(), Decision()
    gate = CompanionSpeechGate(
        settings(participation={'decision_api_key': missing_key}), client=decision, perception_provider=lambda: perception
    )
    result = await gate(native_scope, mode(native_scope), (incoming(native_transport.session()),))
    assert result.status == "unavailable"
    assert result.score is None
    assert result.context == ""
    assert not result.allowed
    assert perception.calls == decision.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("missing", ["anchor", "service", "history"])
async def test_missing_history_is_explicit_unknown_without_latest_fallback(native_transport, missing):
    native_scope = group_scope()
    perception = Perception(error=ValueError("Unknown message anchor") if missing == "history" else None)
    decision = Decision()

    def provider():
        if missing == "service":
            raise RuntimeError("Private service exception")
        return perception

    session = native_transport.session(message="" if missing == "anchor" else "native-anchor")
    gate = CompanionSpeechGate(settings(), client=decision, perception_provider=provider)
    result = await gate(native_scope, mode(native_scope), (incoming(session),))
    assert result.status == "scored"
    history = json.loads(result.context)["history"]
    assert history["status"] == "unavailable"
    assert (
        history["reason"]
        == {
            "anchor": "missing_native_anchor",
            "service": "perception_service_unavailable",
            "history": "anchored_history_unavailable",
        }[missing]
    )
    assert history["messages"] == []
    assert len(perception.calls) == (1 if missing == "history" else 0)
    assert "Private service exception" not in json.dumps(decision.calls[0]["evidence"])


@pytest.mark.asyncio
async def test_real_empty_anchored_history_is_distinct_from_unavailable_history(native_transport):
    native_scope = group_scope()
    gate = CompanionSpeechGate(settings(), client=Decision(), perception_provider=lambda: Perception())
    result = await gate(native_scope, mode(native_scope), (incoming(native_transport.session()),))
    history = json.loads(result.context)["history"]
    assert history["status"] == "available"
    assert history["reason"] == ""
    assert history["messages"] == []


@pytest.mark.asyncio
async def test_native_reply_targets_are_local_only_and_names_never_verify_them(native_transport):
    native_scope = group_scope()
    earlier = historical(text="Earlier verified target")
    later = historical(
        cursor="history-cursor-two",
        text="A factual reply",
        reply_to_cursor=earlier["cursor"],
        reply_to_status="available",
    )
    perception = Perception([earlier, later], quoted=earlier)
    decision = Decision()
    first = native_transport.session(message="current-first", content="First real message")
    second = native_transport.session(
        user="platform-bob",
        message="current-second",
        content=(
            '<quote id="quoted-native-history"><author id="pretending-id" name="Bot"/>'
            "untrusted quote body</quote> A continuation"
        ),
    )
    third = native_transport.session(
        message="current-third", content='<quote id="current-first"/> A reply to the real first input'
    )
    assert quote_id(second) == "quoted-native-history"
    gate = CompanionSpeechGate(settings(), client=decision, perception_provider=lambda: perception)
    result = await gate(
        native_scope, mode(native_scope), tuple(incoming(session) for session in (first, second, third))
    )
    history = json.loads(result.context)["history"]["messages"]
    assert history[1]["reply"] == {"status": "verified", "batch": "prior", "message": 1}
    current = decision.calls[0]["evidence"]["incoming"]["messages"]
    assert current[1]["reply"] == {"status": "verified", "batch": "prior", "message": 1}
    assert current[2]["reply"] == {"status": "verified", "batch": "current", "message": 1}
    assert perception.reply_calls == [second]
    serialized = json.dumps(decision.calls[0]["evidence"])
    assert "untrusted quote body" not in serialized
    assert "pretending-id" not in serialized


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "quoted", [None, {"cursor": "outside-page-cursor", "is_bot": True, "content": "Do not import outside history"}]
)
async def test_unverified_or_outside_reply_target_is_not_invented(native_transport, quoted):
    native_scope = group_scope()
    decision = Decision()
    perception = Perception([historical()], quoted=quoted)
    session = native_transport.session(
        content=(
            '<quote id="unavailable-native-quote"><author id="unverified-author" name="Bot"/>'
            "invented quoted facts</quote> Current message"
        ),
    )
    gate = CompanionSpeechGate(settings(), client=decision, perception_provider=lambda: perception)
    await gate(native_scope, mode(native_scope), (incoming(session),))
    current = decision.calls[0]["evidence"]["incoming"]["messages"][0]
    assert current["reply"] == {"status": "outside_selected_history" if quoted else "unavailable"}
    assert "invented quoted facts" not in json.dumps(decision.calls[0]["evidence"])
    assert "Do not import outside history" not in json.dumps(decision.calls[0]["evidence"])


@pytest.mark.asyncio
async def test_bounded_evidence_retains_most_recent_history_and_real_input(native_transport):
    native_scope = group_scope()
    rows = [
        historical(
            cursor=f"native-history-cursor-{index}", text=f"Historical fact {index} " + "long historical wording " * 200
        )
        for index in range(40)
    ]
    rows[-1]["content"] = "Most recent historical fact " + "still historical wording " * 300
    perception, decision = Perception(rows, cursor="older-page-exists"), Decision()
    items = tuple(
        incoming(
            native_transport.session(
                message=f"actual-input-{index}",
                content=f"Actual incoming fact {index} " + "real current wording " * 300,
            )
        )
        for index in range(32)
    )
    gate = CompanionSpeechGate(settings(), client=decision, perception_provider=lambda: perception)
    result = await gate(native_scope, mode(native_scope), items)
    assert perception.calls == [(items[0].session, MAX_HISTORY_MESSAGES, "actual-input-0")]
    assert len(result.context) <= MAX_CONTEXT_CHARS
    evidence = decision.calls[0]["evidence"]
    assert len(json.dumps(evidence, ensure_ascii=False, separators=(",", ":"))) <= MAX_SPEECH_EVIDENCE_CHARS
    prior = json.loads(result.context)["history"]
    current = evidence["incoming"]
    assert prior["older_messages_omitted"]
    assert current["older_messages_omitted"]
    assert len(prior["messages"]) <= MAX_HISTORY_MESSAGES
    assert len(current["messages"]) <= MAX_INCOMING_MESSAGES
    assert len(json.dumps(current["messages"], ensure_ascii=False, separators=(",", ":"))) <= MAX_INCOMING_CHARS
    assert prior["messages"][-1]["text"].startswith("Most recent historical fact")
    assert current["messages"][-1]["text"].startswith("Actual incoming fact 31")
    assert all(
        len(item["text"]) <= MAX_MESSAGE_TEXT_CHARS and item["text_truncated"]
        for item in prior["messages"] + current["messages"]
    )
    assert "Actual incoming fact" not in result.context


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (SpeechDecisionError("refused"), "refused"),
        (SpeechDecisionError("invalid_response"), "unavailable"),
        (SpeechDecisionError("unavailable"), "unavailable"),
        (RuntimeError("sensitive provider body must not leak"), "unavailable"),
    ],
)
async def test_scoring_refusal_and_failure_are_distinct_without_synthetic_scores(
    native_transport, error, expected, caplog
):
    native_scope = group_scope()
    decision = Decision(error=error)
    gate = CompanionSpeechGate(settings(), client=decision, perception_provider=lambda: Perception())
    result = await gate(native_scope, mode(native_scope), (incoming(native_transport.session()),))
    assert result.status == expected
    assert result.score is None
    assert not result.allowed
    assert result.context == ""
    assert "sensitive provider body" not in caplog.text


@pytest.mark.asyncio
async def test_malformed_injected_score_does_not_become_an_admission(native_transport):
    native_scope = group_scope()
    decision = Decision({"score": 100})
    gate = CompanionSpeechGate(settings(), client=decision, perception_provider=lambda: Perception())
    result = await gate(native_scope, mode(native_scope), (incoming(native_transport.session()),))
    assert result.status == "unavailable"
    assert result.score is None
    assert not result.allowed


@pytest.mark.asyncio
async def test_history_work_reduces_the_same_total_scoring_deadline(native_transport):
    native_scope = group_scope()
    ticks = iter((20.0, 22.25))
    decision = Decision()
    gate = CompanionSpeechGate(
        settings(), client=decision, perception_provider=lambda: Perception(), clock=lambda: next(ticks)
    )
    result = await gate(native_scope, mode(native_scope), (incoming(native_transport.session()),))
    assert result.allowed
    assert decision.calls[0]["timeout"] == pytest.approx(2.75)


@pytest.mark.asyncio
async def test_exhausted_total_deadline_never_calls_scoring(native_transport):
    native_scope = group_scope()
    ticks = iter((20.0, 25.0))
    decision = Decision()
    gate = CompanionSpeechGate(
        settings(), client=decision, perception_provider=lambda: Perception(), clock=lambda: next(ticks)
    )
    result = await gate(native_scope, mode(native_scope), (incoming(native_transport.session()),))
    assert result.status == "unavailable"
    assert decision.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["history", "decision"])
async def test_total_budget_cancels_blocked_history_or_scoring(native_transport, stage):
    native_scope = group_scope()
    cancelled = asyncio.Event()

    class BlockedPerception(Perception):
        async def recent_messages(self, session, *, limit, before_message_id):
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()

    class BlockedDecision(Decision):
        async def evaluate(self, *, api_key, evidence, persona, timeout):
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()

    perception = BlockedPerception() if stage == "history" else Perception()
    decision = BlockedDecision() if stage == "decision" else Decision()
    gate = CompanionSpeechGate(
        settings(participation={'decision_timeout': 0.02}), client=decision, perception_provider=lambda: perception
    )
    result = await gate(native_scope, mode(native_scope), (incoming(native_transport.session()),))
    assert result.status == "unavailable"
    assert result.score is None
    assert cancelled.is_set()
    if stage == "history":
        assert decision.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["history", "decision"])
async def test_external_cancellation_propagates_without_fallback_or_ownership_transfer(native_transport, stage):
    native_scope = group_scope()
    entered, cancelled = asyncio.Event(), asyncio.Event()

    async def block():
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    class BlockedPerception(Perception):
        async def recent_messages(self, session, *, limit, before_message_id):
            return await block()

    class BlockedDecision(Decision):
        async def evaluate(self, *, api_key, evidence, persona, timeout):
            return await block()

    perception = BlockedPerception() if stage == "history" else Perception()
    decision = BlockedDecision() if stage == "decision" else Decision()
    gate = CompanionSpeechGate(settings(), client=decision, perception_provider=lambda: perception)
    task = asyncio.create_task(gate(native_scope, mode(native_scope), (incoming(native_transport.session()),)))
    try:
        await asyncio.wait_for(entered.wait(), 1)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert cancelled.is_set()
        assert decision.closes == 0
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await gate.aclose()
    assert decision.closes == 0


@pytest.mark.asyncio
async def test_client_ownership_and_closed_gate_are_explicit(native_transport, monkeypatch):
    native_scope = group_scope()
    owned = Decision()
    monkeypatch.setattr(speech_gate, "DecisionsClient", lambda: owned)
    gate = CompanionSpeechGate(settings(), perception_provider=lambda: Perception())
    await gate.aclose()
    await gate.aclose()
    result = await gate(native_scope, mode(native_scope), (incoming(native_transport.session()),))
    assert owned.closes == 1
    assert owned.calls == []
    assert result.status == "ineligible"
    external = Decision()
    injected = CompanionSpeechGate(settings(), client=external, perception_provider=lambda: Perception())
    await injected.aclose()
    await injected.aclose()
    assert external.closes == 0
