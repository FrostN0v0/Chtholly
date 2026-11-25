"""Exercise native Agno tool pause/resume and confirmed sending without external IO.

Usage: uv run python -m scripts.probe_send_msg
Only the completion boundary and Satori call_api transport are isolated. Native
registration, subscriber DI, validation, media ownership, delivery and receipts run.
"""

from __future__ import annotations

import sys
import json
from types import SimpleNamespace
import asyncio
from pathlib import Path
from tempfile import TemporaryDirectory
import subprocess
from unittest.mock import patch

from scripts.native_probe_transport import OpenAIWireTransport, probe_environment


def run_probe(directory: Path) -> dict[str, object]:
    root = Path(__file__).resolve().parents[1]
    environment = probe_environment(root, directory)
    result = subprocess.run(
        [sys.executable, str(Path(__file__).resolve()), "--worker"],
        cwd=directory,
        env=environment,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=60,
        check=False,
    )
    if result.returncode:
        raise RuntimeError(f"Native send_msg probe failed:\n{result.stdout}\n{result.stderr}")
    summaries = []
    for line in result.stdout.splitlines():
        try:
            value = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(value, dict) and value.get("native_send_msg_probe") is True:
            summaries.append(value)
    if len(summaries) != 1:
        raise RuntimeError(f"Missing unique send_msg probe result:\n{result.stdout}\n{result.stderr}")
    return summaries[0]


async def _worker() -> dict[str, object]:
    from os import environ

    environ["AGNO_TELEMETRY"] = "false"
    from uuid import uuid4
    from base64 import b64decode
    from datetime import datetime

    from arclet.entari.config import EntariConfig
    from arclet.letoderea.utils import set_event_loop

    configuration = Path("entari.json")
    configuration.write_text(
        json.dumps({"basic": {"network": [], "log": {"level": "error", "rich_error": False}}, "plugins": {}}),
        encoding="utf-8",
    )
    EntariConfig.instance = EntariConfig.load(configuration)
    set_event_loop(asyncio.get_running_loop())

    from satori import At, Text, User, Event, Image, Login, Quote, Channel, EventType, ChannelType, MessageObject
    import litellm
    from satori.const import Api
    from arclet.entari import Session, MessageChain, MessageCreatedEvent
    from satori.client import Account, ApiInfo
    from arclet.letoderea import Scope, Contexts
    from arclet.entari.const import ITEM_SESSION
    from arclet.entari.plugin import niche, get_plugins
    from arclet.entari.session import EntariProtocol
    from arclet.entari.event.api import SendResponse
    from entari_plugin_llm.event import LLMToolEvent
    from entari_plugin_llm.config import ScopedModel
    from arclet.entari.plugin.model import PluginDispatcher, current_plugin

    from plugins.llm_chat.generation import generate_chat_response
    from plugins.llm_chat.web.policy import WebAccessLimits
    from plugins.llm_chat.tool_authorization import register_product_tool
    from plugins.llm_chat.core.delivery import DeliveryState
    from plugins.llm_chat.group_delivery import group_delivery_scope, install_group_delivery
    from plugins.llm_chat.prepared_media import prepare_media, resolve_media
    from plugins.llm_chat.tools.send_msg import SendMsgToolContext, register_send_msg
    from plugins.llm_chat.core.tool_trace import ToolTraceRecorder
    from plugins.llm_chat.tools.finish_turn import register_finish_turn

    account = Account(
        Login(sn=0, platform="qq-client", adapter="onebot", user=User("probe-bot", name="Bot")),
        ApiInfo(),
        [],
        EntariProtocol,
    )
    session = Session(
        account,
        MessageCreatedEvent(
            account,
            Event(
                EventType.MESSAGE_CREATED,
                datetime.now(),
                account.self_info,
                channel=Channel("probe-group", ChannelType.TEXT),
                user=User("probe-speaker", name="Alice"),
                message=MessageObject("probe-question", "Show the prepared image."),
            ),
        ),
    )
    state = DeliveryState()
    trace = ToolTraceRecorder()
    wire, receipts = [], []
    network = SimpleNamespace(outcome="confirmed")

    async def call_api(action, parameters):
        if action == Api.CHANNEL_GET:
            return {"id": parameters["channel_id"], "type": ChannelType.TEXT.value}
        assert action == Api.MESSAGE_CREATE, action
        wire.append(dict(parameters))
        if network.outcome == "unknown":
            return []
        return [{"id": "probe-confirmed-receipt", "content": parameters["content"]}]

    account.protocol.call_api = call_api
    observer = Scope.of()

    async def confirmed(event: SendResponse):
        if event.account is account:
            receipts.extend(event.result)

    # The event class is imported after isolated config setup, so bind the local
    # annotation explicitly rather than asking subscriber DI to resolve a string.
    confirmed.__annotations__["event"] = SendResponse
    observer.register(confirmed, event=SendResponse)
    dispose_delivery = install_group_delivery()
    owner = niche("send-msg-probe-" + uuid4().hex, config={})(lambda _plugin: None)
    owner.exec_apply()
    token = current_plugin.set(owner)
    prepared = {}
    prepare_calls = 0
    confirmations = 0
    provider_calls = 0
    secret = "SYNTHETIC_UNTRUSTED_TEXT_NEVER_IN_DIAGNOSTICS"
    pixels = b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+jZioAAAAASUVORK5CYII=")

    async def on_confirm():
        nonlocal confirmations
        confirmations += 1

    async def prepare_image():
        """Prepare one immutable synthetic image through the native media registry."""
        nonlocal prepare_calls
        prepare_calls += 1
        prepared.update(
            prepare_media(
                session,
                Image.of(raw=pixels, mime="image/png"),
                byte_count=len(pixels),
                tool_name="prepare_image",
                on_confirm=on_confirm,
            )
        )
        return prepared

    async def no_participant(_session, _reference):
        raise AssertionError("current_user must retain the native session speaker")

    def call(name, arguments, call_id):
        return {"id": call_id, "type": "function", "function": {"name": name, "arguments": json.dumps(arguments)}}

    async def completion(**payload):
        nonlocal provider_calls
        provider_calls += 1
        tools = [item for item in payload["messages"] if item["role"] == "tool"]
        if network.outcome == "unknown":
            calls = [] if tools else [
                call("send_msg", {"segments": [{"type": "text", "text": "Uncertain"}]}, identifier)
                for identifier in ("unknown-attempt", "forbidden-replay")
            ]
            return {
                "model": "send-msg-probe",
                "choices": [{"index": 0, "finish_reason": "tool_calls" if calls else "stop",
                             "message": {"role": "assistant", "content": "", "tool_calls": calls or None}}],
                "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
            }
        if provider_calls == 1:
            calls = [call("prepare_image", {}, "prepare-once")]
        elif provider_calls == 2:
            assert len(tools) == 1
            assert json.loads(tools[-1]["content"])["ok"] is True
            calls = [
                call(
                    "send_msg",
                    {"segments": [{"text": secret}, {"type": "media", "media_ref": prepared["media_ref"]}]},
                    "invalid-missing-tag",
                )
            ]
        elif provider_calls == 3:
            rejection = json.loads(tools[-1]["content"])
            assert rejection["ok"] is False
            assert "segments[0].type: missing required type tag" in rejection["error"]
            assert "reuse prepared media" in rejection["error"]
            assert secret not in rejection["error"]
            assert "input_value" not in rejection["error"]
            assert not wire
            assert state.delivery_attempts == state.text_messages == state.media_messages == 0
            assert resolve_media(session, [prepared["media_ref"]])[0].consumed is False
            calls = [
                call(
                    "send_msg",
                    {
                        "segments": [
                            {"type": "text", "text": "Before "},
                            {"type": "mention", "target": "current_user"},
                            {"type": "text", "text": " "},
                            {"type": "media", "media_ref": prepared["media_ref"]},
                            {"type": "text", "text": " after"},
                        ]
                    },
                    "corrected-once",
                )
            ]
        elif provider_calls == 4:
            assert json.loads(tools[-1]["content"])["data"]["status"] == "delivered"
            calls = [call("finish_turn", {"outcome": "delivered"}, "finish-confirmed")]
        else:
            raise AssertionError("Unexpected extra model continuation")
        return litellm.ModelResponse(
            model="openai/send-msg-probe",
            choices=[
                {
                    "index": 0,
                    "finish_reason": "tool_calls",
                    "message": {
                        "role": "assistant",
                        "content": None,
                        "tool_calls": calls,
                    },
                }
            ],
            usage={"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
        )

    provider_wire = OpenAIWireTransport(completion)
    sdk_patch = patch("agno.models.openai.chat.AsyncOpenAIClient", provider_wire.client)
    sdk_patch.start()
    model_config = ScopedModel(
        name="send-msg-probe",
        provider="openai-compatible",
        vision=True,
        api_key="synthetic-not-a-credential",
        base_url="https://provider.invalid/v1",
        prompt="",
        extra={},
    )
    resolver_patches = [
        patch(f"{name}.get_model_config", lambda *_args, **_kwargs: model_config)
        for name in ("entari_plugin_llm.service", "utils.llm_model_core.snapshot")
    ]
    for resolver_patch in resolver_patches:
        resolver_patch.start()
    try:
        dispatcher = PluginDispatcher(owner, LLMToolEvent)
        dispatcher.register_hooks.append(register_product_tool)
        prepare_image.__module__ = dispatcher.plugin.module.__name__
        dispatcher(prepare_image)
        register_send_msg(dispatcher, SendMsgToolContext(no_participant))
        register_finish_turn(dispatcher)
        context = Contexts({ITEM_SESSION: session})
        with group_delivery_scope(session):
            await generate_chat_response(
                [{"role": "user", "content": "Show the prepared image."}],
                system="Use the prepared image and correct only unsent invalid calls.",
                model="send-msg-probe",
                channel_id=session.channel.id,
                ctx=context,
                web_limits=WebAccessLimits(0, 0, 0),
                delivery_state=state,
                tool_trace=trace,
            )
        assert provider_calls == 4
        assert prepare_calls == confirmations == 1
        assert [(event.tool_name, event.status, event.effect) for event in trace.events] == [
            ("prepare_image", "succeeded", "none"),
            ("send_msg", "rejected", "none"),
            ("send_msg", "succeeded", "confirmed"),
            ("finish_turn", "succeeded", "none"),
        ]
        assert len(wire) == len(receipts) == state.delivery_attempts == state.confirmed_deliveries == 1
        assert receipts[0].id == "probe-confirmed-receipt"
        assert state.confirmed_media_deliveries == 1
        chain = MessageChain.of(wire[0]["content"])
        assert [item.id for item in chain.get(Quote)] == ["probe-question"]
        assert [type(item) for item in chain if not isinstance(item, Quote)] == [Text, At, Text, Image, Text]
        assert chain.get(At)[0].id == session.user.id
        assert chain.extract_plain_text() == "Before   after"

        # A second actual Agent tool batch observes the same unknown delivery
        # state; it must never retry a send whose platform result is uncertain.
        network.outcome = "unknown"
        unknown_state, unknown_trace = DeliveryState(), ToolTraceRecorder()
        with group_delivery_scope(session):
            try:
                await generate_chat_response(
                    [{"role": "user", "content": "Try the uncertain delivery once."}],
                    system="Never replay an uncertain send.",
                    model="send-msg-probe",
                    channel_id=session.channel.id,
                    ctx=context,
                    web_limits=WebAccessLimits(0, 0, 0),
                    delivery_state=unknown_state,
                    tool_trace=unknown_trace,
                )
            except RuntimeError as error:
                assert "Delivery outcome is unknown" in str(error), str(error)
        assert len(wire) == 2
        assert len(receipts) == 1
        assert unknown_state.delivery_attempts == 1
        assert unknown_state.confirmed_deliveries == 0
        assert unknown_trace.events[0].effect == "unknown"
        assert all(event.effect != "confirmed" for event in unknown_trace.events)
        return {
            "native_send_msg_probe": True,
            "native_tool_pause_resumes": 3,
            "actionable_missing_tag_rejection": True,
            "pre_send_rejection_has_no_reservation": True,
            "prepared_resources": prepare_calls,
            "ordered_attributed_native_chain": True,
            "confirmed_native_receipts": len(receipts),
            "media_confirmations": confirmations,
            "unknown_outcome_not_replayed": True,
        }
    finally:
        current_plugin.reset(token)
        disposals = owner.dispose()
        if disposals:
            await asyncio.gather(*disposals)
        await dispose_delivery()
        pending = observer.dispose()
        if pending:
            await asyncio.gather(*pending)
        sdk_patch.stop()
        for resolver_patch in reversed(resolver_patches):
            resolver_patch.stop()
        await provider_wire.close()
        await account.protocol.session.close()
        for loaded in reversed(get_plugins(subplugged=True)):
            pending = loaded.dispose(is_cleanup=True)
            if pending:
                await asyncio.gather(*pending)


def main() -> int:
    if sys.argv[1:] == ["--worker"]:
        summary = asyncio.run(_worker())
    elif not sys.argv[1:]:
        with TemporaryDirectory(prefix="chtholly-send-msg-probe-") as temporary:
            summary = run_probe(Path(temporary))
    else:
        raise SystemExit("Usage: python -m scripts.probe_send_msg")
    sys.stdout.write(json.dumps(summary, ensure_ascii=True) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
