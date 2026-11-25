"""Exercise real plugin routing, cooperative generation and native tool receipts."""

from __future__ import annotations

import os

os.environ["AGNO_TELEMETRY"] = "false"
import sys
import json
import time
import asyncio
from pathlib import Path
import builtins
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo
import importlib
from contextlib import ExitStack
from collections import Counter
from unittest.mock import patch

import httpx
from creart import it
from satori import At, Text, User, Event, Login, Quote, Channel, EventType, ChannelType
from launart import Launart, Service
from scripts.native_probe_transport import OpenAIWireTransport
from sqlalchemy import select
from satori.const import Api
from satori.model import MessageObject
from arclet.entari import Entari, Session, MessageChain, Ready
from satori.client import Account, ApiInfo
from arclet.letoderea import Scope, es
from arclet.entari.session import EntariProtocol
from arclet.letoderea.utils import set_event_loop
from arclet.entari.event.base import MessageCreatedEvent
from arclet.entari.plugin.service import plugin_service
from graia.amnesia.builtins.aiohttp import AiohttpClientService

from utils.companion_core import ContactProposal, ReflectionProposal

REJECTED_AMBIENT = "Please wait while we compare paint swatches"
AMBIENT_SUPPLEMENT = "Probe extra detail"
FALLBACK_SILENT = "Fallback silence"
FALLBACK_REPLY = "Fallback reply"


def response(model, *, content=None, calls=()):
    return {
        "model": model,
        "choices": [
            {
                "index": 0,
                "finish_reason": "tool_calls" if calls else "stop",
                "message": {"role": "assistant", "content": content, "tool_calls": list(calls) or None},
            }
        ],
        "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
    }


def call(name, arguments, identifier):
    return {"id": identifier, "type": "function", "function": {"name": name, "arguments": json.dumps(arguments)}}


def current_inputs(payload):
    result = []
    for message in payload["messages"]:
        content = message.get("content")
        if message["role"] != "user" or not isinstance(content, str):
            continue
        try:
            value = json.loads(content)
        except json.JSONDecodeError:
            continue
        if isinstance(value, dict) and value.get("speaker_id"):
            result.append(value)
    return result


def read_only_group_contexts(payload):
    result = []
    for message in payload["messages"]:
        content = message.get("content")
        if message["role"] != "user" or not isinstance(content, str):
            continue
        try:
            value = json.loads(content)
        except json.JSONDecodeError:
            continue
        if isinstance(value, dict) and "read_only_group_context" in value:
            context = value["read_only_group_context"]
            assert isinstance(context, dict), context
            result.append(context)
    return result


async def main():
    decision_requests = []
    factories = []

    async def decisions_response(request):
        assert request.method == "POST"
        assert str(request.url) == "https://api.openai.com/v1/decisions"
        assert request.headers["authorization"] == "Bearer synthetic-decisions-probe-key"
        assert request.headers["content-type"] == "application/json"
        payload = json.loads(await request.aread())
        assert payload["model"] == "gpt-6-luna"
        assert len(payload["questions"]) == 1
        question = payload["questions"][0]
        assert question["name"] == "speak"
        assert question["type"] == "score"
        assert len(question["levels"]) == 5
        evidence = json.loads(payload["input"].split("\n", 1)[1])
        decision_requests.append(evidence)
        texts = [item["text"] for item in evidence["incoming"]["messages"]]
        if FALLBACK_SILENT in texts:
            return httpx.Response(503, json={"error": {"code": "temporarily_unavailable"}})
        if FALLBACK_REPLY in texts:
            return httpx.Response(200, json={"answers": [{"type": "refusal", "name": "speak"}]})
        score = 1.0 if REJECTED_AMBIENT in texts else 3.0
        return httpx.Response(
            200,
            json={
                "id": f"decision-probe-{len(decision_requests)}",
                "object": "decision",
                "model": "gpt-6-luna",
                "answers": [{"type": "score", "name": "speak", "score": score, "confidence": 0.95}],
                "usage": {"input_tokens": 120, "output_tokens": 12, "total_tokens": 132},
            },
        )

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(decisions_response), trust_env=False, follow_redirects=False
    ) as decisions_http:
        with ExitStack() as patches:
            original_import = builtins.__import__
            patched_modules = set()

            def import_with_decisions(name, globals=None, locals=None, fromlist=(), level=0):
                module = original_import(name, globals, locals, fromlist, level)
                if module.__name__.endswith(".companion.speech_gate") and module.__name__ not in patched_modules:
                    client_type = module.DecisionsClient

                    def decisions_factory():
                        client = client_type(client=decisions_http)
                        factories.append(client)
                        return client

                    # Native Entari imports use their own package name. Patch the
                    # public factory as soon as that module loads, before the
                    # default manager constructs its owned CompanionSpeechGate.
                    def restore_factory():
                        try:
                            if module.DecisionsClient is decisions_factory:
                                module.DecisionsClient = client_type
                        except ReferenceError:
                            # Native unload already discarded this weak module.
                            return

                    module.DecisionsClient = decisions_factory
                    patches.callback(restore_factory)
                    patched_modules.add(module.__name__)
                return module

            patches.enter_context(patch.object(builtins, "__import__", import_with_decisions))
            await probe(decision_requests)
            assert len(factories) == 1, "Native default speech gate did not use the public Decisions factory"
            assert not decisions_http.is_closed, "The injected HTTP client is caller-owned"
    assert decisions_http.is_closed


async def probe(decision_requests):
    set_event_loop(asyncio.get_running_loop())
    root = Path(__file__).resolve().parents[2]
    hold = os.environ.get("COMPANION_PROBE_HOLD") == "1"
    port = int(os.environ.get("COMPANION_PROBE_PORT", "0"))
    started = time.monotonic()
    wall_started = datetime.now(UTC)
    clock_offset = timedelta()

    def clock():
        return wall_started + clock_offset + timedelta(seconds=time.monotonic() - started)

    config = {
        "basic": {
            "network": [],
            "external_dirs": [str(root / "plugins")],
            "prefix": ["/"],
            "log": {"level": "warning", "rich_error": False},
        },
        "plugins": {
            "$prefix": [{"key": "", "plugins": ["channel_perception", "llm_chat"]}],
            ".localdata": {"app_name": "companion-dialogue-probe"},
            ".scheduler": {},
            "database": {"type": "sqlite", "name": "probe.db", "create_table_at": "preparing"},
            "server": {"host": "127.0.0.1", "port": port, "path": "satori", "adapters": []},
            "entari_plugin_webui": {"password": "synthetic-probe-password"},
            "user": {},
            "channel_perception": {},
            "llm": {
                "api_key": "synthetic-probe-key",
                "base_url": "https://provider.invalid/v1",
                "models": [
                    {"name": f"{name}-probe", "alias": name, "provider": "openai-compatible"}
                    for name in ("dialogue", "reflection", "evaluation")
                ],
            },
            "llm_chat": {'$filter': "channel.type is public", 'chat': {'model': "dialogue"}, 'memory': {'extraction': {'model': "evaluation", 'debounce_seconds': 10}, 'enabled': False}, 'proactive_contact': {'review': {'model': "reflection"}}, 'participation': {'decision_api_key': "synthetic-decisions-probe-key", 'speaking_threshold': 75}, 'media': {'images': {'tagging': {'enabled': False}}}, 'web': {'enabled': False}, 'persona': {'default_persona': "alpha", 'personas': {"alpha": {"name": "Alpha", "prompt": "Alpha enjoys friendly, concise conversation."}}}},
        },
    }
    if hold:
        config["plugins"]["$prefix"][0]["plugins"].append("plugin_workshop")
        config["plugins"]["plugin_workshop"] = {}
    phase = "normal"
    counts = Counter()
    requests = []
    wire = []
    entered, release, supplement_visible = asyncio.Event(), asyncio.Event(), asyncio.Event()
    steering_module = None
    clock_module = None
    original_datetime = None

    async def completion(**payload):
        model = payload["model"]
        if model == "reflection-probe":
            proposal = ReflectionProposal(decision_summary="No unsolicited contact is needed now.")
            if phase == "host":
                proposal = ReflectionProposal(
                    contact=ContactProposal(
                        target="channel",
                        member_ref=None,
                        key="painting",
                        purpose="share",
                        topic="Share a painting idea",
                        reason="An original group conversation opening",
                        evidence_turn_ids=[],
                    ),
                    decision_summary="Offer a shared painting topic.",
                )
            return response(model, content=proposal.model_dump_json())
        if model == "evaluation-probe":
            episodes = json.loads(payload["messages"][-1]["content"])["episodes"]
            return response(
                model,
                content=json.dumps(
                    {
                        "processed_turn_ids": [item["turn_id"] for item in episodes],
                        "profile_patches": [],
                        "memory_items": [],
                    }
                ),
            )
        assert model == "dialogue-probe", model
        if not payload.get("tools"):
            source = json.loads(payload["messages"][-1]["content"])
            assert set(source) == {"participants", "events"}, source
            assert isinstance(source["events"], list)
            counts["handoff"] += 1
            return response(model, content=json.dumps({
                "topic": "A shared conversation",
                "goals": [], "decisions": [], "constraints": [], "open_loops": [],
                "confirmed_deliveries": [], "relevant_event_refs": [],
            }))
        counts[phase] += 1
        expected_calls = 3 if phase == "group" else 1
        assert counts[phase] <= expected_calls, (
            phase,
            [
                {
                    "role": message["role"],
                    "tool_call_id": message.get("tool_call_id"),
                    "content": str(message.get("content", ""))[:2000] if message["role"] == "tool" else "",
                    "tools": [item.get("function", {}).get("name") for item in message.get("tool_calls", [])],
                }
                for message in payload["messages"][-10:]
            ],
        )
        requests.append((phase, payload))
        names = {item["function"]["name"] for item in payload.get("tools", [])}
        assert "finish_turn" in names, names
        if phase in {"normal", "private", "host"}:
            assert read_only_group_contexts(payload) == [], payload["messages"]
        if phase == "group" and any(item["content"] == "Probe correction" for item in current_inputs(payload)):
            return response(model, calls=[
                call("send_msg", {"segments": [{"type": "text", "text": "Independent directed reply"}]}, "independent"),
                call("finish_turn", {"outcome": "delivered", "continuation": "listen"}, "independent-finish"),
            ])
        if phase == "group" and counts[phase] == 1:
            admitted = current_inputs(payload)
            assert {item["content"] for item in admitted} == {"Probe alpha", "Probe beta"}, admitted
            assert len({item["speaker_id"] for item in admitted}) == 2
            contexts = read_only_group_contexts(payload)
            assert len(contexts) == 1, contexts
            prior = contexts[0]
            assert prior["kind"] == "prior_group_facts", prior
            assert prior["read_only"] is True, prior
            assert prior["history"]["status"] == "available", prior
            assert [item["text"] for item in prior["history"]["messages"]] == [REJECTED_AMBIENT], prior
            assert REJECTED_AMBIENT not in {item["content"] for item in admitted}
            state = steering_module.current_steering()
            assert state is not None
            entered.set()
            async with asyncio.timeout(30):
                while len(state.inputs) < 3:
                    await asyncio.sleep(0.01)
            supplement_visible.set()
            await release.wait()
            return response(
                model, calls=[call("send_msg", {"segments": [{"type": "text", "text": "Stale candidate"}]}, "stale")]
            )
        if phase == "fallback_silent":
            assert read_only_group_contexts(payload) == []
            return response(
                model,
                calls=[call("finish_turn", {"outcome": "silent", "reason": "No useful contribution now."}, "fallback-silent")],
            )
        text = {
            "normal": "Normal reply",
            "group": "Companion reply",
            "private": "Private reply",
            "host": "Shared painting idea",
            "followup": "Continuing the shared thought",
            "member_followup": "Animation too, from the same actual member",
            "fallback_reply": "A response chosen by the main model",
        }[phase]
        if phase == "host":
            assert current_inputs(payload) == []
        if phase == "followup":
            host_text = MessageChain.of(wire[-1]["content"]).extract_plain_text().strip()
            assert host_text, payload["messages"]
            assert any(
                message["role"] == "assistant" and host_text in str(message.get("content"))
                for message in payload["messages"]
            ), payload["messages"]
            contexts = read_only_group_contexts(payload)
            assert len(contexts) == 1, contexts
            assert "That painting idea sounds good" not in json.dumps(contexts)
        calls = [call("send_msg", {"segments": [{"type": "text", "text": text}]}, f"send-{phase}")]
        if phase != "normal":
            inputs = current_inputs(payload)
            if phase == "followup":
                inputs = inputs[-1:]
            if phase == "group":
                assert {item["content"] for item in inputs} == {
                    "Probe alpha",
                    "Probe beta",
                    AMBIENT_SUPPLEMENT,
                }, inputs
                assert len({item["speaker_id"] for item in inputs}) == 3
                contexts = read_only_group_contexts(payload)
                assert len(contexts) == 2, contexts
                assert all(context["read_only"] is True for context in contexts)
                assert [len(context["history"]["messages"]) for context in contexts] == [1, 3], contexts
                assert all(REJECTED_AMBIENT in json.dumps(context) for context in contexts)
                assert AMBIENT_SUPPLEMENT not in json.dumps(contexts)
                calls = [
                    call(
                        "send_msg",
                        {
                            "reply_to_ref": item["reply_to_ref"],
                            "segments": [
                                {"type": "mention", "target": item["participant_ref"]},
                                {"type": "text", "text": f" Companion reply to {item['content']}"},
                            ],
                        },
                        f"reply-member-{index}",
                    )
                    for index, item in enumerate(inputs)
                ]
        calls.append(
            call(
                "finish_turn",
                {"outcome": "delivered", "reason": "The intended response is confirmed.",
                 "continuation": "listen" if phase == "group" else "end",
                 **({"engaged_speakers": list(dict.fromkeys(item["speaker_id"] for item in current_inputs(payload)))}
                    if phase == "group" else {})},
                f"finish-{phase}",
            )
        )
        return response(model, calls=calls)

    async def checked_completion(**payload):
        try:
            return await completion(**payload)
        except Exception:
            import traceback

            traceback.print_exc()
            raise

    provider_wire = OpenAIWireTransport(checked_completion)
    sdk_patch = patch("agno.models.openai.chat.AsyncOpenAIClient", provider_wire.client)
    sdk_patch.start()
    Path("entari.json").write_text(json.dumps(config), encoding="utf-8")
    app = Entari.load("entari.json")
    manager = it(Launart)
    manager.add_component(AiohttpClientService())
    manager.add_component(app)
    startup_ready = asyncio.Event()
    ready_scope = Scope.of()

    async def after_native_ready():
        startup_ready.set()

    ready_scope.register(after_native_ready, event=Ready, priority=2000)
    from entari_plugin_database import Base, service as database, get_session

    # The probe exercises an existing isolated schema, not concurrent first-start DDL.
    async with database.engines[""].begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    account = Account(
        Login(platform="test", adapter="test", user=User("bot", name="Bot")), ApiInfo(), [], EntariProtocol
    )
    account.connected.set()
    app.accounts["companion-probe"] = account
    channels = {
        "normal": Channel("normal", ChannelType.TEXT),
        "group": Channel("group", ChannelType.TEXT),
        "private": Channel("private", ChannelType.DIRECT),
        "fallback": Channel("fallback", ChannelType.TEXT),
    }

    async def call_api(action, params):
        if action == Api.CHANNEL_GET:
            channel = channels[params["channel_id"]]
            return {"id": channel.id, "type": channel.type.value}
        if action == Api.MESSAGE_CREATE:
            wire.append(dict(params))
            return [{"id": f"receipt-{len(wire)}", "content": params["content"]}]
        raise AssertionError(f"Unexpected external action: {action}")

    account.protocol.call_api = call_api

    def event(channel, user, identifier, text, *, directed=False):
        elements = [Text(text)]
        if directed:
            elements.insert(0, At("bot"))
        return MessageCreatedEvent(
            account,
            Event(
                EventType.MESSAGE_CREATED,
                datetime.now(UTC),
                account.self_info,
                channel=channels[channel],
                user=User(user, name="Shared display name"),
                message=MessageObject(identifier, str(MessageChain(elements))),
            ),
        )

    async def scenario():
        nonlocal phase, clock_module, original_datetime, clock_offset, steering_module
        # Launart marks blocking before a service's initialization body runs;
        # only the ordered Ready chain includes the completed product cutover.
        await asyncio.wait_for(startup_ready.wait(), 30)
        await asyncio.wait_for(plugin_service.status.wait_for("blocking"), 30)
        await asyncio.wait_for(app.status.wait_for("blocking"), 30)
        companion = manager.get_component("llm_chat.companion.service")
        await asyncio.wait_for(companion.status.wait_for("blocking"), 30)
        from entari_plugin_user.utils import get_user

        # Exercise existing members; concurrent first-enrollment DDL/DML is not this probe's contract.
        for user_id in ("normal-user", "alpha", "beta", "gamma", "delta", "peer"):
            await get_user("test", User(user_id, name="Shared display name"))
        package = type(companion).__module__.rsplit(".", 2)[0]
        session_manager = importlib.import_module(f"{package}.session_manager")
        models = importlib.import_module(f"{package}.models")
        async with get_session() as db:
            for key in ("product_domains_v1", "scope_policy_v1"):
                marker = await db.get(models.MigrationState, key)
                assert marker is not None and marker.status == "completed", key
        store = importlib.import_module(f"{package}.companion.store")
        steering_module = importlib.import_module(f"{package}.steering")
        clock_module = importlib.import_module(type(companion).__module__)
        original_datetime = clock_module.datetime

        class ProbeDateTime(datetime):
            @classmethod
            def now(cls, tz=None):
                current = clock()
                return current.astimezone(tz) if tz is not None else current.replace(tzinfo=None)

        # Replace only the external clock, not the registered service or its owner.
        clock_module.datetime = ProbeDateTime
        policy_store = importlib.import_module(f"{package}.scope_policy_store")

        async def enable(channel, *, participation="ambient", proactive=False):
            native = Session(account, event(channel, "alpha", f"setup-{channel}", "Setup"))
            scope = await session_manager.get_or_create_scope(session_manager.scope_identity(native))
            async with get_session() as db:
                policy = await policy_store.ensure_scope_policy(db, scope, "alpha", now=clock())
                await db.commit()
            await policy_store.update_scope_policy(scope.id, expected_revision=policy.revision,
                participation=participation, proactive_contact=proactive, persona_key="alpha", now=clock())
            return scope

        async def finish(scope):
            async with asyncio.timeout(40):
                while companion.dialogues.active(scope.id):
                    await asyncio.sleep(0.01)

        await es.publish(event("normal", "normal-user", "normal-ignored", "Ignored ambient input"))
        await es.publish(event("normal", "normal-user", "normal-directed", "Addressed input", directed=True))
        assert counts["normal"] == 1, (counts, wire)
        assert len(wire) == 1, (counts, wire)
        async with get_session() as db:
            normal_scope = await db.scalar(select(models.ChatScope).where(
                models.ChatScope.platform == "test", models.ChatScope.account_id == "bot",
                models.ChatScope.channel_id == "normal"))
            assert normal_scope is not None
            normal_policy = await policy_store.load_scope_policy(db, normal_scope.id)
            assert normal_policy is not None
            assert normal_policy.participation == "followup"
            assert normal_policy.proactive_contact is False

        assert decision_requests == [], decision_requests

        phase = "rejected"
        scope = await enable("group")
        await es.publish(event("group", "peer", "group-rejected", REJECTED_AMBIENT))
        await finish(scope)
        await companion.dialogues.drain()
        assert counts["rejected"] == 0, (counts, wire)
        assert len(wire) == 1, (counts, wire)
        assert len(decision_requests) == 1, decision_requests
        assert [item["text"] for item in decision_requests[0]["incoming"]["messages"]] == [REJECTED_AMBIENT]

        phase = "group"
        await es.publish(event("group", "alpha", "group-a", "Probe alpha"))
        await es.publish(event("group", "beta", "group-b", "Probe beta"))
        await asyncio.wait_for(entered.wait(), 30)
        assert len(decision_requests) == 2, decision_requests
        await es.publish(event("group", "delta", "group-d", AMBIENT_SUPPLEMENT))
        await asyncio.wait_for(supplement_visible.wait(), 30)
        assert len(decision_requests) == 3, decision_requests
        assert [item["text"] for item in decision_requests[-1]["incoming"]["messages"]] == [AMBIENT_SUPPLEMENT]
        independent = es.publish(event("group", "gamma", "group-c", "Probe correction", directed=True))
        await asyncio.wait_for(independent, 30)
        release.set()
        await finish(scope)
        assert counts["group"] == 3, (counts, wire)
        assert len(wire) == 5, (counts, wire)
        assert len(decision_requests) == 3, "Directed steering must bypass Decisions"
        assert "Stale candidate" not in json.dumps(wire)
        group_chains = [MessageChain.of(item["content"]) for item in wire[1:] if "Companion reply" in item["content"]]
        assert {
            (tuple(item.id for item in chain.get(Quote)), tuple(item.id for item in chain.get(At)))
            for chain in group_chains
        } == {
            (("group-a",), ("alpha",)),
            (("group-b",), ("beta",)),
            (("group-d",), ("delta",)),
        }

        phase = "member_followup"
        await es.publish(event("group", "alpha", "member-followup", "Animation too?"))
        assert counts["member_followup"] == 1, (counts, wire)
        assert len(decision_requests) == 3, "Member continuation must not request a participation classifier"
        phase = "private"
        private_scope = await enable("private")
        await es.publish(event("private", "peer", "private-a", "Private input"))
        await finish(private_scope)
        assert counts["private"] == 1, (counts, wire)
        assert len(wire) == 7, (counts, wire)
        assert len(decision_requests) == 3, "Private companion input must bypass Decisions"
        assert wire[-1]["channel_id"] == "private"
        assert MessageChain.of(wire[-1]["content"]).extract_plain_text().strip()
        await companion.drain()

        phase = "host"
        await enable("private", participation="followup", proactive=False)
        await enable("group", proactive=True)
        host_scope = scope
        wake_at = (clock() + timedelta(minutes=6)).astimezone(ZoneInfo("Asia/Shanghai"))
        if wake_at.hour >= 23:
            wake_at = (wake_at + timedelta(days=1)).replace(hour=7, minute=1)
        elif wake_at.hour < 7:
            wake_at = wake_at.replace(hour=7, minute=1)
        clock_offset += wake_at.astimezone(UTC) - clock()
        await companion.claim_ready()
        await asyncio.wait_for(companion.drain(), 30)
        assert counts["host"] == 1, (counts, wire)
        assert len(wire) == 8, wire
        assert len(decision_requests) == 3, "Autonomous reflection must bypass ambient speaking admission"
        contact = (await store.read_contact_history(host_scope.id, "alpha"))[0]
        assert contact["status"] == "delivered"
        async with get_session() as db:
            host_turn = await db.get(models.AgentTurn, contact["turn_id"])
            assert host_turn.trigger_kind == "autonomous"
            assert host_turn.user_id == ""

        phase = "followup"
        await es.publish(event("group", "peer", "host-followup", "That painting idea sounds good"))
        await finish(host_scope)
        assert counts["followup"] == 1, (counts, wire)
        assert len(wire) == 9, (counts, wire)
        assert len(decision_requests) == 4, decision_requests
        async with get_session() as db:
            turns = list(
                (await db.scalars(select(models.AgentTurn).where(models.AgentTurn.trigger_kind == "message"))).all()
            )
            assert {turn.trigger_message_id for turn in turns} == {
                "normal-directed",
                "group-a",
                "private-a",
                "group-c",
                "member-followup",
                "host-followup",
            }, turns
            assert all(turn.status == "completed" for turn in turns), [
                (turn.trigger_message_id, turn.status) for turn in turns
            ]
            group_turn = next(turn for turn in turns if turn.trigger_message_id == "group-a")
            events = list(
                (await db.scalars(select(models.AgentEvent).where(models.AgentEvent.turn_id == group_turn.id))).all()
            )
            sources = [
                json.loads(item.payload_json)["host_author"] for item in events if item.event_type == "user_input"
            ]
            assert {item["source_message_id"] for item in sources} == {"group-a", "group-b", "group-d"}, (
                sources
            )
            assert len({item["user_id"] for item in sources}) == 3
            assert len([item for item in events if item.event_type == "assistant_output"]) == 1
        phase = "fallback_silent"
        fallback_scope = await enable("fallback")
        await es.publish(event("fallback", "peer", "fallback-silent", FALLBACK_SILENT))
        await finish(fallback_scope)
        assert counts["fallback_silent"] == 1, (counts, wire)
        assert len(decision_requests) == 5, decision_requests
        assert len(wire) == 9, wire

        phase = "fallback_reply"
        await es.publish(event("fallback", "peer", "fallback-reply", FALLBACK_REPLY))
        await finish(fallback_scope)
        assert counts["fallback_reply"] == 1, (counts, wire)
        assert len(decision_requests) == 6, decision_requests
        assert len(wire) == 10, wire
        assert wire[-1]["channel_id"] == "fallback"
        async with get_session() as db:
            fallback_turns = list(
                (
                    await db.scalars(
                        select(models.AgentTurn).where(
                            models.AgentTurn.trigger_message_id.in_(["fallback-silent", "fallback-reply"])
                        )
                    )
                ).all()
            )
            assert {turn.trigger_message_id: turn.status for turn in fallback_turns} == {
                "fallback-silent": "silent",
                "fallback-reply": "completed",
            }
        sys.stdout.write(
            json.dumps(
                {
                    "new_scope_directed_entry": True,
                    "ambient_scope_owner": True,
                    "directed_member_independent": True,
                    "member_followup_without_classifier": True,
                    "per_message_reply_targets": True,
                    "per_member_native_mentions": True,
                    "stale_candidate_sent": False,
                    "private_native_route": True,
                    "host_to_live_history": True,
                    "low_score_no_generation": True,
                    "official_decisions_admission": True,
                    "ambient_supplement_admitted": True,
                    "read_only_prior_group_context": True,
                    "directed_private_bypass": True,
                    "unavailable_main_model_decision": True,
                    "main_model_fallback_can_silence": True,
                    "official_decisions_requests": len(decision_requests),
                    "real_native_receipts": len(wire),
                    "distinct_group_authors": len(sources),
                }
            )
            + "\n"
        )
        sys.stdout.flush()
        if hold:
            sys.stdout.write("NATIVE_COMPANION_READY\n")
            sys.stdout.flush()
            await asyncio.Event().wait()

    failures = []

    class ProbeService(Service):
        id = "companion.probe"
        required = {"entari.service"}
        stages = {"blocking"}

        async def launch(self, manager):
            async with self.stage("blocking"):
                try:
                    await scenario()
                except Exception as exc:
                    failures.append(exc)
                finally:
                    release.set()
                    if clock_module is not None:
                        clock_module.datetime = original_datetime
                    manager.status.exiting = True
                    if group := manager.task_group:
                        group.stop = True
                        if group.blocking_task is not None:
                            group.blocking_task.cancel()

    manager.add_component(ProbeService())
    try:
        async with asyncio.timeout(None if hold else 100):
            await manager.launch()
    finally:
        account.connected.clear()
        await account.protocol.session.close()
        await asyncio.gather(*ready_scope.dispose())
        sdk_patch.stop()
        await provider_wire.close()
    if failures:
        raise failures[0]


if __name__ == "__main__":
    asyncio.run(main())
