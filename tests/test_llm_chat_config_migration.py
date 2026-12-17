"""One-time llm_chat configuration migration, native sources and conservative rollback."""

from pathlib import Path
import sys

import pytest
from arclet.entari.config import EntariConfig, config_model_validate
from ruamel.yaml import YAML

from plugins.llm_chat.config import LLMChatConfig
from scripts.migrate_llm_chat_config import (
    MigrationError,
    apply_migration,
    main,
    migrate_plugin_nodes,
    prepare_migration,
    restore_migration,
)
from utils.llm_chat_config_migration import legacy_config_diagnostic, legacy_llm_chat_keys
from utils.webui_config_core.file_set import ConfigSetConflict, ConfigSetError, capture_config_set


def root_config(tmp_path: Path, plugin: str, *, extra: str = "") -> Path:
    root = tmp_path / "entari.yml"
    root.write_text("plugins:\n  llm_chat:\n" + plugin + extra, encoding="utf-8")
    return root


def test_migration_moves_existing_nodes_preserving_values_comments_order_and_templates(tmp_path):
    root = root_config(
        tmp_path,
        "    $filter: channel.type is public\n"
        "    $future_native_metadata: [keep]\n"
        "    companion_daily_contacts: 0  # retired contact budget\n"
        "    companion_model: null\n"
        "    companion_decision_api_key: '${{ env.MISSING_DECISIONS_KEY }}'\n"
        "    allowed_commands: []\n"
        "    image_generation_svg_model: null\n"
        "    memory_embedding_api_key: '${{ env.EMBEDDING_KEY }}'  # keep reference\n"
        "    image_describe_prompt: |\n"
        "      first line\n"
        "      second line\n"
        "    merged_forward_max_described_images: 0  # explicit zero\n",
    )
    original = root.read_bytes()
    plan = prepare_migration(root, env={"EMBEDDING_KEY": "fixture"})
    assert root.read_bytes() == original  # default planning never writes
    plugin = plan.candidate.effective["plugins"]["llm_chat"]
    assert list(plugin) == ["$filter", "$future_native_metadata", "media", "memory", "context"]
    assert plugin["media"]["images"]["generation"] == {"svg_model": None}
    assert plugin["media"]["images"]["understanding"]["describe_prompt"] == "first line\nsecond line\n"
    assert plugin["context"] == {"forward": {"max_images": 0}}
    assert "chat" not in plugin and "participation" not in plugin  # no default inflation
    rendered = plan.candidate.files[plan.before.root].content
    assert b"# explicit zero" in rendered and b"# keep reference" in rendered
    assert b"retired contact budget" not in rendered and b"MISSING_DECISIONS_KEY" not in rendered
    assert b"'${{ env.EMBEDDING_KEY }}'" in rendered
    assert b"describe_prompt: |" in rendered


@pytest.mark.parametrize(
    "values",
    [
        "    model: null\n    chat: {}\n",
        "    invented_model: null\n",
        "    merged_forward_max_images: 12\n    merged_forward_max_described_images: 3\n",
        "    media:\n      images:\n        generation:\n          invented_field: true\n",
        "    participation: {default_mode: ambient, decision_timeot: 5}\n",
        "    proactive_contact: {review: {invented_field: true}}\n",
    ],
)
def test_ambiguous_and_unknown_keys_refuse_before_any_write(tmp_path, values):
    root = root_config(tmp_path, values)
    original = root.read_bytes()
    with pytest.raises(ValueError):
        prepare_migration(root, env={})
    assert root.read_bytes() == original
    assert not list(tmp_path.glob("*.pre-llm-chat-*"))


def test_node_migration_detects_forward_alias_conflict_without_partial_mutation():
    body = YAML().load("model: null\nmerged_forward_max_images: 0\nmerged_forward_max_described_images: 0\n")
    with pytest.raises(MigrationError):
        migrate_plugin_nodes(body)
    assert list(body) == ["model", "merged_forward_max_images", "merged_forward_max_described_images"]


def test_nested_configuration_is_byte_identical_and_does_not_create_backup(tmp_path):
    root = root_config(tmp_path, "    chat: {model: null}\n    tools: {mermaid_enabled: false}\n")
    original = root.read_bytes()
    plan = prepare_migration(root, env={})
    assert not plan.changed
    assert apply_migration(plan, tmp_path / "unused-backup") is None
    assert root.read_bytes() == original
    assert not (tmp_path / "unused-backup").exists()


def test_migration_removes_old_tool_limits_and_preserves_search_and_pacing(tmp_path):
    root = root_config(tmp_path, (
        "    tools: {allowed_commands: [echo], mermaid_enabled: true}\n"
        "    qq: {enabled: true, companion_groups: [12345], allow_recall: true}\n"
        "    context: {channel: {message_max_images: 12, enabled: true}}\n"
        "    content: {file_max_calls: 4, files_enabled: true, x: {max_calls: 4}}\n"
        "    delivery: {max_text_messages_per_generation: 5, default_interval_seconds: 1.2}\n"
        "    web: {search_max_calls_per_generation: 3}\n"
    ))
    plan = prepare_migration(root, env={})
    assert plan.candidate.effective["plugins"]["llm_chat"] == {
        "tools": {"mermaid_enabled": True},
        "qq": {"enabled": True, "allow_recall": True},
        "context": {"channel": {"enabled": True}},
        "content": {"files_enabled": True, "x": {}},
        "delivery": {"default_interval_seconds": 1.2},
        "web": {"search_max_calls_per_generation": 3},
    }


def test_external_only_migration_keeps_root_and_unrelated_plugin_raw_bytes(tmp_path):
    root = tmp_path / "entari.yml"
    root.write_bytes(b"# main must not change\nplugins:\n  $files: [llm_chat.yml, llm.yml]\n")
    chat = tmp_path / "llm_chat.yml"
    chat.write_bytes(b"# plugin body, not root\r\nparticipation: {default_mode: ambient}\r\nproactive_contact: {daily_limit: 0}\r\n")
    llm = tmp_path / "llm.yml"
    llm.write_bytes(b"# preserve provider extras exactly\nextra: {request_params: {custom: []}}\n")
    root_bytes, llm_bytes = root.read_bytes(), llm.read_bytes()
    old = capture_config_set(root)
    plan = prepare_migration(root, env={})
    assert plan.changed and plan.candidate.digest != old.digest
    backup = tmp_path / "backup"
    apply_migration(plan, backup)
    assert root.read_bytes() == root_bytes and llm.read_bytes() == llm_bytes
    migrated = chat.read_bytes()
    assert b"default_mode: ambient" in migrated and b"\r\n" in migrated
    assert b"proactive_contact" not in migrated
    assert not prepare_migration(root, env={}).changed
    assert restore_migration(root, backup)  # restore also defaults to dry-run
    assert chat.read_bytes() == migrated
    assert restore_migration(root, backup, apply=True)
    assert chat.read_bytes() == old.files[chat.resolve()].content
    assert not restore_migration(root, backup, apply=True)


def test_apply_uses_whole_set_cas_even_when_only_other_external_source_changes(tmp_path):
    root = root_config(tmp_path, "    model: null\n", extra="  $files: [llm.yml]\n")
    other = tmp_path / "llm.yml"
    other.write_bytes(b"extra: {}\n")
    before_root = root.read_bytes()
    plan = prepare_migration(root, env={})
    other.write_bytes(b"extra: {changed_elsewhere: true}\n")
    with pytest.raises(ConfigSetConflict):
        apply_migration(plan, tmp_path / "backup")
    assert root.read_bytes() == before_root
    assert other.read_bytes() == b"extra: {changed_elsewhere: true}\n"


def test_explicit_externalization_is_native_one_stem_one_plugin_and_restores_whole_set(tmp_path):
    (tmp_path / "config").mkdir()
    root = root_config(
        tmp_path, "    $filter: channel.type is public\n    model: null\n    companion_daily_contacts: 0\n",
        extra="  llm:\n    extra: {request_params: {opaque_provider_option: [1, 2]}}\n  tts_service: {}\n",
    )
    original = root.read_bytes()
    requested = {"llm_chat": Path("config/llm_chat.yml"), "llm": Path("config/llm.yml")}
    plan = prepare_migration(root, externalize=requested, env={})
    assert not (tmp_path / "config/llm_chat.yml").exists()
    backup = tmp_path / "backup"
    apply_migration(plan, backup)
    source = YAML().load(root.read_text(encoding="utf-8"))
    assert "llm_chat" not in source["plugins"] and "llm" not in source["plugins"]
    assert source["plugins"]["$files"] == ["config/llm_chat.yml", "config/llm.yml"]
    chat = YAML().load((tmp_path / "config/llm_chat.yml").read_text(encoding="utf-8"))
    assert chat == {"$filter": "channel.type is public", "chat": {"model": None}}
    assert "plugins" not in chat  # external source is the plugin body only
    llm = YAML().load((tmp_path / "config/llm.yml").read_text(encoding="utf-8"))
    assert llm["extra"]["request_params"]["opaque_provider_option"] == [1, 2]
    assert not prepare_migration(root, externalize=requested, env={}).changed
    assert restore_migration(root, backup, apply=True)
    assert root.read_bytes() == original
    assert not (tmp_path / "config/llm_chat.yml").exists()
    assert not (tmp_path / "config/llm.yml").exists()


@pytest.mark.parametrize("prefix, metadata", [("?", "$optional"), ("~", "$disable")])
def test_native_plugin_prefix_semantics_survive_externalization(tmp_path, prefix, metadata):
    root = tmp_path / "entari.yml"
    root.write_text(f"plugins:\n  {prefix}llm_chat:\n    model: null\n", encoding="utf-8")
    plan = prepare_migration(root, externalize={"llm_chat": Path("llm_chat.yml")}, env={})
    plugin = plan.candidate.effective["plugins"]["llm_chat"]
    assert plugin[metadata] is True
    assert plugin["chat"]["model"] is None


@pytest.mark.parametrize("target", ["wrong_stem.yml", "../llm_chat.yml", "missing/llm_chat.yml"])
def test_externalization_rejects_invalid_targets_without_writing(tmp_path, target):
    root = root_config(tmp_path, "    model: null\n")
    original = root.read_bytes()
    with pytest.raises((MigrationError, ConfigSetError)):
        prepare_migration(root, externalize={"llm_chat": Path(target)}, env={})
    assert root.read_bytes() == original


def test_externalization_never_overwrites_existing_unmanaged_file(tmp_path):
    root = root_config(tmp_path, "    model: null\n")
    target = tmp_path / "llm_chat.yml"
    target.write_bytes(b"third_party: keep\n")
    with pytest.raises(MigrationError):
        prepare_migration(root, externalize={"llm_chat": Path("llm_chat.yml")}, env={})
    assert target.read_bytes() == b"third_party: keep\n"


def test_duplicate_external_stems_refuse_before_migration(tmp_path):
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    root = tmp_path / "entari.yml"
    root.write_bytes(b"plugins:\n  $files: [a/llm_chat.yml, b/llm_chat.yml]\n")
    (tmp_path / "a/llm_chat.yml").write_bytes(b"model: null\n")
    (tmp_path / "b/llm_chat.yml").write_bytes(b"model: null\n")
    with pytest.raises(ConfigSetError):
        prepare_migration(root, env={})
    assert (tmp_path / "a/llm_chat.yml").read_bytes() == b"model: null\n"


def test_restore_preserves_third_party_updates(tmp_path):
    root = root_config(tmp_path, "    model: null\n")
    backup = tmp_path / "backup"
    apply_migration(prepare_migration(root, env={}), backup)
    root.write_bytes(root.read_bytes() + b"# third party change\n")
    modified = root.read_bytes()
    with pytest.raises(ConfigSetConflict):
        restore_migration(root, backup, apply=True)
    assert root.read_bytes() == modified


def test_restore_rejects_a_different_root_with_identical_content(tmp_path, monkeypatch):
    monkeypatch.delenv("CHTHOLLY_CONFIG_SET_STATE_DIR", raising=False)
    root = root_config(tmp_path, "    model: null\n")
    backup = tmp_path / "backup"
    apply_migration(prepare_migration(root, env={}), backup)
    migrated = root.read_bytes()
    other = tmp_path / "other.yml"
    other.write_bytes(migrated)
    with pytest.raises(MigrationError, match="Backup belongs to a different root configuration"):
        restore_migration(other, backup, apply=True)
    assert root.read_bytes() == other.read_bytes() == migrated
    assert not (tmp_path / ".other.yml.config-set-state").exists()


@pytest.mark.skipif(sys.platform != "win32", reason="Windows 8.3 path aliases")
def test_restore_accepts_the_same_windows_short_path_as_apply(tmp_path, monkeypatch):
    monkeypatch.delenv("CHTHOLLY_CONFIG_SET_STATE_DIR", raising=False)
    from ctypes import create_unicode_buffer, windll

    directory = tmp_path / "migration-with-a-long-folder-name"
    directory.mkdir()
    root = root_config(directory, "    model: null\n")
    buffer = create_unicode_buffer(32768)
    length = windll.kernel32.GetShortPathNameW(str(root), buffer, len(buffer))
    if not 0 < length < len(buffer) or Path(buffer.value) == root.resolve():
        pytest.skip("8.3 path aliases are unavailable on this volume")
    alias = Path(buffer.value)
    original = root.read_bytes()
    backup = tmp_path / "backup"
    apply_migration(prepare_migration(alias, env={}), backup)
    assert root.read_bytes() != original
    assert restore_migration(alias, backup, apply=True)
    assert root.read_bytes() == original


def test_default_cli_is_dry_run_and_diagnostics_point_to_single_entry(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    root = root_config(tmp_path, "    image_generation_svg_model: null\n")
    original = root.read_bytes()
    assert main([str(root)]) == 0
    assert capsys.readouterr().out == "migration required\n"
    assert root.read_bytes() == original
    assert {entry.name for entry in tmp_path.iterdir()} == {root.name}
    keys = {"image_generation_svg_model": None, "$optional": True}
    assert legacy_llm_chat_keys(keys) == ("image_generation_svg_model",)
    diagnostic = legacy_config_diagnostic(keys)
    assert diagnostic and "migrate_llm_chat_config.py" in diagnostic
    assert legacy_config_diagnostic({"media": {}}) is None


@pytest.mark.parametrize("retired_secret", ["${{ env.OLD_DECISIONS_KEY }}", "synthetic-retired-literal"])
def test_grouped_cli_reads_native_dotenv_and_migrates_without_decisions_credentials(
    tmp_path, monkeypatch, capsys, retired_secret,
):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("ENTARI_CONFIG_EXTENSION", raising=False)
    monkeypatch.delenv("MIGRATION_KEEP_KEY", raising=False)
    monkeypatch.delenv("OLD_DECISIONS_KEY", raising=False)
    dot_env = b"MIGRATION_KEEP_KEY=synthetic-active-key\n"
    (tmp_path / ".env").write_bytes(dot_env)
    root = root_config(
        tmp_path,
        "    chat: {model: main, questions: {expiry_hours: 720}}\n"
        "    memory:\n"
        "      embedding: {api_key: '${{ env.MIGRATION_KEEP_KEY }}'}\n"
        "    participation:\n"
        "      default_mode: 'ambient'  # operator mode\n"
        f"      decision_api_key: '{retired_secret}'\n"
        "      speaking_threshold: 88.5\n"
        "      decision_timeout: 9\n"
        "    proactive_contact:\n"
        "      daily_limit: 96\n"
        "      review: {model: retired-model, interval_minutes: 20}\n",
        extra="  llm: {models: [{name: local-model, alias: main}]}\n",
    )
    original = root.read_bytes()
    backup = tmp_path / "saved-config"
    assert main([str(root)]) == 0
    assert capsys.readouterr().out == "migration required\n"
    assert root.read_bytes() == original and not backup.exists()
    assert main([str(root), "--apply", "--backup-dir", str(backup)]) == 0
    output = capsys.readouterr()
    assert output.err == "" and output.out.endswith("\nmigrated\n")
    assert "synthetic" not in output.out and "OLD_DECISIONS_KEY" not in output.out
    migrated = root.read_bytes()
    assert b"proactive_contact" not in migrated and b"decision_api_key" not in migrated
    assert b"# operator mode" in migrated and b"'${{ env.MIGRATION_KEEP_KEY }}'" in migrated
    native = EntariConfig.load(root, detach=True)
    chat = config_model_validate(LLMChatConfig, native.plugin["llm_chat"])
    assert chat.participation.default_mode == "ambient"
    assert chat.chat.model == "main" and chat.chat.questions.expiry_hours == 720
    assert chat.memory.embedding.api_key == "synthetic-active-key"
    assert main([str(root)]) == 0
    assert capsys.readouterr().out == "unchanged\n"
    assert main([str(root), "--restore", str(backup), "--apply"]) == 0
    assert capsys.readouterr().out == "restored\n"
    assert root.read_bytes() == original and (tmp_path / ".env").read_bytes() == dot_env


def test_migration_refuses_retained_literal_credentials_without_exposing_them(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    root = root_config(
        tmp_path,
        "    participation: {default_mode: ambient}\n"
        "    memory: {embedding: {api_key: synthetic-active-literal}}\n",
    )
    original = root.read_bytes()
    assert main([str(root)]) == 1
    output = capsys.readouterr()
    assert "Literal credentials cannot be saved" in output.err
    assert "synthetic-active-literal" not in output.err and output.out == ""
    assert root.read_bytes() == original


@pytest.mark.parametrize("mode", ["directed", "followup", "ambient"])
def test_participation_mode_template_is_preserved(tmp_path, mode):
    root = root_config(tmp_path, "    participation: {default_mode: '${{ env.OLD_MODE }}'}\n")
    plan = prepare_migration(root, env={"OLD_MODE": mode})
    assert plan.candidate.effective["plugins"]["llm_chat"]["participation"]["default_mode"] == "${{ env.OLD_MODE }}"
    assert not plan.changed


def test_json_wrapped_root_retains_native_metadata_and_explicit_values(tmp_path):
    import json

    root = tmp_path / "entari.json"
    root.write_text(
        '{"entari":{"plugins":{"plugins.llm_chat":{"$optional":true,"model":null,"allowed_commands":[]}}}}',
        encoding="utf-8",
    )
    plan = prepare_migration(root, env={})
    candidate = json.loads(plan.candidate.files[root.resolve()].content)
    assert candidate == {
        "entari": {"plugins": {"plugins.llm_chat": {
            "$optional": True, "chat": {"model": None},
        }}},
    }
    assert not plan.candidate.files[root.resolve()].content.endswith(b"\n")


@pytest.mark.parametrize("source_entry", ["config", "${{ env.CONFIG_DIR }}"])
def test_native_directory_externalization_uses_existing_direct_member_entry(tmp_path, monkeypatch, source_entry):
    monkeypatch.setenv("CONFIG_DIR", "config")
    directory = tmp_path / "config"
    directory.mkdir()
    (directory / "llm.yml").write_bytes(b"extra: {}\n")
    nested = directory / "not-loaded"
    nested.mkdir()
    (nested / "llm_chat.yml").write_bytes(b"unknown_and_not_loaded: true\n")
    root = root_config(tmp_path, "    model: null\n", extra=f"  $files: ['{source_entry}']\n")
    plan = prepare_migration(
        root, externalize={"llm_chat": Path("config/llm_chat.yml")}, env={"CONFIG_DIR": "config"},
    )
    document = YAML().load(plan.candidate.files[root.resolve()].content)
    assert document["plugins"]["$files"] == [source_entry]
    assert nested / "llm_chat.yml" not in plan.candidate.files
    assert plan.candidate.plugin_sources["llm_chat"] == directory / "llm_chat.yml"


def test_configuration_without_chat_plugin_is_unchanged(tmp_path):
    root = tmp_path / "entari.yml"
    root.write_bytes(b"basic: {}\n")
    plan = prepare_migration(root, env={})
    assert not plan.changed
    assert root.read_bytes() == b"basic: {}\n"
