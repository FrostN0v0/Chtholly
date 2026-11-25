"""Migrate llm_chat nodes; default dry-run, explicit native $files and whole-set rollback.

Retired proactive contact/review and Decisions settings are removed. An old
ambient default becomes directed. Other explicit values and templates are kept.

Examples:
    uv run python scripts/migrate_llm_chat_config.py entari.local.yml
    uv run python scripts/migrate_llm_chat_config.py entari.local.yml --apply
    uv run python scripts/migrate_llm_chat_config.py entari.local.yml --apply \
        --externalize llm_chat=config/llm_chat.yml --externalize llm=config/llm.yml
    uv run python scripts/migrate_llm_chat_config.py entari.local.yml --restore BACKUP --apply

External target directories must already exist. A backup contains complete before/
and after/ snapshots: restore uses the recorded after state for CAS, never treats
arbitrary current contents as permission to overwrite them.
Use the same root path spelling for migration and rollback, including Windows
short names; the backup records a file set, not just the root file's contents.
"""

from __future__ import annotations

import argparse
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
import io
import json
from os.path import abspath
from pathlib import Path
import sys
from uuid import uuid4

from arclet.entari.config.env import load_env_with_environment
from ruamel.yaml import YAML
from ruamel.yaml.comments import CommentedMap, CommentedSeq
from ruamel.yaml.error import YAMLError

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


from utils.llm_chat_config_migration import (
    FLAT_TO_NESTED,
    NESTED_GROUPS,
    RETIRED_CONTACT_KEYS,
    RETIRED_FLAT_KEYS,
    RETIRED_PARTICIPATION_KEYS,
    RETIRED_REVIEW_KEYS,
)
from utils.webui_config_core.file_set import (
    ConfigSetConflict,
    ConfigSetError,
    ConfigSetSnapshot,
    capture_config_set,
    commit_config_set,
    load_config_set,
    prepare_config_set,
    recover_config_set,
    restore_config_set,
    save_config_set,
)
from utils.webui_config_core.templates import interpolate_config_values
from utils.webui_config_core.validation import ConfigValidationError, validate_config


class MigrationError(ValueError):
    """A value-free migration error; never embed source text or credentials."""


@dataclass(frozen=True)
class MigrationPlan:
    before: ConfigSetSnapshot
    candidate: ConfigSetSnapshot
    moved: tuple[str, ...]
    externalized: tuple[str, ...]

    @property
    def changed(self) -> bool:
        return self.before.digest != self.candidate.digest


_MIGRATABLE_KEYS = FLAT_TO_NESTED.keys() | NESTED_GROUPS | RETIRED_FLAT_KEYS | {"proactive_contact"}


def _yaml(content: bytes) -> YAML:
    yaml = YAML()
    yaml.preserve_quotes = True
    # Retain the source's newline convention and final-newline state.
    yaml.line_break = "\r\n" if b"\r\n" in content else "\n"
    return yaml


def _load(content: bytes, path: Path) -> CommentedMap:
    if path.suffix.lower() not in {".yaml", ".yml", ".json"}:
        raise MigrationError("Migration supports native YAML/JSON source documents only")
    try:
        result = _yaml(content).load(content.decode("utf-8-sig"))
    except (UnicodeError, YAMLError):
        raise MigrationError("Configuration is not a valid UTF-8 document") from None
    if not isinstance(result, CommentedMap):
        raise MigrationError("Configuration source must be an object")
    return result


def _plain(value: object) -> object:
    if isinstance(value, Mapping):
        return {str(key): _plain(child) for key, child in value.items()}
    if isinstance(value, list):
        return [_plain(child) for child in value]
    return value


def _dump(document: CommentedMap, path: Path, original: bytes = b"\n") -> bytes:
    if path.suffix.lower() == ".json":
        text = json.dumps(_plain(document), ensure_ascii=False, indent=2)
        if b"\r\n" in original:
            text = text.replace("\n", "\r\n")
        if original.endswith(b"\n"):
            text += "\r\n" if b"\r\n" in original else "\n"
    else:
        stream = io.StringIO()
        _yaml(original).dump(document, stream)
        text = stream.getvalue()
        if not original.endswith(b"\n"):
            text = text.removesuffix("\r\n").removesuffix("\n")
    result = text.encode("utf-8")
    return b"\xef\xbb\xbf" + result if original.startswith(b"\xef\xbb\xbf") else result


def _root_plugins(document: CommentedMap) -> CommentedMap:
    body = document.get("entari", document)
    if not isinstance(body, CommentedMap):
        raise MigrationError("Native root configuration must be an object")
    if "plugins" not in body:
        return CommentedMap()
    if not isinstance(body["plugins"], CommentedMap):
        raise MigrationError("Native plugins configuration must be an object")
    return body["plugins"]


def _is_chat(key: str) -> bool:
    return key.lstrip("~?") in {"llm_chat", "plugins.llm_chat"}


def migrate_plugin_nodes(plugin: CommentedMap, *, env: Mapping[str, str] | None = None) -> tuple[str, ...]:
    """Move retained YAML nodes and remove retired ones without expanding templates."""
    old_keys = [key for key in plugin if key in FLAT_TO_NESTED]
    if any(not isinstance(key, str) or (not key.startswith("$") and key not in _MIGRATABLE_KEYS) for key in plugin):
        raise MigrationError("Unknown llm_chat key; resolve it before migration")
    if old_keys and any(key in NESTED_GROUPS for key in plugin):
        raise MigrationError("Old and nested llm_chat keys coexist; resolve them before migration")
    destinations: set[tuple[str, ...]] = set()
    for old_key in old_keys:
        path = FLAT_TO_NESTED[old_key]
        if path in destinations:
            raise MigrationError("Multiple old keys target the same nested field")
        destinations.add(path)
    if "proactive_contact" in plugin:
        contact = plugin["proactive_contact"]
        if not isinstance(contact, Mapping) or contact.keys() - RETIRED_CONTACT_KEYS:
            raise MigrationError("Invalid or unknown settings in llm_chat.proactive_contact")
        if "review" in contact:
            review = contact["review"]
            if not isinstance(review, Mapping) or review.keys() - RETIRED_REVIEW_KEYS:
                raise MigrationError("Invalid or unknown settings in llm_chat.proactive_contact.review")
    for old_key in old_keys:
        path = FLAT_TO_NESTED[old_key]
        index = list(plugin).index(old_key)
        comment = plugin.ca.items.pop(old_key, None)
        value = plugin.pop(old_key)
        if path[0] not in plugin:
            plugin.insert(index, path[0], CommentedMap())
        target = plugin[path[0]]
        for part in path[1:-1]:
            if part not in target:
                target[part] = CommentedMap()
            target = target[part]
        if path[-1] in target:
            raise MigrationError("Nested migration target already exists")
        target[path[-1]] = value
        if comment is not None:
            target.ca.items[path[-1]] = comment
    changed = list(old_keys)
    for key in tuple(plugin):
        if key == "proactive_contact" or key in RETIRED_FLAT_KEYS:
            plugin.ca.items.pop(key, None)
            del plugin[key]
            changed.append(key)
    participation = plugin.get("participation")
    if isinstance(participation, CommentedMap):
        for key in tuple(participation):
            if key in RETIRED_PARTICIPATION_KEYS:
                participation.ca.items.pop(key, None)
                del participation[key]
                changed.append(f"participation.{key}")
        mode = participation.get("default_mode")
        if isinstance(mode, str) and interpolate_config_values(mode, env or {}) == "ambient":
            participation["default_mode"] = "directed"
            changed.append("participation.default_mode")
    return tuple(changed)


def _resolve_externalizations(values: list[str]) -> dict[str, Path]:
    result: dict[str, Path] = {}
    for value in values:
        plugin, separator, target = value.partition("=")
        if not separator or not plugin or not target or plugin in result or plugin.startswith("$"):
            raise MigrationError("Each --externalize must uniquely specify PLUGIN=RELATIVE_FILE")
        path = Path(target)
        if path.is_absolute() or ".." in path.parts:
            raise MigrationError("External targets must be relative paths below the root configuration directory")
        result[plugin] = path
    return result


def _externalize(
    before: ConfigSetSnapshot,
    documents: dict[Path, CommentedMap],
    requested: Mapping[str, Path],
    changed: set[Path],
) -> tuple[str, ...]:
    plugins = _root_plugins(documents[before.root])
    externalized: list[str] = []
    targets: set[Path] = set()
    for plugin, relative in requested.items():
        if plugin.startswith(("$", "~", "?")) or relative.stem != plugin:
            raise MigrationError("An external filename stem must exactly match its plugin configuration key")
        if relative.suffix.lower() not in {".yaml", ".yml", ".json"}:
            raise MigrationError("External plugin files must use native YAML/JSON format")
        if relative.is_absolute() or ".." in relative.parts:
            raise MigrationError("External targets must remain below the root configuration directory")
        target = before.root.parent / relative
        # Core authoritatively checks path/link identity and duplicate stems.
        if target in targets or target == before.root:
            raise MigrationError("Conflicting external targets")
        targets.add(target)
        source = before.plugin_sources.get(plugin)
        if source is not None and source != before.root:
            if source != target:
                raise MigrationError("Plugin is already external; migration never relocates existing source files")
            continue
        matches = [key for key in plugins if isinstance(key, str) and key.lstrip("~?") == plugin]
        if len(matches) != 1:
            raise MigrationError("Externalization requires exactly one existing inline plugin")
        if target.exists() or target in documents:
            raise MigrationError("External target already exists")
        if not target.parent.is_dir():
            raise MigrationError("Create the intended external directory before requesting migration")
        key = matches[0]
        body = plugins[key]
        if not isinstance(body, CommentedMap):
            raise MigrationError("External plugin body must be an object")
        # Native prefix spelling carries semantics that the external stem cannot.
        if key.startswith("?"):
            body["$optional"] = True
        elif key.startswith("~") and ("$disable" not in body or isinstance(body["$disable"], bool)):
            body["$disable"] = True
        comment = plugins.ca.items.pop(key, None)
        del plugins[key]
        if comment is not None:
            # Keep the inline plugin's leading/trailing comments with its body.
            tokens = [token for part in comment if part for token in (part if isinstance(part, list) else [part])]
            if tokens:
                existing = body.ca.comment or [None, []]
                existing[1] = [*(existing[1] or []), *tokens]
                body.ca.comment = existing
        files = plugins.get("$files")
        if files is None and "$files" not in plugins:
            files = CommentedSeq()
            plugins["$files"] = files
        if not isinstance(files, list):
            raise MigrationError("Native plugins.$files must be an array")
        # The snapshot already resolves native path templates and direct members.
        # Never reinterpret a raw $files expression as a filesystem path here.
        covered = target.parent in before.directories
        if not covered:
            files.append(relative.as_posix())
        documents[target] = body
        changed.update((before.root, target))
        externalized.append(plugin)
    return tuple(externalized)


def prepare_migration(
    path: Path,
    *,
    externalize: Mapping[str, Path] | None = None,
    env: Mapping[str, str] | None = None,
    readonly: bool = True,
) -> MigrationPlan:
    environment = load_env_with_environment() if env is None else env
    before = capture_config_set(path, readonly=readonly, env_vars=environment)
    documents: dict[Path, CommentedMap] = {}
    changed: set[Path] = set()
    moved: list[str] = []
    # Parse only modified documents. Unrelated plugin files retain their bytes.
    root = _load(before.files[before.root].content, before.root)
    documents[before.root] = root
    for key, plugin in _root_plugins(root).items():
        if isinstance(key, str) and _is_chat(key):
            if not isinstance(plugin, CommentedMap):
                raise MigrationError("llm_chat configuration must be an object")
            keys = migrate_plugin_nodes(plugin, env=environment)
            if keys:
                changed.add(before.root)
                moved.extend(keys)
    for key, source in before.plugin_sources.items():
        if source == before.root or not _is_chat(key):
            continue
        document = _load(before.files[source].content, source)
        documents[source] = document
        keys = migrate_plugin_nodes(document, env=environment)
        if keys:
            changed.add(source)
            moved.extend(keys)
    externalized = _externalize(before, documents, externalize or {}, changed)
    replacements = {
        source: _dump(
            documents[source], source,
            before.files[source].content if source in before.files else b"\n",
        )
        for source in changed
    }
    candidate = prepare_config_set(before, replacements, allow_create=bool(externalized))
    # The shared validator is the sole schema/constraint/secret authority, applied
    # to the native merged view, never to an external plugin as if it were root.
    validate_config(candidate.effective, environment)
    return MigrationPlan(before, candidate, tuple(moved), externalized)


def apply_migration(plan: MigrationPlan, backup: Path) -> Path | None:
    if not plan.changed:
        return None
    backup.mkdir(mode=0o700, parents=False, exist_ok=False)
    # Only the core serializes snapshots and owns recovery/CAS; these two complete
    # snapshots also make later restore conservative about third-party updates.
    save_config_set(plan.before, backup / "before")
    save_config_set(plan.candidate, backup / "after")
    commit_config_set(plan.before, plan.candidate, allow_create=bool(plan.externalized))
    return backup


def restore_migration(path: Path, backup: Path, *, apply: bool = False) -> bool:
    # File-set snapshots use lexical absolute paths. On Windows, resolve()
    # can expand short names and compare unequal to the captured spelling.
    root = Path(abspath(path))
    before = load_config_set(backup / "before")
    after = load_config_set(backup / "after")
    if before.root != root or after.root != root:
        raise MigrationError("Backup belongs to a different root configuration")
    recovered = recover_config_set(root) if apply else False
    current = capture_config_set(root, readonly=not apply)
    if current.digest == before.digest:
        return recovered
    if current.digest != after.digest:
        raise ConfigSetConflict("Configuration changed after migration; restore refuses third-party updates")
    if apply:
        restore_config_set(before, after)
    return True


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("path", type=Path, help="Root Entari configuration, never an external plugin document")
    parser.add_argument("--apply", action="store_true", help="Back up the full set and CAS-write the prepared migration")
    parser.add_argument("--externalize", action="append", default=[], metavar="PLUGIN=FILE", help="Explicitly move one inline plugin into a native $files source; repeatable")
    parser.add_argument("--backup-dir", type=Path, help="New complete-snapshot directory; defaults beside the root file")
    parser.add_argument("--restore", type=Path, metavar="BACKUP", help="Restore the complete recorded before state; still dry-run unless --apply")
    args = parser.parse_args(argv)
    try:
        if args.restore:
            if args.externalize or args.backup_dir:
                raise MigrationError("Restore cannot be combined with migration/externalization options")
            changed = restore_migration(args.path, args.restore, apply=args.apply)
            status = "restored" if changed and args.apply else "restore required" if changed else "unchanged"
        else:
            requested = _resolve_externalizations(args.externalize)
            plan = prepare_migration(args.path, externalize=requested, readonly=not args.apply)
            if plan.changed and args.apply:
                backup = args.backup_dir or plan.before.root.with_name(
                    plan.before.root.name + ".pre-llm-chat-" + datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ") + "-" + uuid4().hex[:8]
                )
                apply_migration(plan, backup)
                sys.stdout.write(f"backup: {backup}\n")
            status = "migrated" if plan.changed and args.apply else "migration required" if plan.changed else "unchanged"
        sys.stdout.write(status + "\n")
        return 0
    except (MigrationError, ConfigSetError, ConfigValidationError) as exc:
        sys.stderr.write(f"Migration refused: {exc}\n")
        return 1
    except (OSError, YAMLError):
        # Parser/OS exceptions may contain source lines or credentials.
        sys.stderr.write("Migration refused: source or backup could not be accessed safely.\n")
        return 1
    except ValueError:
        sys.stderr.write("Migration refused by configuration validation; review the configured fields and environment references.\n")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
