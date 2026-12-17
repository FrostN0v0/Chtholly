"""Native Entari configuration sets, byte snapshots and bounded disk transactions.

Only source discovery and persistence live here. The caller validates candidate
configuration values before committing. No lock may span runtime application,
an await, or stopping the bot. Snapshot directories contain complete files, not
content-addressed objects. Environment templates are never expanded here.
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from copy import deepcopy
from dataclasses import asdict, dataclass, field, replace
import hashlib
import json
import math
import os
from pathlib import Path
import stat
import time
from typing import Any
import uuid


HASH_SCOPE = "entari-native-files-v1"
_MANIFEST_VERSION = 1


class ConfigSetError(ValueError):
    def __init__(self, message: str, *, code: str = "invalid_config_set") -> None:
        self.code = code
        super().__init__(message)


class ConfigSetConflict(ConfigSetError):
    def __init__(self, message: str = "Configuration sources changed; reload before saving") -> None:
        super().__init__(message, code="source_changed")


class ConfigSetRecoveryError(ConfigSetError):
    def __init__(self, message: str = "Configuration recovery cannot confirm a complete safe file set") -> None:
        super().__init__(message, code="config_set_recovery_required")


class ConfigSetLockTimeout(ConfigSetError):
    def __init__(self) -> None:
        super().__init__("Configuration sources are busy; retry after reloading", code="config_set_busy")


def _path(path: Path | str) -> Path:
    return Path(os.path.abspath(os.fspath(path)))


@dataclass(frozen=True)
class SourcePolicy:
    """A controller-provided allowlist, never derived from browser $files."""

    allowed_files: frozenset[Path]
    allowed_directories: frozenset[Path] = frozenset()

    def __post_init__(self) -> None:
        object.__setattr__(self, "allowed_files", frozenset(_path(p) for p in self.allowed_files))
        object.__setattr__(self, "allowed_directories", frozenset(_path(p) for p in self.allowed_directories))

    def require_file(self, path: Path) -> None:
        if path not in self.allowed_files:
            raise ConfigSetError("Configuration file is outside the managed allowlist", code="unauthorized_source")

    def require_entry(self, path: Path) -> None:
        if path not in self.allowed_files and path not in self.allowed_directories:
            raise ConfigSetError("Configuration source is outside the managed allowlist", code="unauthorized_source")

    def require_directory(self, path: Path) -> None:
        if path not in self.allowed_directories:
            raise ConfigSetError("Configuration directory is outside the managed allowlist", code="unauthorized_source")


@dataclass(frozen=True)
class FileMetadata:
    device: int
    inode: int
    uid: int
    gid: int
    mode: int
    mtime_ns: int
    size: int

    @classmethod
    def of(cls, info: os.stat_result) -> FileMetadata:
        return cls(info.st_dev, info.st_ino, getattr(info, "st_uid", 0), getattr(info, "st_gid", 0),
                   stat.S_IMODE(info.st_mode), info.st_mtime_ns, info.st_size)

    def identity(self) -> tuple[int, int, int, int, int]:
        return self.device, self.inode, self.uid, self.gid, self.mode


@dataclass(frozen=True)
class ConfigFileSnapshot:
    content: bytes
    document: dict[str, Any]
    metadata: FileMetadata | None
    plugin: str | None = None


@dataclass(frozen=True)
class ConfigSetSnapshot:
    root: Path
    files: dict[Path, ConfigFileSnapshot]
    directories: dict[Path, tuple[str, ...]]
    plugin_sources: dict[str, Path]
    effective: dict[str, Any]
    digest: str
    policy: SourcePolicy | None = field(default=None, repr=False, compare=False)
    hash_scope: str = HASH_SCOPE
    state_dir: Path | None = field(default=None, repr=False, compare=False)
    entry_paths: dict[str, Path] = field(default_factory=dict)
    env_vars: dict[str, str] | None = field(default=None, repr=False, compare=False)


def _deny_links(path: Path) -> None:
    # Reject symlinks and Windows junction/reparse paths before opening any data.
    parts = path.parts
    current = Path(parts[0])
    for part in parts[1:]:
        current /= part
        try:
            info = current.lstat()
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
            raise ConfigSetError("Linked configuration sources are not supported", code="linked_source")


def _source_fd(path: Path, flags: int, mode: int = 0o600) -> int:
    """Anchor POSIX traversal; parent symlink swaps cannot bypass a path policy."""
    if os.name == "nt":
        _deny_links(path)
        return os.open(path, flags, mode)
    directory_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    if path == Path(path.anchor):
        return os.open(path, flags | os.O_NOFOLLOW, mode)
    parent = os.open(path.anchor, directory_flags)
    try:
        for component in path.parts[1:-1]:
            child = os.open(component, directory_flags, dir_fd=parent)
            os.close(parent)
            parent = child
        return os.open(path.name, flags | os.O_NOFOLLOW, mode, dir_fd=parent)
    finally:
        os.close(parent)


def _read_file(path: Path, policy: SourcePolicy | None) -> tuple[bytes, FileMetadata]:
    if policy:
        policy.require_file(path)
    _deny_links(path)
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = _source_fd(path, flags)
    except FileNotFoundError:
        raise ConfigSetError("A configured source is missing", code="source_unavailable") from None
    try:
        before = os.fstat(fd)
        if not stat.S_ISREG(before.st_mode):
            raise ConfigSetError("A configured source is not a regular file", code="invalid_source")
        if before.st_nlink != 1:
            raise ConfigSetError("Hard-linked configuration sources are not supported", code="linked_source")
        with os.fdopen(fd, "rb", closefd=False) as stream:
            content = stream.read()
        after = os.fstat(fd)
        if FileMetadata.of(before) != FileMetadata.of(after) or FileMetadata.of(after) != FileMetadata.of(path.stat()):
            raise ConfigSetConflict()
        return content, FileMetadata.of(after)
    finally:
        os.close(fd)


def _document(path: Path, content: bytes) -> dict[str, Any]:
    # The installed native registry is the authority for supported formats.
    from arclet.entari.config import file as native

    loader = native._loaders.get(path.suffix.lstrip("."))
    if loader is None:
        raise ConfigSetError("The configuration source format is not supported", code="unsupported_format")
    try:
        result = loader(content.decode("utf-8"))
    except Exception:
        raise ConfigSetError("A configuration source could not be decoded", code="invalid_document") from None
    if not isinstance(result, dict):
        raise ConfigSetError("Configuration sources must contain objects", code="invalid_document")
    return result


def _canonical_plugins(raw: object) -> dict[str, Any]:
    if not isinstance(raw, Mapping):
        raise ConfigSetError("Plugin configuration must be an object")
    result: dict[str, Any] = {}
    for raw_key, raw_value in raw.items():
        if not isinstance(raw_key, str):
            raise ConfigSetError("Plugin names must be strings")
        key = raw_key[1:] if raw_key.startswith(("~", "?")) else raw_key
        if not key or key in result:
            raise ConfigSetError("Plugin source names are ambiguous", code="ambiguous_source")
        value = deepcopy(raw_value)
        if not key.startswith("$"):
            if not isinstance(value, dict):
                raise ConfigSetError("Plugin configuration must be an object")
            if raw_key.startswith("~") and ("$disable" not in value or isinstance(value["$disable"], bool)):
                value["$disable"] = True
            elif raw_key.startswith("?"):
                value["$optional"] = True
        result[key] = value
    return result


@contextmanager
def _directory_handle(path: Path) -> Iterator[int | None]:
    if os.name == "nt":
        _deny_links(path)
        yield None
        return
    fd = _source_fd(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        yield fd
    finally:
        os.close(fd)


def _members(path: Path, policy: SourcePolicy | None) -> tuple[str, ...]:
    if policy:
        policy.require_directory(path)
    _deny_links(path)
    names = []
    allowed_names = {p.name for p in policy.allowed_files if p.parent == path} if policy else None
    with _directory_handle(path) as directory:
        with os.scandir(path if directory is None else directory) as entries:
            for entry in entries:
                if entry.name.endswith(".schema.json") or entry.is_dir(follow_symlinks=False):
                    continue
                # Directory d_type inspection does not open a child; authorize
                # candidate files before stat/read. Native subdirs are ignored.
                if allowed_names is not None and entry.name not in allowed_names:
                    raise ConfigSetError("Directory contains an unmanaged member", code="unauthorized_source")
                child = path / entry.name
                _deny_links(child)
                if entry.is_file(follow_symlinks=False):
                    names.append(entry.name)
    return tuple(sorted(names))


def _digest(root: Path, files: Mapping[Path, ConfigFileSnapshot], directories: Mapping[Path, tuple[str, ...]]) -> str:
    digest = hashlib.sha256()

    def add(value: bytes) -> None:
        digest.update(len(value).to_bytes(8, "big"))
        digest.update(value)

    add(HASH_SCOPE.encode())
    add(os.fsencode(root))
    for path in sorted(files, key=os.fspath):
        add(b"file")
        add(os.fsencode(path))
        add(files[path].content)
    for path in sorted(directories, key=os.fspath):
        add(b"directory")
        add(os.fsencode(path))
        for name in directories[path]:
            add(os.fsencode(name))
        add(b"")
    return digest.hexdigest()


def _discover(
    root: Path,
    read_file: Any,
    directory_members: Any,
    *,
    policy: SourcePolicy | None,
    entry_is_directory: Any,
    env_vars: Mapping[str, str] | None = None,
    entry_paths: Mapping[str, Path] | None = None,
) -> ConfigSetSnapshot:
    files: dict[Path, ConfigFileSnapshot] = {}
    directories: dict[Path, tuple[str, ...]] = {}
    resolved_entries: dict[str, Path] = {}

    def load(path: Path, plugin: str | None) -> dict[str, Any]:
        if path in files:
            raise ConfigSetError("A source is referenced more than once", code="ambiguous_source")
        content, metadata = read_file(path)
        document = _document(path, content)
        files[path] = ConfigFileSnapshot(content, document, metadata, plugin)
        return document

    document = load(root, None)
    body = document.get("entari", document)
    if not isinstance(body, dict):
        raise ConfigSetError("Entari configuration must be an object")
    effective = deepcopy(body)
    plugins = _canonical_plugins(body.get("plugins", {}))
    sources = {key: root for key in plugins if not key.startswith("$")}
    entries = plugins.get("$files", [])
    if not isinstance(entries, list) or any(not isinstance(entry, str) or not entry for entry in entries):
        raise ConfigSetError("Plugin files must be an array of paths")
    from arclet.entari.config import file as native

    if env_vars is None and any(native.EXPR_CONTEXT_PAT.search(entry) for entry in entries
                                if entry_paths is None or entry not in entry_paths):
        if policy or not native.dotenv:
            env_vars = dict(os.environ)
        else:
            from arclet.entari.config.env import load_env_with_environment

            env_vars = load_env_with_environment()
    source_environment = dict(env_vars) if env_vars is not None else None
    interpolation_context = {"env": native.GetattrDict(source_environment or {})}
    seen_entries: set[Path] = set()
    for entry in entries:
        if entry_paths is not None and entry in entry_paths:
            raw_path = Path(entry_paths[entry])
            if not native.EXPR_CONTEXT_PAT.search(entry):
                literal = Path(entry)
                literal = literal if literal.is_absolute() else root.parent / literal
                if _path(raw_path) != _path(literal):
                    raise ConfigSetError("Snapshot source routing disagrees with the native entry", code="ambiguous_source")
        else:
            try:
                resolved = native._interpolate(entry, interpolation_context, set(), [])
            except Exception:
                raise ConfigSetError("A configuration source path could not be resolved", code="source_unavailable") from None
            raw_path = Path(resolved)
        raw_path = raw_path if raw_path.is_absolute() else root.parent / raw_path
        path = _path(raw_path)
        resolved_entries[entry] = path
        if policy:
            policy.require_entry(path)
        _deny_links(raw_path)
        if path in seen_entries:
            raise ConfigSetError("A source entry is repeated", code="ambiguous_source")
        seen_entries.add(path)
        if entry_is_directory(path):
            members = directory_members(path)
            directories[path] = members
            paths = [path / name for name in members]
        elif path.name.endswith(".schema.json"):
            continue
        else:
            paths = [path]
        for source in paths:
            stem = source.stem
            if not stem or stem.startswith(("$", "~", "?")) or stem in sources:
                raise ConfigSetError("Plugin sources have duplicate or ambiguous stems", code="ambiguous_source")
            plugins[stem] = deepcopy(load(source, stem))
            sources[stem] = source
    effective["plugins"] = plugins
    return ConfigSetSnapshot(root, files, directories, sources, effective, _digest(root, files, directories), policy,
                             entry_paths=resolved_entries, env_vars=source_environment)


def _state_path(root: Path, state_dir: Path | None) -> Path:
    configured = state_dir if state_dir is not None else os.environ.get("CHTHOLLY_CONFIG_SET_STATE_DIR")
    return _path(configured) if configured else root.parent / f".{root.name}.config-set-state"


def _pending(root: Path, state_dir: Path | None = None) -> bool:
    return (_state_path(root, state_dir) / "intent.json").exists()


def _capture(
    root: Path, policy: SourcePolicy | None, state_dir: Path | None = None, *,
    env_vars: Mapping[str, str] | None = None, entry_paths: Mapping[str, Path] | None = None,
) -> ConfigSetSnapshot:
    def is_directory(path: Path) -> bool:
        if policy:
            policy.require_entry(path)
        _deny_links(path)
        return path.is_dir()

    snapshot = _discover(root, lambda path: _read_file(path, policy), lambda path: _members(path, policy),
                         policy=policy, entry_is_directory=is_directory, env_vars=env_vars, entry_paths=entry_paths)
    # Non-cooperating editors do not take our lock. Check the full captured set
    # once more before exposing it rather than presenting a mixed read.
    for path, source in snapshot.files.items():
        if _read_file(path, policy) != (source.content, source.metadata):
            raise ConfigSetConflict()
    for path, names in snapshot.directories.items():
        if _members(path, policy) != names:
            raise ConfigSetConflict()
    return _with_state(snapshot, _state_path(root, state_dir))


def capture_config_set(
    root: Path, *, policy: SourcePolicy | None = None, state_dir: Path | None = None, readonly: bool = False,
    env_vars: Mapping[str, str] | None = None,
) -> ConfigSetSnapshot:
    root = _path(root)
    state_dir = _state_path(root, state_dir)
    if policy:
        policy.require_file(root)
    lock_path = state_dir / "write.lock"
    _deny_links(lock_path)
    unlocked_read = readonly and not lock_path.exists()
    with config_set_lock(root, state_dir=state_dir, readonly=readonly):
        if _pending(root, state_dir):
            raise ConfigSetRecoveryError()
        snapshot = _capture(root, policy, state_dir, env_vars=env_vars)
        if _pending(root, state_dir):
            raise ConfigSetRecoveryError()
        if unlocked_read and lock_path.exists():
            raise ConfigSetConflict()
        return snapshot


def prepare_config_set(
    before: ConfigSetSnapshot,
    replacements: Mapping[Path, bytes],
    *,
    allow_create: bool = False,
) -> ConfigSetSnapshot:
    """Rediscover a fully in-memory candidate; no candidate values are validated."""
    changes = {_path(path): content for path, content in replacements.items()}
    if any(not isinstance(content, bytes) for content in changes.values()):
        raise TypeError("Configuration candidates must be bytes")
    new_paths = set(changes) - set(before.files)
    if new_paths and not allow_create:
        raise ConfigSetError("Ordinary saves cannot create configuration files", code="source_changed")
    for path in new_paths:
        if before.policy:
            before.policy.require_file(path)
        _deny_links(path)
        if path.exists():
            raise ConfigSetConflict("A new configuration target already exists")
        if not path.parent.is_dir():
            raise ConfigSetError("A new configuration target needs an existing directory", code="source_unavailable")

    def read_file(path: Path) -> tuple[bytes, FileMetadata | None]:
        if before.policy:
            before.policy.require_file(path)
        if path in changes:
            return changes[path], before.files[path].metadata if path in before.files else None
        if path not in before.files:
            raise ConfigSetError("The candidate references an unsnapshotted source", code="source_changed")
        source = before.files[path]
        return source.content, source.metadata

    def members(path: Path) -> tuple[str, ...]:
        if path in before.directories:
            names = before.directories[path]
        elif allow_create:
            names = _members(path, before.policy)
        else:
            raise ConfigSetError("Ordinary saves cannot change source directories", code="source_changed")
        return tuple(sorted(set(names) | {p.name for p in new_paths if p.parent == path}))

    def is_directory(path: Path) -> bool:
        if path in before.directories:
            return True
        if path in before.files or path in changes:
            return False
        if before.policy:
            before.policy.require_entry(path)
        _deny_links(path)
        return path.is_dir()

    candidate = _discover(before.root, read_file, members, policy=before.policy, entry_is_directory=is_directory,
                          entry_paths=before.entry_paths, env_vars=before.env_vars)
    if set(changes) - set(candidate.files):
        raise ConfigSetError("A replacement is not a native configuration source", code="source_changed")
    if set(before.files) - set(candidate.files):
        raise ConfigSetError("Configuration migration cannot remove existing source files", code="source_changed")
    if not allow_create and (set(candidate.files) != set(before.files) or candidate.directories != before.directories):
        raise ConfigSetError("Ordinary saves cannot change configuration sources", code="source_changed")
    return _with_state(candidate, _snapshot_state(before))


@contextmanager
def config_set_lock(
    root: Path, *, timeout: float = 10.0, state_dir: Path | None = None, readonly: bool = False,
) -> Iterator[None]:
    """Bounded, process-wide OS lock. This context must never span an await."""
    if not math.isfinite(timeout) or timeout < 0:
        raise ValueError("Lock timeout must be finite and non-negative")
    root = _path(root)
    state_dir = _state_path(root, state_dir)
    if not readonly:
        _private_directory(state_dir)
    path = state_dir / "write.lock"
    _deny_links(path)
    if readonly and not path.exists():
        # The caller fences a concurrent first writer by checking for the lock
        # appearing after its consistent read; read-only inspection creates none.
        yield
        return
    flags = os.O_RDONLY if readonly else os.O_CREAT | os.O_RDWR
    fd = _source_fd(path, flags | getattr(os, "O_NOFOLLOW", 0))
    locked = False
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ConfigSetError("The configuration lock is not a safe regular file", code="unsafe_snapshot")
        if not readonly:
            _inherit_owner(fd, state_dir)
        if os.name == "nt":
            import msvcrt

            if not readonly and os.fstat(fd).st_size == 0:
                os.write(fd, b"\0")
            def acquire() -> None:
                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_NBRLCK if readonly else msvcrt.LK_NBLCK, 1)
            def release() -> None:
                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            def acquire() -> None:
                fcntl.flock(fd, (fcntl.LOCK_SH if readonly else fcntl.LOCK_EX) | fcntl.LOCK_NB)
            def release() -> None:
                fcntl.flock(fd, fcntl.LOCK_UN)
        deadline = time.monotonic() + timeout
        while True:
            try:
                acquire()
                locked = True
                break
            except (BlockingIOError, OSError) as error:
                if getattr(error, "errno", None) not in {11, 13, 35, 36}:
                    raise
                if time.monotonic() >= deadline:
                    raise ConfigSetLockTimeout() from None
                time.sleep(min(0.05, max(0.0, deadline - time.monotonic())))
        yield
    finally:
        if locked:
            release()
        os.close(fd)


def _with_state(snapshot: ConfigSetSnapshot, state_dir: Path) -> ConfigSetSnapshot:
    return replace(snapshot, state_dir=state_dir)


def _snapshot_state(snapshot: ConfigSetSnapshot, state_dir: Path | None = None) -> Path:
    recorded = snapshot.state_dir or _state_path(snapshot.root, None)
    if state_dir is not None and _path(state_dir) != recorded:
        raise ConfigSetError("Configuration transaction state location changed", code="source_changed")
    return recorded


def _inherit_owner(fd: int, parent: Path) -> None:
    if os.name != "nt" and os.geteuid() == 0:
        with _directory_handle(parent) as directory:
            info = os.fstat(directory)
            os.fchown(fd, info.st_uid, info.st_gid)


def _sync_directory(path: Path) -> None:
    if os.name == "nt":
        # Windows fsync works for file handles, not ordinary directory handles.
        return
    fd = _source_fd(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _private_directory(path: Path, *, exclusive: bool = False) -> None:
    _deny_links(path)
    if os.name == "nt":
        path.mkdir(mode=0o700, parents=False, exist_ok=not exclusive)
        if not path.is_dir():
            raise ConfigSetError("The snapshot location is not a directory")
        return
    with _directory_handle(path.parent) as parent:
        created = False
        try:
            os.mkdir(path.name, mode=0o700, dir_fd=parent)
            created = True
        except FileExistsError:
            if exclusive:
                raise
        fd = os.open(path.name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
        try:
            if created and os.geteuid() == 0:
                owner = os.fstat(parent)
                os.fchown(fd, owner.st_uid, owner.st_gid)
            info = os.fstat(fd)
            if (info.st_uid != os.geteuid() and os.geteuid() != 0) or stat.S_IMODE(info.st_mode) & 0o077:
                raise ConfigSetError("Configuration snapshots require a private owned directory", code="unsafe_snapshot")
            if created:
                os.fsync(parent)
        finally:
            os.close(fd)


def _write_json(path: Path, value: Mapping[str, Any]) -> None:
    temporary = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    with _directory_handle(path.parent) as directory:
        try:
            fd = os.open(temporary if directory is None else temporary.name,
                         os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600, dir_fd=directory)
            _inherit_owner(fd, path.parent)
            with os.fdopen(fd, "wb") as stream:
                stream.write(json.dumps(value, sort_keys=True, ensure_ascii=True).encode("utf-8"))
                stream.flush()
                os.fsync(stream.fileno())
            if directory is None:
                os.replace(temporary, path)
            else:
                os.replace(temporary.name, path.name, src_dir_fd=directory, dst_dir_fd=directory)
                os.fsync(directory)
        finally:
            try:
                os.unlink(temporary if directory is None else temporary.name, dir_fd=directory)
            except FileNotFoundError:
                pass


def save_config_set(snapshot: ConfigSetSnapshot, directory: Path) -> Path:
    """Write an exclusive complete byte backup. Existing backups are never replaced."""
    directory = _path(directory)
    _private_directory(directory, exclusive=True)
    records = []
    for number, (path, source) in enumerate(sorted(snapshot.files.items(), key=lambda pair: os.fspath(pair[0]))):
        filename = f"{number:04d}.bin"
        fd = _source_fd(directory / filename, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        _inherit_owner(fd, directory)
        with os.fdopen(fd, "wb") as stream:
            stream.write(source.content)
            stream.flush()
            os.fsync(stream.fileno())
        records.append({"path": str(path), "bytes": filename, "sha256": hashlib.sha256(source.content).hexdigest(),
                        "metadata": asdict(source.metadata) if source.metadata else None, "plugin": source.plugin})
    _write_json(directory / "manifest.json", {
        "version": _MANIFEST_VERSION, "hash_scope": HASH_SCOPE, "root": str(snapshot.root), "digest": snapshot.digest,
        "state_dir": str(_snapshot_state(snapshot)),
        "entries": {entry: str(path) for entry, path in snapshot.entry_paths.items()},
        "files": records, "directories": {str(path): list(names) for path, names in snapshot.directories.items()},
    })
    return directory


def _read_json(path: Path) -> dict[str, Any]:
    _deny_links(path)
    try:
        value = json.loads(_read_file(path, None)[0])
    except (OSError, ValueError):
        raise ConfigSetRecoveryError("Configuration snapshot metadata is unavailable or invalid") from None
    if not isinstance(value, dict):
        raise ConfigSetRecoveryError("Configuration snapshot metadata is invalid")
    return value


def load_config_set(
    directory: Path, *, policy: SourcePolicy | None = None, state_dir: Path | None = None,
) -> ConfigSetSnapshot:
    directory = _path(directory)
    _deny_links(directory)
    manifest = _read_json(directory / "manifest.json")
    try:
        if manifest["version"] != _MANIFEST_VERSION or manifest["hash_scope"] != HASH_SCOPE:
            raise ValueError
        if not isinstance(manifest["files"], list) or not isinstance(manifest["directories"], dict) or not isinstance(manifest["entries"], dict):
            raise ValueError
        root = _path(manifest["root"])
        if policy:
            policy.require_file(root)
        records: dict[Path, tuple[bytes, FileMetadata | None]] = {}
        for index, item in enumerate(manifest["files"]):
            path = _path(item["path"])
            if path in records or item["bytes"] != f"{index:04d}.bin":
                raise ValueError
            if policy:
                policy.require_file(path)
            data_path = directory / item["bytes"]
            _deny_links(data_path)
            content = _read_file(data_path, None)[0]
            if hashlib.sha256(content).hexdigest() != item["sha256"]:
                raise ValueError
            metadata = FileMetadata(**item["metadata"]) if item["metadata"] is not None else None
            records[path] = (content, metadata)
        directories = {_path(path): tuple(names) for path, names in manifest["directories"].items()}
        for path, names in directories.items():
            if policy:
                policy.require_directory(path)
            if len(names) != len(set(names)) or any(Path(name).name != name or name in {".", ".."} for name in names):
                raise ValueError
        snapshot = _discover(root, records.__getitem__, directories.__getitem__, policy=policy,
                             entry_is_directory=directories.__contains__,
                             entry_paths={entry: _path(path) for entry, path in manifest["entries"].items()})
        if (set(snapshot.files) != set(records) or snapshot.directories != directories or
                snapshot.entry_paths != {entry: _path(path) for entry, path in manifest["entries"].items()} or
                snapshot.digest != manifest["digest"]):
            raise ValueError
        return _with_state(snapshot, _state_path(root, state_dir or manifest.get("state_dir")))
    except (KeyError, TypeError, ValueError, OSError) as error:
        if isinstance(error, ConfigSetError):
            raise
        raise ConfigSetRecoveryError("Configuration snapshot integrity validation failed") from None


def _assert_current(expected: ConfigSetSnapshot, *, strict_metadata: bool = True) -> ConfigSetSnapshot:
    root_bytes, root_metadata = _read_file(expected.root, expected.policy)
    root_source = expected.files[expected.root]
    if root_bytes != root_source.content:
        raise ConfigSetConflict()
    if strict_metadata and root_source.metadata is not None and root_metadata != root_source.metadata:
        raise ConfigSetConflict()
    current = _capture(expected.root, expected.policy, _snapshot_state(expected), env_vars=expected.env_vars)
    if current.digest != expected.digest:
        raise ConfigSetConflict()
    for path, source in expected.files.items():
        recorded = source.metadata
        actual = current.files[path].metadata
        if recorded is None:
            continue
        if actual is None or (recorded != actual if strict_metadata else recorded.identity() != actual.identity()):
            raise ConfigSetConflict()
    return current


def _write_inplace(path: Path, content: bytes, expected: ConfigFileSnapshot | None,
                   policy: SourcePolicy | None) -> FileMetadata:
    if policy:
        policy.require_file(path)
    _deny_links(path)
    flags = os.O_RDWR | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    flags |= os.O_CREAT | os.O_EXCL if expected is None else 0
    fd = _source_fd(path, flags)
    try:
        if os.fstat(fd).st_nlink != 1:
            raise ConfigSetConflict()
        if expected is None:
            _inherit_owner(fd, path.parent)
        else:
            metadata = FileMetadata.of(os.fstat(fd))
            if metadata != expected.metadata or not stat.S_ISREG(os.fstat(fd).st_mode):
                raise ConfigSetConflict()
        with os.fdopen(fd, "r+b", closefd=False) as stream:
            if expected is not None and stream.read() != expected.content:
                raise ConfigSetConflict()
            stream.seek(0)
            stream.write(content)
            stream.truncate()
            stream.flush()
            os.fsync(fd)
        result = FileMetadata.of(os.fstat(fd))
        if result != FileMetadata.of(path.stat()):
            raise ConfigSetConflict()
        if expected is not None and expected.metadata is not None and result.identity() != expected.metadata.identity():
            raise ConfigSetConflict()
        if expected is None:
            _sync_directory(path.parent)
        return result
    finally:
        os.close(fd)


def _remove_owned(path: Path, expected: ConfigFileSnapshot, policy: SourcePolicy | None) -> None:
    content, metadata = _read_file(path, policy)
    if content != expected.content or metadata != expected.metadata:
        raise ConfigSetConflict()
    with _directory_handle(path.parent) as directory:
        target = path if directory is None else path.name
        info = os.stat(target, dir_fd=directory, follow_symlinks=False)
        if FileMetadata.of(info) != metadata:
            raise ConfigSetConflict()
        os.unlink(target, dir_fd=directory)
        if directory is not None:
            os.fsync(directory)


def _transaction_directory(state_dir: Path, name: object) -> Path:
    if not isinstance(name, str) or not name.startswith("txn-") or len(name) != 36:
        raise ConfigSetRecoveryError("Configuration write intent is invalid")
    try:
        if uuid.UUID(hex=name[4:]).hex != name[4:]:
            raise ValueError
    except ValueError:
        raise ConfigSetRecoveryError("Configuration write intent is invalid") from None
    return state_dir / name


def _finish_intent(state_dir: Path, transaction: Path) -> None:
    import shutil

    (state_dir / "intent.json").unlink()
    _sync_directory(state_dir)
    # Only the just-created transaction directory is removed. User backups are
    # separate, exclusive directories and are never cleaned by this journal.
    shutil.rmtree(transaction)
    _sync_directory(state_dir)


def _load_intent(root: Path, state_dir: Path, policy: SourcePolicy | None
                 ) -> tuple[dict[str, Any], Path, ConfigSetSnapshot, ConfigSetSnapshot]:
    intent = _read_json(state_dir / "intent.json")
    if intent.get("version") != 1 or intent.get("root") != str(root) or intent.get("state_dir") != str(state_dir):
        raise ConfigSetRecoveryError("Configuration write intent belongs to a different source set")
    if intent.get("phase") not in {"writing", "restoring"}:
        raise ConfigSetRecoveryError("Configuration write intent has an invalid phase")
    transaction = _transaction_directory(state_dir, intent.get("transaction"))
    before = load_config_set(transaction / "before", policy=policy, state_dir=state_dir)
    after = load_config_set(transaction / "after", policy=policy, state_dir=state_dir)
    if before.root != root or after.root != root:
        raise ConfigSetRecoveryError("Configuration write intent has inconsistent roots")
    return intent, transaction, before, after


def _recovery_files(
    before: ConfigSetSnapshot, after: ConfigSetSnapshot, intent: Mapping[str, Any],
) -> dict[Path, ConfigFileSnapshot | None]:
    """Prove every current file is a journal-owned before/after state first."""
    actual: dict[Path, ConfigFileSnapshot | None] = {}
    completed = intent.get("completed", {})
    restored = intent.get("restored", {})
    if not isinstance(completed, dict) or not isinstance(restored, dict):
        raise ConfigSetRecoveryError("Configuration write intent is invalid")
    active = intent.get("active")
    for path in set(before.files) | set(after.files):
        if before.policy:
            before.policy.require_file(path)
        _deny_links(path)
        old, new = before.files.get(path), after.files.get(path)
        changed = old is None or new is None or old.content != new.content
        if not path.exists():
            if old is None or (new is None and (str(path) in completed or active == str(path))):
                actual[path] = None
                continue
            raise ConfigSetRecoveryError()
        content, metadata = _read_file(path, before.policy)
        known_before = old is not None and content == old.content and metadata == old.metadata
        restored_metadata = restored.get(str(path))
        if old is not None and content == old.content:
            if restored_metadata is not None:
                try:
                    known_before = metadata == FileMetadata(**restored_metadata)
                except (TypeError, ValueError):
                    raise ConfigSetRecoveryError("Configuration write intent is invalid") from None
            elif intent.get("phase") == "restoring" and active == str(path):
                known_before = old.metadata is not None and metadata.identity() == old.metadata.identity()
        known_after = False
        if changed and new is not None and content == new.content:
            recorded = completed.get(str(path))
            if recorded is not None:
                try:
                    known_after = metadata == FileMetadata(**recorded)
                except (TypeError, ValueError):
                    raise ConfigSetRecoveryError("Configuration write intent is invalid") from None
            elif active == str(path):
                # A crash can follow fsync but precede the next intent update.
                known_after = old is None or (old.metadata is not None and metadata.identity() == old.metadata.identity())
        if not known_before and not known_after:
            raise ConfigSetRecoveryError("A configuration source has third-party or incomplete changes; it was preserved")
        actual[path] = ConfigFileSnapshot(content, {}, metadata)
    # Directory membership must exactly match the files proven above, including
    # new/removal paths. A third-party addition is never erased during recovery.
    for directory in set(before.directories) | set(after.directories):
        baseline = set(before.directories.get(directory, after.directories.get(directory, ())))
        for path, source in actual.items():
            if path.parent == directory:
                if source is None:
                    baseline.discard(path.name)
                else:
                    baseline.add(path.name)
        if set(_members(directory, before.policy)) != baseline:
            raise ConfigSetRecoveryError("Native configuration directory membership changed; it was preserved")
    return actual


def _recover_locked(
    root: Path, state_dir: Path, policy: SourcePolicy | None, *, env_vars: Mapping[str, str] | None = None,
    accept_completed: bool = True,
) -> bool:
    from .config_audit import finish_config_audit

    if not _pending(root, state_dir):
        return False
    try:
        intent, transaction, before, after = _load_intent(root, state_dir, policy)
        actual = _recovery_files(before, after, intent)
        # Startup may accept a fully written set after a crash. A live commit
        # that reports failure must restore before, even if all bytes reached disk.
        after_complete = accept_completed and intent.get("phase") != "restoring" and all(
            (actual[path] is None if path not in after.files else
             actual[path] is not None and actual[path].content == after.files[path].content)
            for path in actual
        )
        if after_complete:
            current = _capture(root, policy, state_dir, env_vars=env_vars)
            if current.digest != after.digest:
                raise ConfigSetRecoveryError()
            if intent.get("audit") is True:
                finish_config_audit(state_dir, transaction.name, "committed")
            _finish_intent(state_dir, transaction)
            return True
        # Persist each restored identity, so recovery itself is restartable.
        intent["phase"] = "restoring"
        intent.setdefault("restored", {})
        _write_json(state_dir / "intent.json", intent)
        order = sorted(actual, key=lambda p: (p == root, os.fspath(p)))
        for path in order:
            current = actual[path]
            target = before.files.get(path)
            if target is not None and current is not None and target.content == current.content:
                continue
            intent["active"] = str(path)
            _write_json(state_dir / "intent.json", intent)
            if target is None:
                if current is not None:
                    _remove_owned(path, current, policy)
            else:
                _write_inplace(path, target.content, current, policy)
            if target is not None:
                _, metadata = _read_file(path, policy)
                intent["restored"][str(path)] = asdict(metadata)
            else:
                intent["restored"][str(path)] = None
            intent["active"] = None
            intent["completed"].pop(str(path), None)
            _write_json(state_dir / "intent.json", intent)
        restored = _capture(root, policy, state_dir, env_vars=env_vars)
        if restored.digest != before.digest:
            raise ConfigSetRecoveryError()
        if intent.get("audit") is True:
            finish_config_audit(state_dir, transaction.name, "rolled_back")
        _finish_intent(state_dir, transaction)
        return True
    except ConfigSetRecoveryError:
        raise
    except Exception:
        raise ConfigSetRecoveryError() from None


def recover_config_set(
    root: Path, *, state_dir: Path | None = None, policy: SourcePolicy | None = None, timeout: float = 10.0,
    env_vars: Mapping[str, str] | None = None,
) -> bool:
    root = _path(root)
    if policy:
        policy.require_file(root)
    state_dir = _state_path(root, state_dir)
    with config_set_lock(root, state_dir=state_dir, timeout=timeout):
        return _recover_locked(root, state_dir, policy, env_vars=env_vars)


def _commit_locked(before: ConfigSetSnapshot, target: ConfigSetSnapshot, *, allow_create: bool,
                   allow_remove: bool = False, strict_metadata: bool = True) -> ConfigSetSnapshot:
    from .config_audit import begin_config_audit, finish_config_audit

    root, state_dir = before.root, _snapshot_state(before)
    if root != target.root or _snapshot_state(target) != state_dir:
        raise ConfigSetError("Configuration candidate belongs to a different file set", code="source_changed")
    if _pending(root, state_dir):
        raise ConfigSetRecoveryError()
    current = _assert_current(before, strict_metadata=strict_metadata)
    if target.digest != _digest(root, target.files, target.directories):
        raise ConfigSetError("Configuration candidate bytes changed after staging", code="source_changed")
    new_paths = set(target.files) - set(current.files)
    removed_paths = set(current.files) - set(target.files)
    if (new_paths and not allow_create) or (removed_paths and not allow_remove):
        raise ConfigSetError("Ordinary saves cannot create or remove source files", code="source_changed")
    for path in set(target.files) | set(current.files):
        if before.policy:
            before.policy.require_file(path)
        _deny_links(path)
    for path in new_paths:
        if path.exists():
            raise ConfigSetConflict("A new configuration target already exists")
    for directory, names in target.directories.items():
        expected = set(names) - {p.name for p in new_paths if p.parent == directory}
        expected |= {p.name for p in removed_paths if p.parent == directory}
        if set(_members(directory, before.policy)) != expected:
            raise ConfigSetConflict()
    changed = [path for path in target.files if path not in current.files or
               target.files[path].content != current.files[path].content]
    if not changed and not removed_paths and current.digest == target.digest:
        return current
    transaction = state_dir / f"txn-{uuid.uuid4().hex}"
    _private_directory(transaction, exclusive=True)
    try:
        save_config_set(current, transaction / "before")
        save_config_set(target, transaction / "after")
        begin_config_audit(state_dir, transaction.name, current, target)
    except Exception:
        import shutil

        shutil.rmtree(transaction)
        raise
    intent: dict[str, Any] = {
        "version": 1, "root": str(root), "state_dir": str(state_dir), "transaction": transaction.name,
        "phase": "writing", "active": None, "completed": {}, "audit": True,
    }
    try:
        _write_json(state_dir / "intent.json", intent)
    except Exception:
        if _pending(root, state_dir):
            raise ConfigSetRecoveryError() from None
        import shutil

        shutil.rmtree(transaction)
        finish_config_audit(state_dir, transaction.name, "rejected")
        raise
    try:
        # Externals first, root last, deletions after the root has stopped
        # referring to them. The lock still covers the entire disk operation.
        for path in sorted(changed, key=lambda p: (p == root, os.fspath(p))):
            intent["active"] = str(path)
            _write_json(state_dir / "intent.json", intent)
            metadata = _write_inplace(path, target.files[path].content, current.files.get(path), before.policy)
            intent["completed"][str(path)] = asdict(metadata)
            intent["active"] = None
            _write_json(state_dir / "intent.json", intent)
        for path in sorted(removed_paths, key=os.fspath):
            intent["active"] = str(path)
            _write_json(state_dir / "intent.json", intent)
            _remove_owned(path, current.files[path], before.policy)
            intent["completed"][str(path)] = None
            intent["active"] = None
            _write_json(state_dir / "intent.json", intent)
        committed = _capture(root, before.policy, state_dir, env_vars=before.env_vars)
        if committed.digest != target.digest:
            raise ConfigSetConflict()
        # Recheck every written identity and unchanged source before declaring
        # success; a non-cooperating editor must not be silently overwritten.
        for path, source in committed.files.items():
            recorded = intent["completed"].get(str(path))
            expected = FileMetadata(**recorded) if recorded is not None else current.files[path].metadata
            if source.metadata != expected:
                raise ConfigSetConflict()
        finish_config_audit(state_dir, transaction.name, "committed")
        _finish_intent(state_dir, transaction)
        return committed
    except Exception:
        try:
            _recover_locked(root, state_dir, before.policy, env_vars=before.env_vars, accept_completed=False)
        except ConfigSetError:
            raise ConfigSetRecoveryError() from None
        raise


def commit_config_set(
    before: ConfigSetSnapshot, candidate: ConfigSetSnapshot, *, state_dir: Path | None = None,
    timeout: float = 10.0, allow_create: bool = False,
) -> ConfigSetSnapshot:
    state_dir = _snapshot_state(before, state_dir)
    with config_set_lock(before.root, state_dir=state_dir, timeout=timeout):
        return _commit_locked(before, candidate, allow_create=allow_create)


def restore_config_set(
    backup: ConfigSetSnapshot, expected: ConfigSetSnapshot, *, state_dir: Path | None = None,
    timeout: float = 10.0,
) -> ConfigSetSnapshot:
    """Restore only against a complete recorded after-set, never a fresh guess."""
    state_dir = _snapshot_state(expected, state_dir)
    target = replace(backup, policy=expected.policy, state_dir=state_dir)
    with config_set_lock(expected.root, state_dir=state_dir, timeout=timeout):
        return _commit_locked(expected, target, allow_create=True, allow_remove=True, strict_metadata=False)
