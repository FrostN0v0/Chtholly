"""Byte/source transactions only; configuration value validation belongs callers."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import threading

import pytest

from utils.webui_config_core import file_set as sets


def _sources(tmp_path: Path, *, directory: bool = False) -> tuple[Path, Path]:
    root = tmp_path / "entari.yml"
    folder = tmp_path / "config"
    folder.mkdir()
    external = folder / "llm_chat.yml"
    external.write_bytes(b"# plugin comment\nchat:\n  model: null\n  request_timeout: 0\n")
    entry = "config" if directory else "config/llm_chat.yml"
    root.write_bytes((f"# root comment\nbasic: {{}}\nplugins:\n  $files: [{entry}]\n  llm:\n"
                      "    api_key: '${{ env.TEST_KEY }}'\n").encode())
    return root, external


def _candidate(before: sets.ConfigSetSnapshot, external: Path) -> sets.ConfigSetSnapshot:
    return sets.prepare_config_set(before, {
        external: before.files[external].content.replace(b"model: null", b"model: example"),
        before.root: before.files[before.root].content.replace(b"basic: {}", b"basic: {log_level: INFO}"),
    })


def test_native_sources_keep_raw_templates_and_external_body(tmp_path: Path) -> None:
    root, external = _sources(tmp_path, directory=True)
    (external.parent / "llm_chat.schema.json").write_text("{}")
    ignored = external.parent / "nested"
    ignored.mkdir()
    (ignored / "not_loaded.yml").write_text("{}")
    snapshot = sets.capture_config_set(root)
    assert snapshot.files[root].content.startswith(b"# root comment")
    assert snapshot.plugin_sources == {"llm": root, "llm_chat": external}
    assert snapshot.effective["plugins"]["llm"]["api_key"] == "${{ env.TEST_KEY }}"
    assert snapshot.effective["plugins"]["llm_chat"]["chat"]["request_timeout"] == 0
    assert snapshot.directories == {external.parent: (external.name,)}
    assert snapshot.hash_scope == sets.HASH_SCOPE


def test_external_bytes_and_native_members_invalidate_digest(tmp_path: Path) -> None:
    root, external = _sources(tmp_path, directory=True)
    before = sets.capture_config_set(root)
    root_bytes = root.read_bytes()
    external.write_bytes(external.read_bytes() + b"# external edit\n")
    edited = sets.capture_config_set(root)
    assert edited.digest != before.digest
    assert root.read_bytes() == root_bytes
    (external.parent / "speech.yml").write_text("enabled: false\n")
    assert sets.capture_config_set(root).digest != edited.digest
    (external.parent / "ignored.schema.json").write_text("{}")
    current = sets.capture_config_set(root)
    assert current.directories[external.parent] == ("llm_chat.yml", "speech.yml")


@pytest.mark.parametrize("entries", ["[config/llm_chat.yml, config/llm_chat.yml]", "[missing.yml]"])
def test_missing_or_repeated_native_sources_fail(tmp_path: Path, entries: str) -> None:
    root, _ = _sources(tmp_path)
    root.write_text(f"plugins:\n  $files: {entries}\n")
    with pytest.raises(sets.ConfigSetError):
        sets.capture_config_set(root)


def test_inline_and_external_stem_is_ambiguous(tmp_path: Path) -> None:
    root, _ = _sources(tmp_path)
    with root.open("a") as stream:
        stream.write("  llm_chat: {}\n")
    with pytest.raises(sets.ConfigSetError, match="ambiguous"):
        sets.capture_config_set(root)


def test_directories_cannot_duplicate_plugin_stems(tmp_path: Path) -> None:
    root, external = _sources(tmp_path, directory=True)
    (external.parent / "llm_chat.json").write_text("{}")
    with pytest.raises(sets.ConfigSetError, match="ambiguous"):
        sets.capture_config_set(root)


def test_policy_rejects_external_before_read(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root, external = _sources(tmp_path)
    read = sets._read_file
    observed = []

    def observe(path, policy):
        observed.append(path)
        return read(path, policy)

    monkeypatch.setattr(sets, "_read_file", observe)
    with pytest.raises(sets.ConfigSetError) as error:
        sets.capture_config_set(root, policy=sets.SourcePolicy(frozenset({root})))
    assert error.value.code == "unauthorized_source"
    assert external not in observed


def test_policy_rejects_unmanaged_directory_member_before_read(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root, external = _sources(tmp_path, directory=True)
    unauthorized = external.parent / "private.yml"
    unauthorized.write_text("secret: never read\n")
    policy = sets.SourcePolicy(frozenset({root, external}), frozenset({external.parent}))
    read = sets._read_file
    observed = []

    def observe(path, active_policy):
        observed.append(path)
        return read(path, active_policy)

    monkeypatch.setattr(sets, "_read_file", observe)
    with pytest.raises(sets.ConfigSetError) as error:
        sets.capture_config_set(root, policy=policy)
    assert error.value.code == "unauthorized_source"
    assert unauthorized not in observed


def test_linked_sources_are_not_followed(tmp_path: Path) -> None:
    root, external = _sources(tmp_path)
    target = tmp_path / "elsewhere.yml"
    target.write_text("enabled: false\n")
    external.unlink()
    try:
        external.symlink_to(target)
    except OSError:
        pytest.skip("Creating symlinks requires an OS permission unavailable here")
    with pytest.raises(sets.ConfigSetError) as error:
        sets.capture_config_set(root)
    assert error.value.code == "linked_source"


def test_commit_preserves_inode_owner_mode_comments_and_zero(tmp_path: Path) -> None:
    root, external = _sources(tmp_path)
    before = sets.capture_config_set(root)
    candidate = _candidate(before, external)
    committed = sets.commit_config_set(before, candidate)
    assert committed.digest == candidate.digest
    assert external.read_bytes().startswith(b"# plugin comment")
    assert b"request_timeout: 0" in external.read_bytes()
    assert b"${{ env.TEST_KEY }}" in root.read_bytes()
    for path, source in before.files.items():
        assert committed.files[path].metadata.identity() == source.metadata.identity()
    assert not (committed.state_dir / "intent.json").exists()


def test_stale_byte_and_inode_snapshots_do_not_write(tmp_path: Path) -> None:
    root, external = _sources(tmp_path)
    before = sets.capture_config_set(root)
    candidate = _candidate(before, external)
    replacement = tmp_path / "replacement.yml"
    replacement.write_bytes(external.read_bytes())
    replacement.replace(external)
    with pytest.raises(sets.ConfigSetConflict):
        sets.commit_config_set(before, candidate)
    assert root.read_bytes() == before.files[root].content
    current = sets.capture_config_set(root)
    external.write_bytes(b"third_party: true\n")
    with pytest.raises(sets.ConfigSetConflict):
        sets.commit_config_set(current, _candidate(current, external))
    assert external.read_bytes() == b"third_party: true\n"


def test_directory_addition_conflicts_before_any_writes(tmp_path: Path) -> None:
    root, external = _sources(tmp_path, directory=True)
    before = sets.capture_config_set(root)
    candidate = _candidate(before, external)
    (external.parent / "speech.yml").write_text("enabled: false\n")
    with pytest.raises(sets.ConfigSetConflict):
        sets.commit_config_set(before, candidate)
    assert root.read_bytes() == before.files[root].content
    assert external.read_bytes() == before.files[external].content


def test_failed_later_write_restores_whole_set(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root, external = _sources(tmp_path)
    before = sets.capture_config_set(root)
    original = sets._write_inplace
    calls = 0

    def fail_second(*args):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise OSError("injected second write failure")
        return original(*args)

    monkeypatch.setattr(sets, "_write_inplace", fail_second)
    with pytest.raises(OSError, match="injected"):
        sets.commit_config_set(before, _candidate(before, external))
    restored = sets.capture_config_set(root)
    assert restored.digest == before.digest
    for path, source in before.files.items():
        assert restored.files[path].metadata.identity() == source.metadata.identity()


def test_restart_recovers_interrupted_set_under_same_custom_state(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root, external = _sources(tmp_path)
    state = tmp_path / "separate-state"
    before = sets.capture_config_set(root, state_dir=state)
    original = sets._write_inplace

    def crash_after_first(*args):
        original(*args)
        raise KeyboardInterrupt()

    with monkeypatch.context() as patch:
        patch.setattr(sets, "_write_inplace", crash_after_first)
        with pytest.raises(KeyboardInterrupt):
            sets.commit_config_set(before, _candidate(before, external))
    with pytest.raises(sets.ConfigSetRecoveryError):
        sets.capture_config_set(root, state_dir=state)
    assert sets.recover_config_set(root, state_dir=state)
    assert sets.capture_config_set(root, state_dir=state).digest == before.digest
    assert not sets.recover_config_set(root, state_dir=state)


def test_completed_after_set_is_accepted_after_interruption(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root, external = _sources(tmp_path)
    before = sets.capture_config_set(root)
    candidate = _candidate(before, external)
    original = sets._write_inplace
    calls = 0

    def crash_after_last(*args):
        nonlocal calls
        result = original(*args)
        calls += 1
        if calls == 2:
            raise KeyboardInterrupt()
        return result

    with monkeypatch.context() as patch:
        patch.setattr(sets, "_write_inplace", crash_after_last)
        with pytest.raises(KeyboardInterrupt):
            sets.commit_config_set(before, candidate)
    assert sets.recover_config_set(root)
    assert sets.capture_config_set(root).digest == candidate.digest


def test_torn_or_third_party_bytes_are_preserved_and_fence_startup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root, external = _sources(tmp_path)
    before = sets.capture_config_set(root)

    def torn_write(path, *_args):
        path.write_bytes(b"incomplete bytes")
        raise KeyboardInterrupt()

    with monkeypatch.context() as patch:
        patch.setattr(sets, "_write_inplace", torn_write)
        with pytest.raises(KeyboardInterrupt):
            sets.commit_config_set(before, _candidate(before, external))
    with pytest.raises(sets.ConfigSetRecoveryError):
        sets.recover_config_set(root)
    with pytest.raises(sets.ConfigSetRecoveryError):
        sets.capture_config_set(root)
    assert external.read_bytes() == b"incomplete bytes"
    assert root.read_bytes() == before.files[root].content


def test_restore_cas_does_not_overwrite_third_party(tmp_path: Path) -> None:
    root, external = _sources(tmp_path)
    before = sets.capture_config_set(root)
    committed = sets.commit_config_set(before, _candidate(before, external))
    external.write_bytes(b"third_party: true\n")
    with pytest.raises(sets.ConfigSetConflict):
        sets.restore_config_set(before, committed)
    assert external.read_bytes() == b"third_party: true\n"


def test_complete_backup_integrity_and_restore(tmp_path: Path) -> None:
    root, external = _sources(tmp_path)
    before = sets.capture_config_set(root)
    directory = sets.save_config_set(before, tmp_path / "backup")
    loaded = sets.load_config_set(directory)
    assert loaded.digest == before.digest
    assert loaded.files[external].content == before.files[external].content
    committed = sets.commit_config_set(before, _candidate(before, external))
    restored = sets.restore_config_set(loaded, committed)
    assert restored.digest == before.digest
    manifest = json.loads((directory / "manifest.json").read_text())
    (directory / manifest["files"][0]["bytes"]).write_bytes(b"corrupted")
    with pytest.raises(sets.ConfigSetRecoveryError):
        sets.load_config_set(directory)


def test_explicit_external_creation_and_restore_removes_only_expected_file(tmp_path: Path) -> None:
    root = tmp_path / "entari.yml"
    root.write_bytes(b"plugins:\n  llm_chat:\n    chat: {model: null}\n")
    external = tmp_path / "llm_chat.yml"
    before = sets.capture_config_set(root)
    changes = {root: b"plugins:\n  $files: [llm_chat.yml]\n", external: b"chat: {model: null}\n"}
    with pytest.raises(sets.ConfigSetError):
        sets.prepare_config_set(before, changes)
    candidate = sets.prepare_config_set(before, changes, allow_create=True)
    committed = sets.commit_config_set(before, candidate, allow_create=True)
    assert external.is_file()
    assert committed.plugin_sources["llm_chat"] == external
    restored = sets.restore_config_set(before, candidate)
    assert restored.digest == before.digest
    assert not external.exists()


def test_external_creation_requires_existing_parent_and_unclaimed_target(tmp_path: Path) -> None:
    root = tmp_path / "entari.yml"
    root.write_text("plugins: {}\n")
    before = sets.capture_config_set(root)
    target = tmp_path / "missing" / "llm_chat.yml"
    with pytest.raises(sets.ConfigSetError):
        sets.prepare_config_set(before, {target: b"{}\n"}, allow_create=True)
    target = tmp_path / "llm_chat.yml"
    target.write_text("third_party: true\n")
    with pytest.raises(sets.ConfigSetConflict):
        sets.prepare_config_set(before, {target: b"{}\n"}, allow_create=True)


def test_custom_state_identity_and_environment_apply_to_reads_and_writes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root, external = _sources(tmp_path)
    state = tmp_path / "controlled-state"
    monkeypatch.setenv("CHTHOLLY_CONFIG_SET_STATE_DIR", str(state))
    before = sets.capture_config_set(root)
    assert before.state_dir == state
    assert (state / "write.lock").is_file()
    assert not (root.parent / f".{root.name}.config-set.lock").exists()
    with pytest.raises(sets.ConfigSetError):
        sets.commit_config_set(before, _candidate(before, external), state_dir=tmp_path / "different")


def test_os_lock_is_bounded_across_real_processes(tmp_path: Path) -> None:
    root, _ = _sources(tmp_path)
    script = (
        "from pathlib import Path; "
        "from utils.webui_config_core.file_set import config_set_lock, ConfigSetLockTimeout; "
        f"root = Path({str(root)!r}); "
        "\ntry:\n with config_set_lock(root, timeout=0.05): pass\n"
        "except ConfigSetLockTimeout:\n raise SystemExit(23)\n"
    )
    with sets.config_set_lock(root):
        result = subprocess.run([sys.executable, "-c", script], capture_output=True, timeout=10)
    assert result.returncode == 23, result.stderr.decode(errors="replace")


@pytest.mark.skipif(os.name == "nt", reason="POSIX owner/mode semantics")
def test_existing_modes_are_not_replaced_by_backup_metadata(tmp_path: Path) -> None:
    root, external = _sources(tmp_path)
    external.chmod(0o640)
    before = sets.capture_config_set(root)
    committed = sets.commit_config_set(before, _candidate(before, external))
    forged = replace(before, files={**before.files,
                                   external: replace(before.files[external], metadata=replace(
                                       before.files[external].metadata, mode=0o777, uid=12345, gid=12345))})
    sets.restore_config_set(forged, committed)
    assert stat.S_IMODE(external.stat().st_mode) == 0o640
    assert external.stat().st_uid == before.files[external].metadata.uid


def test_readonly_capture_creates_no_lock_state_or_source_files(tmp_path: Path) -> None:
    root, external = _sources(tmp_path)
    state = tmp_path / "read-only-state"
    before = {path: path.read_bytes() for path in (root, external)}
    snapshot = sets.capture_config_set(root, state_dir=state, readonly=True)
    assert snapshot.root == root
    assert not state.exists()
    assert {path: path.read_bytes() for path in (root, external)} == before
    regular = sets.capture_config_set(root, state_dir=state)
    lock_stat = (state / "write.lock").stat()
    assert sets.capture_config_set(root, state_dir=state, readonly=True).digest == regular.digest
    assert (state / "write.lock").stat().st_mtime_ns == lock_stat.st_mtime_ns


def test_readonly_capture_refuses_concurrent_first_writer(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root, _ = _sources(tmp_path)
    state = tmp_path / "read-only-state"
    original = sets._capture

    def first_writer(root, policy, state_dir, **kwargs):
        snapshot = original(root, policy, state_dir, **kwargs)
        with sets.config_set_lock(root, state_dir=state_dir):
            pass
        return snapshot

    monkeypatch.setattr(sets, "_capture", first_writer)
    with pytest.raises(sets.ConfigSetConflict):
        sets.capture_config_set(root, state_dir=state, readonly=True)


def test_capture_waits_for_whole_commit_not_intermediate_files(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root, external = _sources(tmp_path)
    before = sets.capture_config_set(root)
    candidate = _candidate(before, external)
    first_written = threading.Event()
    release_writer = threading.Event()
    reader_started = threading.Event()
    reader_finished = threading.Event()
    original = sets._write_inplace

    def pause_after_external(path, *args):
        result = original(path, *args)
        if path == external:
            first_written.set()
            assert release_writer.wait(5)
        return result

    def read():
        reader_started.set()
        try:
            return sets.capture_config_set(root)
        finally:
            reader_finished.set()

    monkeypatch.setattr(sets, "_write_inplace", pause_after_external)
    with ThreadPoolExecutor(max_workers=2) as pool:
        writing = pool.submit(sets.commit_config_set, before, candidate)
        assert first_written.wait(5)
        reading = pool.submit(read)
        try:
            assert reader_started.wait(5)
            assert not reader_finished.wait(0.1)
        finally:
            release_writer.set()
        assert writing.result(timeout=5).digest == candidate.digest
        assert reading.result(timeout=5).digest == candidate.digest


def test_recovery_can_itself_restart_after_restoring_bytes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root, external = _sources(tmp_path)
    before = sets.capture_config_set(root)
    original = sets._write_inplace

    def crash_after_write(*args):
        original(*args)
        raise KeyboardInterrupt()

    with monkeypatch.context() as patch:
        patch.setattr(sets, "_write_inplace", crash_after_write)
        with pytest.raises(KeyboardInterrupt):
            sets.commit_config_set(before, _candidate(before, external))
        with pytest.raises(KeyboardInterrupt):
            sets.recover_config_set(root)
    assert sets.recover_config_set(root)
    assert sets.capture_config_set(root).digest == before.digest


def test_hard_link_cannot_write_an_unmanaged_alias(tmp_path: Path) -> None:
    root, external = _sources(tmp_path)
    alias = tmp_path / "unmanaged.yml"
    try:
        alias.hardlink_to(external)
    except OSError:
        pytest.skip("Filesystem does not support creating hard links")
    with pytest.raises(sets.ConfigSetError) as error:
        sets.capture_config_set(root)
    assert error.value.code == "linked_source"


def test_loaded_manifest_cannot_authorize_its_own_target_paths(tmp_path: Path) -> None:
    root, external = _sources(tmp_path)
    before = sets.capture_config_set(root)
    backup = sets.save_config_set(before, tmp_path / "backup")
    manifest_path = backup / "manifest.json"
    manifest = json.loads(manifest_path.read_text())
    for source in manifest["files"]:
        if source["path"] == str(external):
            source["path"] = str(tmp_path / "not-authorized.yml")
    manifest_path.write_text(json.dumps(manifest))
    policy = sets.SourcePolicy(frozenset({root, external}))
    with pytest.raises(sets.ConfigSetError) as error:
        sets.load_config_set(backup, policy=policy, state_dir=before.state_dir)
    assert error.value.code == "unauthorized_source"


def test_native_source_templates_resolve_but_backups_do_not_store_environment(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root, external = _sources(tmp_path, directory=True)
    root.write_bytes(root.read_bytes().replace(b"$files: [config]", b"$files: ['${{ env.CONFIG_DIR }}']"))
    environment = {"CONFIG_DIR": "config", "PRIVATE_KEY": "must-not-persist-this-value"}
    before = sets.capture_config_set(root, env_vars=environment)
    assert before.entry_paths == {"${{ env.CONFIG_DIR }}": external.parent}
    committed = sets.commit_config_set(before, _candidate(before, external))
    assert committed.plugin_sources["llm_chat"] == external
    backup = sets.save_config_set(before, tmp_path / "backup")
    assert b"must-not-persist-this-value" not in (backup / "manifest.json").read_bytes()
    monkeypatch.setenv("CONFIG_DIR", "a-different-directory")
    loaded = sets.load_config_set(backup)
    assert loaded.digest == before.digest
    assert loaded.entry_paths == before.entry_paths
    restored = sets.restore_config_set(loaded, committed)
    assert restored.digest == before.digest


def test_original_newline_bytes_participate_in_digest(tmp_path: Path) -> None:
    root, external = _sources(tmp_path)
    before = sets.capture_config_set(root)
    external.write_bytes(external.read_bytes().replace(b"\n", b"\r\n"))
    after = sets.capture_config_set(root)
    assert after.digest != before.digest
    assert after.files[external].document == before.files[external].document


def test_backup_failure_before_intent_never_changes_configuration(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root, external = _sources(tmp_path)
    before = sets.capture_config_set(root)
    original = sets.save_config_set
    calls = 0

    def failed_backup(*args):
        nonlocal calls
        original(*args)
        calls += 1
        if calls == 2:
            raise OSError("injected backup failure")

    monkeypatch.setattr(sets, "save_config_set", failed_backup)
    with pytest.raises(OSError, match="injected backup failure"):
        sets.commit_config_set(before, _candidate(before, external))
    assert sets.capture_config_set(root).digest == before.digest
    assert {path.name for path in before.state_dir.iterdir()} == {"write.lock"}

