from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any
from pathlib import Path
from unittest.mock import AsyncMock

import yaml
import pytest
from satori import At, Api, User, Event, Login, Quote, EventType
from starlette.requests import Request as ASGIRequest
from satori.server.model import Request
from arclet.entari.config import EntariConfig
from satori.adapters.qq.main import QQBotWebhookConfig, QQBotWebhookAdapter
from satori.adapters.qq.utils import Payload
from satori.adapters.qq.websocket import QQBotWebsocketConfig, QQBotWebsocketAdapter
from satori.adapters.qq.events.message import group_message_create

from utils.webui_config_core import ConfigValidationError, validate_config
from utils.startup.validation import validate_configuration
from utils.startup.configuration import load_configuration

TEST_ENV = {
    "QQ_APP_ID": "offline-qq-app",
    "QQ_APP_SECRET": "test-credential-not-for-diagnostics",
    "QQ_API_BASE": "http://127.0.0.1:18/qq-api",
    "QQ_AUTH_BASE": "http://127.0.0.1:19/qq-auth",
}


def server_document(adapter: dict[str, Any], *, top_level: bool = False, server_key: str = "server") -> dict:
    document: dict[str, Any] = {
        "basic": {"network": [], "log": {"level": "ERROR", "rich_error": False}, "schema": False},
        "plugins": {server_key: {"adapters": [] if top_level else [adapter]}},
    }
    if top_level:
        document["adapters"] = [adapter]
    return document


def startup_issues(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, document: dict) -> tuple[str, ...]:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(EntariConfig, "_inited", False)
    monkeypatch.setattr(EntariConfig, "instance", None, raising=False)
    for key, value in TEST_ENV.items():
        monkeypatch.setenv(key, value)
    path = tmp_path / "entari.json"
    path.write_text(json.dumps(document), encoding="utf-8")
    return validate_configuration(load_configuration(path)).issues


def websocket_config() -> dict[str, Any]:
    return {
        "$path": "@.qq:QQBotWebsocketAdapter",
        "app_id": "${{ env.QQ_APP_ID }}",
        "secret": "${{ env.QQ_APP_SECRET }}",
    }


def test_qq_example_requires_explicit_nonempty_endpoints(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = Path(__file__).resolve().parents[1]
    config = yaml.safe_load((root / "entari.full.example.yml").read_text(encoding="utf-8"))
    adapter = next(item for item in config["plugins"]["server"]["adapters"] if item.get("$path") == "@qq.websocket")
    assert adapter["intent"]["c2c_group_at_messages"] is True
    assert not {"is_sandbox", "sandbox_api_base", "token", "c2c_group_at_messages"} & adapter.keys()
    document = server_document(adapter)
    assert validate_config(document, TEST_ENV) is document
    assert not startup_issues(tmp_path, monkeypatch, document)
    with pytest.raises(ConfigValidationError) as exc:
        validate_config(document, {**TEST_ENV, "QQ_API_BASE": ""})
    assert exc.value.path.endswith(".api_base")


@pytest.mark.parametrize(
    ("field", "value", "top_level"),
    [
        ("is_sandbox", True, False),
        ("is_sandbox", "false", True),
        ("sandbox_api_base", "https://old-test-host.invalid", True),
        ("token", "${{ env.REMOVED_QQ_TOKEN }}", False),
    ],
)
def test_qq_obsolete_fields_block_startup_and_webui_without_values(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, field: str, value: object, top_level: bool
) -> None:
    document = server_document(
        {**websocket_config(), field: value}, top_level=top_level, server_key="entari_plugin_server"
    )
    issues = "\n".join(startup_issues(tmp_path, monkeypatch, document))
    assert field in issues
    assert TEST_ENV["QQ_APP_SECRET"] not in issues
    with pytest.raises(ConfigValidationError) as exc:
        validate_config({"entari": document}, TEST_ENV)
    assert exc.value.path == f"config.{'adapters' if top_level else 'plugins.entari_plugin_server.adapters'}[0].{field}"
    assert "REMOVED_QQ_TOKEN" not in str(exc.value)
    if field != "token":
        assert "请勿直接切换到正式环境" in str(exc.value)


def test_disabled_qq_server_does_not_require_migrating_its_sandbox(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    document = server_document({**websocket_config(), "is_sandbox": True}, server_key="~server")
    assert validate_config(document, TEST_ENV) is document
    assert not startup_issues(tmp_path, monkeypatch, document)


def test_webui_accepts_old_online_webhook_secrets_without_allowing_literal_credentials() -> None:
    adapter = {"$path": "@qq.main", "is_sandbox": False, "secrets": {"test-app": "${{ env.QQ_APP_SECRET }}"}}
    document = server_document(adapter)
    assert validate_config(document, TEST_ENV) is document
    adapter.pop("secrets")
    adapter["access"] = [{"app_id": "test-app", "app_secret": "${{ env.QQ_APP_SECRET }}"}]
    assert validate_config(document, TEST_ENV) is document
    adapter["access"][0]["app_secret"] = TEST_ENV["QQ_APP_SECRET"]
    with pytest.raises(ConfigValidationError) as exc:
        validate_config(document, TEST_ENV)
    assert exc.value.code == "literal_secret"
    assert TEST_ENV["QQ_APP_SECRET"] not in str(exc.value)


@pytest.mark.asyncio
async def test_group_message_and_quote_decode_without_printing_raw_event(capsys: pytest.CaptureFixture[str]) -> None:
    login = Login(platform="qq", user=User("offline-bot"))
    network = SimpleNamespace(bot_id_mapping={login.id: "offline-app"})
    raw = {
        "group_openid": "offline-group",
        "author": {"member_openid": "offline-member"},
        "timestamp": "2026-09-01T08:00:00+00:00",
        "content": " private group message",
    }
    plain = await group_message_create(
        login, None, network, Payload(0, {**raw, "id": "offline-msg"}, t="GROUP_AT_MESSAGE_CREATE")
    )
    assert plain.type == EventType.MESSAGE_CREATED
    assert plain.user.id == "offline-member"
    assert plain.referrer["msg_scene"] == {}
    assert isinstance(plain.message.message[0], At)
    reply = {
        **raw,
        "id": "offline-reply",
        "message_type": 103,
        "message_scene": {"ext": ["msg_idx=offline-reply-index"]},
        "msg_elements": [{
            "msg_idx": "offline-target-index",
            "author": {"member_openid": "offline-author"},
            "content": "private original message",
        }],
    }
    replied = await group_message_create(login, None, network, Payload(0, reply, t="GROUP_MESSAGE_CREATE"))
    quote = replied.message.message[0]
    assert isinstance(quote, Quote)
    assert quote.id == "offline-target-index"
    assert "private original message" in str(quote)
    assert "offline-author" in str(quote)
    assert not capsys.readouterr().out


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("api", "expected"),
    [
        (Api.GUILD_MEMBER_KICK, ("delete", "guilds/guild/members/test-user")),
        (Api.GUILD_MEMBER_MUTE, ("patch", "guilds/guild/members/test-user/mute")),
    ],
)
async def test_qqguild_moderation_never_falls_through_to_group_api(api: Api, expected: tuple[str, str]) -> None:
    adapter = QQBotWebsocketAdapter(QQBotWebsocketConfig("offline-app", "offline-secret"))
    call_api = AsyncMock(return_value={})
    adapter.call_api = call_api
    request = Request(
        ASGIRequest({"type": "http"}), api.value, {"guild_id": "guild_channel", "user_id": "test-user"},
        "qqguild", "offline-bot",
    )
    await adapter.routes[api.value](request)
    call_api.assert_awaited_once()
    assert call_api.await_args.args[:2] == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("webhook", [False, True])
async def test_qq_publishes_stable_login_serials(webhook: bool) -> None:
    published: list[tuple[EventType, str]] = []

    async def post(event: Event) -> None:
        published.append((event.type, event.login.identifier))

    if webhook:
        adapter = QQBotWebhookAdapter(QQBotWebhookConfig(secrets={"app-1": "secret-1", "app-2": "secret-2"}))
        adapter.server = SimpleNamespace(post=post)
        for app_id in ("app-1", "app-2"):
            adapter.networks[app_id] = SimpleNamespace(call_api=AsyncMock(return_value={"id": app_id}))
            await adapter.refresh_login(app_id)
    else:
        adapter = QQBotWebsocketAdapter(QQBotWebsocketConfig("app-1", "secret-1"))
        adapter.server = SimpleNamespace(post=post)
        await adapter.refresh_login({"id": "app-1"})

    logins = await adapter.get_logins()
    assert [login.sn for login in logins] == list(range(4 if webhook else 2))
    assert published == [(EventType.LOGIN_ADDED, login.identifier) for login in logins]
    if webhook:
        await adapter.refresh_login("app-1")
    else:
        await adapter.refresh_login({"id": "app-1"})
    assert published[-2:] == [(EventType.LOGIN_UPDATED, login.identifier) for login in logins[:2]]
