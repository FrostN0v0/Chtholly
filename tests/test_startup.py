"""Regression coverage for write-free validation and portable initialization."""

from __future__ import annotations

import os
import sys
import json
from pathlib import Path

import pytest

from utils.startup.cli import main
from utils.startup.validation import initialize_directories, validate_configuration
from utils.startup.configuration import load_configuration


@pytest.fixture
def startup_root(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("ENTARI_CONFIG_FILE", raising=False)
    monkeypatch.delenv("ENTARI_CONFIG_EXTENSION", raising=False)
    monkeypatch.setattr(sys, "dont_write_bytecode", sys.dont_write_bytecode)
    for name in (
        "TIKTOKEN_CACHE_DIR",
        "CUSTOM_TIKTOKEN_CACHE_DIR",
        "DATA_GYM_CACHE_DIR",
        "LITELLM_LOCAL_MODEL_COST_MAP",
    ):
        monkeypatch.setenv(name, os.environ.get(name, ""))
        monkeypatch.delenv(name)
    from arclet.entari.config import EntariConfig

    previous = getattr(EntariConfig, "instance", None)
    inited = EntariConfig._inited
    yield tmp_path
    EntariConfig._inited = inited
    if previous is None:
        if hasattr(EntariConfig, "instance"):
            del EntariConfig.instance
    else:
        EntariConfig.instance = previous


def write_config(root: Path, plugins: dict, name: str = "entari.yml") -> Path:
    path = root / name
    path.write_text(json.dumps({"basic": {}, "plugins": plugins}), encoding="utf-8")
    return path


@pytest.mark.parametrize("version", [(3, 10, 20), (3, 11, 0), (3, 11, 15), (3, 12, 0)])
def test_startup_requires_python_311_only(monkeypatch, version):
    from utils.startup.validation import python_issues

    monkeypatch.setattr(sys, "version_info", version)
    if version[:2] == (3, 11):
        assert python_issues() == []
    else:
        assert python_issues() == ["Use Python 3.11: run uv sync --locked --python 3.11."]


def test_missing_database_parent_is_checked_without_writes_then_prepared(startup_root):
    source = write_config(startup_root, {"database": {"name": "new/nested/chtholly.db"}})
    original = source.read_bytes()

    assert main(["--check"]) == 0
    assert not (startup_root / "new").exists()
    assert main(["--prepare"]) == 0
    assert (startup_root / "new/nested").is_dir()
    assert not (startup_root / "new/nested/chtholly.db").exists()
    assert source.read_bytes() == original


def test_invalid_enabled_features_are_aggregated_before_any_writes(startup_root, capsys):
    source = write_config(
        startup_root,
        {
            "database": {"name": "must-not-exist/state.db"},
            "server": {"host": "0.0.0.0", "adapters": [{"$path": "@qq:QQBotWebsocketAdapter"}]},
            "plugin_workshop": {},
            "llm": {"models": []},
            "tts_service": {"provider": "fish-audio", "fish_api_key": ""},
        },
    )
    original = source.read_bytes()
    assert main(["--prepare"]) == 1
    error = capsys.readouterr().err
    for missing in ("webui", "password", "app_id", "secret", "loopback", "llm.models", "fish_api_key"):
        assert missing in error
    assert not (startup_root / "must-not-exist").exists()
    assert source.read_bytes() == original


def test_native_disabled_features_do_not_require_credentials(startup_root, monkeypatch):
    monkeypatch.setenv("DISABLE_STARTUP_TEST_TTS", "yes")
    write_config(
        startup_root,
        {
            "~llm": {"models": []},
            "~plugin_workshop": {},
            "tts_service": {
                "$disable": "env.DISABLE_STARTUP_TEST_TTS == 'yes'",
                "provider": "fish-audio",
                "fish_api_key": "",
            },
            "~server": {"adapters": [{"$path": "@qq:QQBotWebsocketAdapter"}]},
        },
    )
    assert main(["--check"]) == 0


def test_source_precedence_uses_native_dotenv_without_disclosing_values(startup_root, monkeypatch, capsys):
    for name in ("entari.yml", "entari.local.yml", "environment.yml", "explicit.yml"):
        write_config(startup_root, {"~llm": {"api_key": "${{ env.STARTUP_TEST_SECRET }}"}}, name)
    (startup_root / ".env").write_text(
        "ENTARI_CONFIG_FILE=environment.yml\nSTARTUP_TEST_SECRET=never-print-this-secret\n", encoding="utf-8"
    )
    assert load_configuration(Path("explicit.yml")).native.path == startup_root / "explicit.yml"
    assert load_configuration().native.path == startup_root / "environment.yml"
    monkeypatch.setenv("ENTARI_CONFIG_FILE", "")
    assert load_configuration().native.path == startup_root / "entari.local.yml"
    (startup_root / "entari.local.yml").unlink()
    assert load_configuration().native.path == startup_root / "entari.yml"
    assert main(["--check"]) == 0
    output = capsys.readouterr()
    assert "never-print-this-secret" not in output.out + output.err

    (startup_root / "invalid.yml").write_text("plugins: [never-print-this-secret", encoding="utf-8")
    assert main(["--config", "invalid.yml", "--prepare"]) == 1
    output = capsys.readouterr()
    assert "never-print-this-secret" not in output.out + output.err


def test_database_binds_preserve_existing_files_and_skip_memory(startup_root):
    existing = startup_root / "existing.db"
    existing.write_bytes(b"existing database bytes are not startup's to rewrite")
    write_config(
        startup_root,
        {
            "database": {
                "name": str(existing),
                "binds": {
                    "archive": {"name": "archives/new/archive.db"},
                    "temporary": {"name": ":memory:"},
                },
            }
        },
    )
    config = load_configuration()
    result = validate_configuration(config)
    assert not result.issues
    assert not (startup_root / "archives").exists()
    initialize_directories(result)
    assert (startup_root / "archives/new").is_dir()
    assert not (startup_root / "archives/new/archive.db").exists()
    assert existing.read_bytes() == b"existing database bytes are not startup's to rewrite"


def test_selected_model_can_inherit_an_empty_endpoint_override(startup_root):
    write_config(
        startup_root,
        {
            "llm": {
                "base_url": "http://127.0.0.1:11434/v1",
                "models": [{"name": "openai/local", "base_url": ""}],
            }
        },
    )
    assert validate_configuration(load_configuration()).issues == ()


def test_enabled_onebot_without_optional_package_is_reported(startup_root, monkeypatch):
    from importlib.metadata import PackageNotFoundError

    from utils.startup import validation

    installed_version = validation.version

    def version(name):
        if name == "satori-python-adapter-onebot11":
            raise PackageNotFoundError(name)
        return installed_version(name)

    monkeypatch.setattr(validation, "version", version)
    write_config(
        startup_root,
        {"server": {"adapters": [{"$path": "@onebot11.reverse", "access_token": "synthetic-smoke-token"}]}},
    )
    assert any("--all-extras" in issue for issue in validate_configuration(load_configuration()).issues)


@pytest.mark.parametrize("chat", [
    {"companion_daily_contacts": 0},
    {"proactive_contact": {"review": {"model": "removed-model"}}},
    {"participation": {"default_mode": "ambient", "decision_api_key": "${{ env.RETIRED_DECISIONS_KEY }}"}},
])
def test_retired_chat_configuration_gives_only_explicit_migration_diagnostic(startup_root, chat):
    source = write_config(startup_root, {
        "llm": {"base_url": "http://127.0.0.1:11434/v1", "models": [{"name": "openai/local"}]},
        "llm_chat": chat,
    })
    original = source.read_bytes()
    result = validate_configuration(load_configuration())
    assert any("scripts/migrate_llm_chat_config.py" in issue for issue in result.issues)
    assert not any("must match a configured llm model" in issue for issue in result.issues)
    assert source.read_bytes() == original


def test_nested_model_references_are_checked_against_real_catalog(startup_root):
    write_config(startup_root, {
        "llm": {
            "base_url": "http://127.0.0.1:11434/v1",
            "models": [{"name": "openai/local", "alias": "main"}],
        },
        "llm_chat": {
            "chat": {"model": "main"},
            "memory": {"extraction": {"model": "removed"}},
            "media": {"images": {"generation": {"svg_model": "official-wire-id"}}},
        },
    })
    result = validate_configuration(load_configuration())
    assert any("llm_chat.memory.extraction.model" in issue for issue in result.issues)
    assert not any("chat.model must match" in issue or "svg_model" in issue for issue in result.issues)


def test_onebot_identity_cutover_precedes_entari_and_skips_check_and_prepare(startup_root, monkeypatch):
    import sqlite3
    from contextlib import closing
    from types import SimpleNamespace

    from arclet.entari import Entari

    database = startup_root / "entari.db"
    with closing(sqlite3.connect(database)) as db, db:
        db.execute("CREATE TABLE entari_plugin_user_bind (platform TEXT, platform_id TEXT, "
                   "bind_id INTEGER, original_id INTEGER, PRIMARY KEY (platform, platform_id))")
        db.execute("INSERT INTO entari_plugin_user_bind VALUES ('onebot', '234567', 1, 1)")
    write_config(startup_root, {"database": {"name": "entari.db"}})
    before = database.read_bytes()
    assert main(["--check"]) == 0
    assert main(["--prepare"]) == 0
    assert database.read_bytes() == before

    seen = []

    def observe_framework_construction(config):
        with closing(sqlite3.connect(database)) as db:
            seen.extend(db.execute("SELECT * FROM entari_plugin_user_bind"))
        return SimpleNamespace(run=lambda: None)

    monkeypatch.setattr(Entari, "from_config", staticmethod(observe_framework_construction))
    assert main([]) == 0
    assert seen == [("qq-client", "234567", 1, 1)]


def test_check_rejects_old_onebot_privilege_and_channel_selectors_without_editing(startup_root, capsys):
    from utils.startup.onebot_identity import onebot_selector_issues

    source = startup_root / "entari.yml"
    config = {
        "basic": {"superusers": {"onebot": ["A-BEGIN-OLD-ACCOUNT"], "qq": ["official"]}},
        "plugins": {"llm": {
            "base_url": "http://127.0.0.1:11434/v1", "models": [{"name": "openai/local"}],
            "chance_of_full_chat": [{"platform": "onebot11", "channel": ["group"]}],
        }},
    }
    source.write_text(json.dumps(config), encoding="utf-8")
    original = source.read_bytes()
    assert main(["--check"]) == 1
    output = capsys.readouterr().err
    assert "basic.superusers.qq-client" in output and "llm.chance_of_full_chat" in output
    assert "A-BEGIN-OLD-ACCOUNT" not in output
    assert source.read_bytes() == original
    config["basic"]["superusers"]["qq-client"] = config["basic"]["superusers"].pop("onebot")
    config["plugins"]["llm"]["chance_of_full_chat"][0]["platform"] = "qq-client"
    source.write_text(json.dumps(config), encoding="utf-8")
    assert onebot_selector_issues(load_configuration()) == []
