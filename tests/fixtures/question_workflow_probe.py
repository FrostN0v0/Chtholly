"""Actual Entari/Launart question routing probe; run prepare then resume in one isolated cwd.

External provider and protocol IO are scripted. Plugin loading, native dispatch,
identity resolution, database readiness, queues, tools, receipts and task state are real.
The two phases must run in separate Python processes to exercise restart recovery.
"""

from __future__ import annotations

import sys
import json
import asyncio
from hashlib import sha256
from pathlib import Path
from datetime import UTC, datetime
import importlib
from collections import Counter
from unittest.mock import patch

from creart import it
from satori import At, Text, User, Event, Login, Quote, Channel, EventType, ChannelType
from launart import Launart, Service
from scripts.native_probe_transport import OpenAIWireTransport, registered_tool
from sqlalchemy import select
from satori.const import Api
from satori.model import MessageObject
from arclet.entari import Ready, Entari, Session, MessageChain
from satori.client import Account, ApiInfo
from arclet.letoderea import Scope, es
from arclet.entari.session import EntariProtocol
from arclet.letoderea.utils import set_event_loop
from arclet.entari.event.base import MessageCreatedEvent
from arclet.entari.plugin import find_plugin
from arclet.entari.command import execute
from arclet.entari.plugin.service import plugin_service
from graia.amnesia.builtins.aiohttp import AiohttpClientService

MODES = ("normal", "group", "private")
STATE_FILE = Path("question-workflow-state.json")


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


async def main(phase: str) -> None:
    if phase not in {"prepare", "resume"}:
        raise ValueError("Expected prepare or resume")
    set_event_loop(asyncio.get_running_loop())
    root = Path(__file__).resolve().parents[2]
    storage_key = sha256(str(Path.cwd().resolve()).encode()).hexdigest()[:16]
    config = {
        "basic": {
            "network": [],
            "external_dirs": [str(root / "plugins")],
            "prefix": ["/"],
            "superusers": {"qq-client": ["alice"]},
            "log": {"level": "warning", "rich_error": False},
        },
        "plugins": {
            "$prefix": [{"key": "", "plugins": ["channel_perception", "llm_chat"]}],
            ".localdata": {"app_name": "question-workflow-probe-" + storage_key},
            ".scheduler": {},
            "database": {"type": "sqlite", "name": "probe.db", "create_table_at": "preparing"},
            "server": {"host": "127.0.0.1", "port": 0, "path": "satori", "adapters": []},
            "entari_plugin_webui": {"password": "synthetic-question-probe-password"},
            "user": {},
            "channel_perception": {},
            "llm": {
                "api_key": "synthetic-question-probe-key",
                "base_url": "https://provider.invalid/v1",
                "models": [
                    {"name": f"{name}-question-probe", "alias": name, "provider": "openai-compatible"}
                    for name in ("dialogue", "evaluation", "alternate")
                ],
            },
            "llm_chat": {
                "$filter": "channel.type is public",
                "chat": {"model": "dialogue", "questions": {"enabled": True, "expiry_hours": 24}},
                "operations": {"routes": {"chat": ["dialogue"], "vision_chat": ["dialogue"]}},
                "memory": {"extraction": {"model": "evaluation"}, "enabled": False},
                "media": {"images": {"tagging": {"enabled": False}}},
                "web": {"enabled": False},
                "persona": {"default_persona": "alpha", "personas": {
                    "alpha": {"name": "Alpha", "prompt": "Alpha is concise and follows actual task results."},
                }},
            },
        },
    }
    operation = "startup"
    counts = Counter()
    requests = []
    attempts = []
    receipts = []
    platform_messages = (
        json.loads(STATE_FILE.read_text(encoding="utf-8"))["platform_messages"] if phase == "resume" else []
    )
    transport_unknown = False

    async def completion(**payload):
        model = payload["model"]
        if model == "evaluation-question-probe":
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
        expected_model = "alternate" if operation in {"addressed_exchange", "member_followup"} else "dialogue"
        assert model == expected_model + "-question-probe", (operation, model)
        first_content = payload["messages"][0].get("content", "")
        if isinstance(first_content, str) and first_content.startswith("Classify whether the real member"):
            assert operation == "resume_group", (operation, payload)
            assert "tools" not in payload
            counts["semantic_association"] += 1
            return response(model, content='{"is_answer":true,"confidence":0.99,"selected_option":null}')
        counts[operation] += 1
        assert counts[operation] == 1, (operation, counts, payload["messages"][-3:])
        requests.append((operation, payload))
        names = {item["function"]["name"] for item in payload.get("tools", [])}
        assert {"ask", "send_msg", "finish_turn"} <= names, (operation, names)
        if operation in {"addressed_exchange", "member_followup"}:
            continuation = "listen" if operation == "addressed_exchange" else "end"
            return response(model, calls=[
                call("send_msg", {"segments": [{"type": "text", "text": "REPLIED_" + operation}]}, operation),
                call("finish_turn", {"outcome": "delivered", "continuation": continuation}, "finish-" + operation),
            ])
        if operation.startswith("prepare_"):
            mode = operation.removeprefix("prepare_")
            return response(
                model,
                calls=[
                    call(
                        "send_msg",
                        {"segments": [{"type": "text", "text": "PREPARED_" + mode}]},
                        "prepare-prefix-" + mode,
                    ),
                    call(
                        "ask",
                        {"question": f"Which shade should I use for {mode}?", "allow_free_text": True},
                        "question-" + mode,
                    ),
                ],
            )
        if operation.startswith("peer_"):
            assert "original_authorized_work" not in json.dumps(payload["messages"])
            return response(model, content="INDEPENDENT_REPLY_" + operation.removeprefix("peer_"))
        if operation.startswith("resume_"):
            mode = operation.removeprefix("resume_")
            visible = json.dumps(payload["messages"])
            assert "original_authorized_work" in visible
            assert "QUESTION_TASK_" + mode in visible
            assert "PREPARED_" + mode in visible, "The completed send outcome was not restored"
            return response(
                model,
                calls=[
                    call("send_msg", {"segments": [{"type": "text", "text": "DONE_" + mode}]}, "resume-send-" + mode),
                    call("finish_turn", {"outcome": "delivered"}, "resume-end-" + mode),
                ],
            )
        if operation in {"unknown_prepare", "unknown_duplicate"}:
            return response(model, calls=[call("ask", {"question": "UNKNOWN_QUESTION: which shade?"}, operation)])
        raise AssertionError((operation, payload))

    provider_wire = OpenAIWireTransport(completion)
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

    # Match the existing native probes: DDL is ready before concurrent service startup.
    async with database.engines[""].begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    account = Account(
        Login(platform="qq-client", adapter="onebot", user=User("question-bot", name="Question Bot")),
        ApiInfo(),
        [],
        EntariProtocol,
    )
    account.connected.set()
    app.accounts[account.self_info.identifier] = account
    channels = {
        name: Channel(name, ChannelType.DIRECT if name == "private" else ChannelType.TEXT)
        for name in (*MODES, "private-peer", "unknown", "exchange")
    }

    async def call_api(action, params):
        if action == Api.CHANNEL_GET:
            channel = channels[params["channel_id"]]
            return {"id": channel.id, "type": channel.type.value}
        if action == Api.MESSAGE_GET:
            message = next(
                (
                    item
                    for item in platform_messages
                    if item["native_id"] == params["message_id"] and item["channel_id"] == params["channel_id"]
                ),
                None,
            )
            assert message is not None, ("Unknown platform message", params)
            return {
                "id": message["native_id"],
                "content": message["content"],
                "user": {"id": account.self_id, "name": "Question Bot"},
            }
        if action == Api.MESSAGE_CREATE:
            attempts.append(dict(params))
            if transport_unknown:
                raise TimeoutError("Scripted unknown native receipt; never retry")
            native_id = f"{phase}-receipt-{len(receipts) + 1}"
            receipts.append({**params, "native_id": native_id})
            platform_messages.append(receipts[-1])
            return [{"id": native_id, "content": params["content"]}]
        raise AssertionError((action, params))

    account.protocol.call_api = call_api

    def event(channel, user, native_id, text, *, directed=False, quote_id=""):
        elements = [Text(text)]
        if quote_id:
            elements.insert(0, Quote(quote_id))
        if directed:
            elements.insert(0, At(account.self_id))
        return MessageCreatedEvent(
            account,
            Event(
                EventType.MESSAGE_CREATED,
                datetime.now(UTC),
                account.self_info,
                channel=channels[channel],
                user=User(user, name=user),
                message=MessageObject(native_id, str(MessageChain(elements))),
            ),
        )

    async def scenario():
        nonlocal operation, transport_unknown
        await asyncio.wait_for(startup_ready.wait(), 30)
        await asyncio.wait_for(plugin_service.status.wait_for("blocking"), 30)
        await asyncio.wait_for(app.status.wait_for("blocking"), 30)
        owner = find_plugin("llm_chat")
        assert owner is not None
        package = owner.module.__name__
        chat_config = importlib.import_module(f"{package}.chat_handler").config
        models = importlib.import_module(f"{package}.models")
        question_models = importlib.import_module(f"{package}.questions.models")
        question_store = importlib.import_module(f"{package}.questions.store")
        sessions = importlib.import_module(f"{package}.session_manager")
        personality = importlib.import_module(f"{package}.personality")
        policies = importlib.import_module(f"{package}.scope_policy_store")
        turns = importlib.import_module(f"{package}.channel_turns")
        steering = importlib.import_module(f"{package}.steering")
        runtime = importlib.import_module(f"{package}.agent_runtime")
        from entari_plugin_llm.tools import available_functions
        from entari_plugin_user.utils import get_user

        assert runtime._initialized, "Native agent store was not initialized"
        assert question_store.question_store_initialized(), "Native question store was not initialized"
        schema = registered_tool("ask").function.parameters
        assert {"question", "options", "allow_free_text"} == set(schema["properties"])
        assert "session" not in schema["properties"]
        for user in ("alice", "peer"):
            await get_user(account.platform, User(user, name=user))

        async def publish(native):
            await es.publish(native)

        async def question_for(channel):
            async with get_session() as db:
                return await db.scalar(
                    select(question_models.PendingQuestion)
                    .join(models.ChatScope, models.ChatScope.id == question_models.PendingQuestion.scope_id)
                    .where(models.ChatScope.channel_id == channel)
                    .order_by(question_models.PendingQuestion.id.desc())
                )

        async def configure_scope(channel):
            source = Session(account, event(channel, "alice", "setup-" + channel, "setup"))
            scope = await sessions.get_or_create_scope(sessions.scope_identity(source))
            await personality.select_scope_persona(chat_config, scope.id, "alpha")
            async with get_session() as db:
                policy = await policies.ensure_scope_policy(db, scope, "alpha")
                await db.commit()
            await policies.update_scope_policy(
                scope.id, expected_revision=policy.revision,
                participation="directed" if channel == "normal" else "followup",
                persona_key="alpha", now=datetime.now(UTC),
            )
            return scope

        async def chat_command(text, user="alice", channel="exchange"):
            source = Session(account, event(channel, user, "control-" + text, text))
            return await execute(text, source)

        if phase == "prepare":
            async def must_stay_silent(channel, user, message):
                before = len(provider_wire.requests), len(attempts)
                await publish(event(channel, user, message, "Just talking with someone else."))
                assert before == (len(provider_wire.requests), len(attempts)), "Unaddressed input started a reply"

            async def participation(user, mode):
                session = Session(account, event("exchange", user, "cmd-" + mode, "command"))
                return await execute("llmchat participation " + mode, session)

            await must_stay_silent("exchange", "peer", "before-address")
            assert "权限不足" in await participation("peer", "ambient")
            assert "自然参与" in await participation("alice", "ambient")
            assert "连续对话" in await participation("alice", "followup")
            assert "用法" in await participation("alice", "outreach")
            assert "/模型" in await chat_command("聊天帮助")
            listing = await chat_command("模型")
            assert "3. alternate" in listing and "当前 · 跟随默认" in listing
            assert "synthetic-question-probe-key" not in listing and "provider.invalid" not in listing
            assert "当前 · 跟随默认" in await chat_command("llmchat model")
            assert "连续对话" in await chat_command("群聊模式 连续")
            assert "权限不足" in await chat_command("模型 3", user="peer")
            assert "没找到" in await chat_command("模型 99")
            assert "alternate-question-probe" in await chat_command("切换模型 3")
            assert "当前已是" in await chat_command("llmchat model alternate")
            assert "当前已是" in await chat_command("模型 alternate-question-probe")
            assert "alternate-question-probe" in await chat_command("会话")
            assert "dialogue-question-probe" in await chat_command("会话", channel="group")
            assert "Alpha" in await chat_command("角色 Alpha")
            assert not provider_wire.requests, "Inspecting or choosing a model started a model call"
            operation = "addressed_exchange"
            await publish(event("exchange", "alice", "hello", "Can you help?", directed=True))
            assert "REPLIED_addressed_exchange" in receipts[-1]["content"]
            await must_stay_silent("exchange", "peer", "bystander")
            operation = "member_followup"
            await publish(event("exchange", "alice", "thanks", "Thanks, that is all."))
            assert "REPLIED_member_followup" in receipts[-1]["content"]
            await must_stay_silent("exchange", "alice", "after-end")
            state = {"questions": {}}
            for mode in MODES:
                scope = await configure_scope(mode)
                operation = "prepare_" + mode
                source = event(
                    mode,
                    "alice",
                    "source-" + mode,
                    f"QUESTION_TASK_{mode}: prepare this design after I choose its shade.",
                    directed=mode != "private",
                )
                await publish(source)
                saved = await question_for(mode)
                assert saved is not None, (mode, counts, attempts)
                assert saved.status == "open", (mode, saved, counts, attempts)
                assert steering.participant_scope(Session(account, source)) not in turns._ACTIVE_PARTICIPANT_TURNS
                async with get_session() as db:
                    original = await db.get(models.AgentTurn, saved.source_turn_id)
                    assert original.status == "waiting_input"
                    task = await db.scalar(
                        select(question_models.QuestionTask).where(
                            question_models.QuestionTask.task_ref == saved.task_ref
                        )
                    )
                    assert task.original_work.startswith("QUESTION_TASK_" + mode)
                    assert "send_msg" in task.checkpoint_json
                    assert "PREPARED_" + mode in task.checkpoint_json
                receipt_ids = json.loads(saved.receipts_json)
                assert len(receipt_ids) == 1
                assert sum(f"Which shade should I use for {mode}?" in item["content"] for item in receipts) == 1
                state["questions"][mode] = {
                    "question_ref": saved.question_ref,
                    "task_ref": saved.task_ref,
                    "receipt_id": receipt_ids[0],
                    "source_turn_id": saved.source_turn_id,
                    "scope_id": scope.id,
                }
                operation = "peer_" + mode
                peer_channel = "private-peer" if mode == "private" else mode
                # A different real actor can quote the question without becoming its respondent.
                await publish(
                    event(
                        peer_channel,
                        "peer",
                        "peer-" + mode,
                        "An independent greeting request.",
                        directed=True,
                        quote_id=receipt_ids[0] if mode != "private" else "",
                    )
                )
                current = await question_for(mode)
                assert current.status == "open"
                assert current.resume_turn_id is None
            operation = "unknown_prepare"
            transport_unknown = True
            await publish(
                event(
                    "unknown",
                    "alice",
                    "unknown-source",
                    "UNKNOWN_TASK: choose a shade before continuing.",
                    directed=True,
                )
            )
            transport_unknown = False
            unknown = await question_for("unknown")
            assert unknown.status == "unknown"
            assert json.loads(unknown.receipts_json) == []
            state["unknown_question_ref"] = unknown.question_ref
            state["platform_messages"] = platform_messages
            STATE_FILE.write_text(json.dumps(state), encoding="utf-8")
            before = dict(counts)
            await asyncio.sleep(0.05)
            assert dict(counts) == before, "A waiting task invoked a model without real input"
            assert len(attempts) == len(receipts) + 1
            summary = {
                "question_probe_phase": phase,
                "actual_entari_load": True,
                "native_listener_dispatch": True,
                "confirmed_waits": 3,
                "other_members_continue": True,
                "unknown_send_not_open": True,
                "idle_task_model_calls": 0,
                "confirmed_native_receipts": len(receipts),
                "passive_group_routing": True,
            }
        else:
            state = json.loads(STATE_FILE.read_text(encoding="utf-8"))
            assert attempts == [], "Startup replayed transport while questions were waiting"
            assert "alternate-question-probe" in await chat_command("会话")
            assert "dialogue-question-probe" in await chat_command("模型 默认")
            assert "dialogue-question-probe" in await chat_command("会话详情")
            assert receipts == [], "Startup replayed delivery while questions were waiting"
            for mode in MODES:
                saved = await question_for(mode)
                expected = state["questions"][mode]
                assert saved.question_ref == expected["question_ref"]
                assert saved.status == "open"
                assert saved.resume_turn_id is None
                operation = "resume_" + mode
                native = event(
                    mode,
                    "alice",
                    "answer-" + mode,
                    "I would like the deep navy shade.",
                    directed=False,
                    quote_id="" if mode == "group" else expected["receipt_id"],
                )
                before = len(receipts)
                await publish(native)
                current = await question_for(mode)
                assert current.status == "resumed", (mode, current.status, counts, attempts)
                assert current.resume_turn_id is not None, (mode, current.status, counts, attempts)
                assert current.resume_turn_id != expected["source_turn_id"]
                async with get_session() as db:
                    fresh = await db.get(models.AgentTurn, current.resume_turn_id)
                    assert fresh.status == "completed"
                    assert fresh.trigger_kind == "message"
                    assert fresh.user_id == current.user_id
                    inputs = (
                        await db.scalars(
                            select(models.AgentEvent).where(
                                models.AgentEvent.turn_id == fresh.id, models.AgentEvent.event_type == "user_input"
                            )
                        )
                    ).all()
                    assert inputs
                    assert all("QUESTION_TASK_" not in item.payload_json for item in inputs)
                assert len(receipts) == before + 1
                assert "DONE_" + mode in receipts[-1]["content"]
                assert all(
                    "PREPARED_" not in item["content"] and "Which shade should I use" not in item["content"]
                    for item in receipts
                )
                # Deliver the exact native answer event twice through the real event bus.
                previous_counts, previous_attempts = dict(counts), len(attempts)
                await publish(native)
                assert dict(counts) == previous_counts
                assert len(attempts) == previous_attempts
            operation = "unknown_duplicate"
            await publish(
                event(
                    "unknown",
                    "alice",
                    "unknown-source",
                    "UNKNOWN_TASK: choose a shade before continuing.",
                    directed=True,
                )
            )
            unknown = await question_for("unknown")
            assert unknown.question_ref == state["unknown_question_ref"]
            assert unknown.status == "unknown"
            assert len(attempts) == len(receipts) == 3
            assert counts["semantic_association"] == 1
            summary = {
                "question_probe_phase": phase,
                "actual_entari_load": True,
                "native_listener_dispatch": True,
                "recovered_waits": 3,
                "fresh_native_generations": 3,
                "duplicate_answers_consumed": 3,
                "natural_group_answer": True,
                "unknown_source_not_replayed": True,
                "completed_tools_not_replayed": True,
                "confirmed_native_receipts": len(receipts),
            }
        sys.stdout.write(json.dumps(summary) + "\n")
        sys.stdout.flush()

    failures = []

    class ProbeService(Service):
        id = "questions.workflow.probe"
        required = {"entari.service"}
        stages = {"blocking"}

        async def launch(self, manager):
            async with self.stage("blocking"):
                try:
                    await scenario()
                except Exception as exc:
                    failures.append(exc)
                finally:
                    manager.status.exiting = True
                    if group := manager.task_group:
                        group.stop = True
                        if group.blocking_task is not None:
                            group.blocking_task.cancel()

    manager.add_component(ProbeService())
    try:
        async with asyncio.timeout(120):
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
    asyncio.run(main(sys.argv[1]))
