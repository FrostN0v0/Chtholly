"""Validate native adapter configuration through both public schema surfaces."""

from __future__ import annotations

import os
import sys
import json
from pathlib import Path
import subprocess

import pytest

PROBE = Path(__file__).parent / "fixtures" / "server_schema_probe.py"


def run_probe(
    tmp_path: Path, configuration: dict, server_key: str, *args: str, rich_error: bool = False
) -> subprocess.CompletedProcess[str]:
    configuration = {
        "basic": {"network": [], "log": {"level": "ERROR", "rich_error": rich_error}, "schema": False},
        **configuration,
    }
    (tmp_path / "entari.json").write_text(json.dumps(configuration), encoding="utf-8")
    environment = {
        key: value
        for key, value in os.environ.items()
        if key.upper() in {"PATH", "SYSTEMROOT", "WINDIR", "COMSPEC", "TEMP", "TMP"}
    }
    environment.update({key: str(tmp_path) for key in ("HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA")})
    return subprocess.run(
        [sys.executable, "-X", "utf8", str(PROBE), server_key, *args],
        cwd=tmp_path,
        env=environment,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=60,
        check=False,
    )


def websocket_config() -> dict:
    return {
        "$path": "@qq.websocket",
        "app_id": "isolated-app",
        "secret": "test-credential-not-for-diagnostics",
        "intent": {"c2c_group_at_messages": True},
        "api_base": "http://127.0.0.1:18/qq-api",
        "auth_base": "http://127.0.0.1:19/qq-auth",
    }


@pytest.mark.parametrize("server_key", ["server", "entari_plugin_server"])
def test_adapter_schemas_preserve_nested_validation(tmp_path: Path, server_key: str) -> None:
    configuration = {
        "plugins": {
            ".localdata": {"app_name": "adapter-schema-probe"},
            "database": {"name": str(tmp_path / "state.sqlite3")},
            server_key: {
                "host": "127.0.0.1",
                "port": 0,
                "direct_adapter": True,
                "adapters": [
                    websocket_config(),
                    {
                        "$path": "@qq.main",
                        "access": [{"app_id": "isolated-app", "app_secret": "new-secret"}],
                        "secrets": {"isolated-app": "old-secret", "other-app": "unchanged-secret"},
                    },
                ],
            },
            "entari_plugin_webui": {},
        },
        "adapters": [{"$path": "@onebot11.reverse", "path": "schema-probe"}],
    }
    result = run_probe(tmp_path, configuration, server_key)
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.parametrize(
    ("field", "value", "top_level"),
    [
        ("is_sandbox", True, False),
        ("sandbox_api_base", "https://qq-test.invalid", True),
        ("token", "obsolete-test-token", False),
        ("api_base", "", True),
        ("access", [{"app_secret": "test-credential-not-for-diagnostics"}], False),
    ],
)
def test_native_server_rejects_unsafe_qq_configuration(
    tmp_path: Path, field: str, value: object, top_level: bool
) -> None:
    adapter = {**websocket_config(), field: value}
    if field == "access":
        adapter = {"$path": "satori.adapters.qq.main:QQBotWebhookAdapter", field: value}
    server = {"port": 0, "transfer_client": True, "adapters": [websocket_config()]}
    if not top_level:
        server["adapters"].append(adapter)
    configuration = {"plugins": {"entari_plugin_server": server}, "adapters": [adapter] if top_level else []}
    result = run_probe(tmp_path, configuration, "entari_plugin_server", "rejected", rich_error=True)
    output = result.stdout + result.stderr
    assert result.returncode == 0, output
    assert "Satori 服务未启动" in output
    assert field in output
    assert "test-credential-not-for-diagnostics" not in output
    assert "obsolete-test-token" not in output


def test_native_server_preserves_explicit_online_and_webhook_secrets(tmp_path: Path) -> None:
    configuration = {
        "plugins": {
            "server": {
                "port": 0,
                "adapters": [
                    {**websocket_config(), "is_sandbox": False},
                    {"$path": "@qq.main", "secrets": {"isolated-app": "old-secret"}},
                ],
            },
        },
    }
    result = run_probe(tmp_path, configuration, "server", "legacy-online")
    assert result.returncode == 0, result.stdout + result.stderr
