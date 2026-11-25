#!/opt/chtholly/.venv/bin/python
"""Apply authorized native configuration sets, without locking across Bot stop."""

from __future__ import annotations

import argparse
import json
import logging
import os
import re
import stat
import subprocess
import time
from collections.abc import Mapping
from datetime import UTC, datetime
from http.cookies import SimpleCookie
from pathlib import Path, PurePosixPath
from uuid import uuid4
import urllib.error
import urllib.request

from utils.webui_config_core import validate_config
from utils.webui_config_core.file_set import (
    HASH_SCOPE, ConfigSetSnapshot, SourcePolicy, capture_config_set,
    load_config_set, recover_config_set, restore_config_set, save_config_set,
)
from utils.webui_config_core.templates import expand_environment_template

CONFIG_PATH = Path("/opt/chtholly/entari.yml")
MANAGED_PATH = Path("/etc/chtholly/config-files.json")
STATE_DIR = Path("/var/lib/chtholly-config-apply")
RUNTIME_DIR = Path("/run/chtholly-config-apply")
LAST_GOOD_PATH = STATE_DIR / "last-good.json"
STATUS_PATH = STATE_DIR / "status.json"
PUBLIC_STATUS_PATH = RUNTIME_DIR / "status.json"
REQUEST_PATH = RUNTIME_DIR / "restart.request"
SYSTEMD_DIR = Path("/etc/systemd/system")
CONFIG_SET_STATE_DIR = Path("/var/lib/chtholly-config-set")
LOCK_PATH = RUNTIME_DIR / "apply.lock"
SERVICE_NAME = "chtholly.service"
API_URL = "http://127.0.0.1:8120"
CGROUP_ROOT = Path("/sys/fs/cgroup")
SYSTEMCTL_TIMEOUT = 45
SYSTEMCTL_QUERY_TIMEOUT = 5
MAX_STOP_TIMEOUT = 120
STOP_WAIT_MARGIN = 15
NATIVE_APPLY_TIMEOUT = 90
LOGGER = logging.getLogger("chtholly-config-apply")
_WEBUI_SESSION = ""


class _NoApiRedirects(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise urllib.error.URLError("Controller API redirects are not allowed")


_API_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoApiRedirects())


def require_linux_root() -> None:
    if os.name != "posix" or not hasattr(os, "geteuid") or os.geteuid() != 0:
        raise RuntimeError("The configuration controller requires Linux root")


def bot_gid() -> int:
    import grp

    return grp.getgrnam("chtholly").gr_gid


def atomic_write(path: Path, data: bytes, *, mode: int = 0o600, gid: int = 0) -> None:
    temporary = path.parent / f".{path.name}.{uuid4().hex}.tmp"
    try:
        with temporary.open("xb") as stream:
            os.fchmod(stream.fileno(), mode)
            os.fchown(stream.fileno(), 0, gid)
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        descriptor = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
    finally:
        temporary.unlink(missing_ok=True)


def _trusted_path(path: Path, *, directory: bool = False) -> None:
    info = path.lstat()
    regular = stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode)
    if not regular or info.st_uid != 0 or info.st_mode & 0o022:
        raise ValueError("The managed configuration authorization must be root-owned and not writable by others")


def load_policy() -> SourcePolicy:
    # Neither browser payloads nor the Bot may grant root another path. Check
    # every containing directory so a trusted-looking file cannot be swapped.
    _trusted_path(MANAGED_PATH)
    for parent in MANAGED_PATH.parents:
        _trusted_path(parent, directory=True)
    document = json.loads(MANAGED_PATH.read_bytes())
    if not isinstance(document, dict) or set(document) != {"root", "files", "directories"}:
        raise ValueError("Invalid managed configuration authorization")
    if document["root"] != str(CONFIG_PATH):
        raise ValueError("Managed root does not match the controller root")

    def paths(key: str) -> frozenset[Path]:
        values = document[key]
        if not isinstance(values, list) or any(not isinstance(item, str) for item in values):
            raise ValueError("Invalid managed configuration paths")
        result = frozenset(Path(item) for item in values)
        if len(result) != len(values) or any(
            not item.is_absolute() or item.resolve() != item or re.search(r"[\s%\\]", str(item))
            for item in result
        ):
            raise ValueError("Managed configuration paths must be unique, canonical systemd-safe paths")
        return result

    policy = SourcePolicy(paths("files"), paths("directories"))
    if CONFIG_PATH not in policy.allowed_files:
        raise ValueError("The managed root is not authorized")
    return policy


def current_set(policy: SourcePolicy) -> ConfigSetSnapshot:
    return capture_config_set(CONFIG_PATH, policy=policy, state_dir=CONFIG_SET_STATE_DIR)


def record_status(result: str, candidate: ConfigSetSnapshot | None, request_id: str | None,
                  *, reason: str = "", application_mode: str = "restart") -> None:
    payload = {
        "updated_at": datetime.now(UTC).isoformat(), "result": result,
        "candidate_sha256": candidate.digest if candidate is not None else None,
        "hash_scope": HASH_SCOPE, "request_id": request_id,
        "reason": reason, "application_mode": application_mode,
    }
    data = json.dumps(payload, separators=(",", ":")).encode()
    atomic_write(STATUS_PATH, data)
    atomic_write(PUBLIC_STATUS_PATH, data, mode=0o640, gid=bot_gid())


def read_stable_candidate(policy: SourcePolicy) -> ConfigSetSnapshot:
    time.sleep(2)
    previous = current_set(policy)
    for _ in range(8):
        time.sleep(0.5)
        current = current_set(policy)
        if current.digest == previous.digest:
            return current
        previous = current
    raise RuntimeError("Configuration set did not become stable")


def take_restart_request() -> str | None:
    with REQUEST_PATH.open("r+b") as stream:
        request = stream.read(65)
        if not request:
            return None
        stream.seek(0)
        stream.truncate()
        stream.flush()
        os.fsync(stream.fileno())
    return request.decode("ascii") if re.fullmatch(rb"[0-9a-f]{32}", request) else None


def run_systemctl(*arguments: str, timeout: float = SYSTEMCTL_TIMEOUT) -> bool:
    try:
        result = subprocess.run(
            ["/usr/bin/systemctl", *arguments, SERVICE_NAME], check=False,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=timeout,
        )
    except (OSError, subprocess.TimeoutExpired):
        LOGGER.error("Service operation failed or timed out: %s", arguments[0])
        return False
    return result.returncode == 0


def service_properties() -> dict[str, str] | None:
    properties = ("ActiveState", "SubState", "MainPID", "ControlPID", "Job", "ControlGroup", "TimeoutStopUSec")
    try:
        result = subprocess.run(
            ["/usr/bin/systemctl", "show", "--all", "--property=" + ",".join(properties), SERVICE_NAME],
            check=False, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True,
            timeout=SYSTEMCTL_QUERY_TIMEOUT,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    values = dict(line.split("=", 1) for line in result.stdout.splitlines() if "=" in line)
    return values if result.returncode == 0 and all(key in values for key in properties) else None


def stop_wait_timeout(value: str) -> float | None:
    units = {"us": 0.000001, "ms": 0.001, "s": 1, "min": 60, "h": 3600}
    token = r"([0-9]+(?:\.[0-9]+)?)(us|ms|s|min|h)"
    if re.fullmatch(r"(?:" + token + r"\s*)+", value) is None:
        return None
    seconds = sum(float(number) * units[unit] for number, unit in re.findall(token, value))
    return seconds + STOP_WAIT_MARGIN if 0 < seconds <= MAX_STOP_TIMEOUT else None


def service_quiescent(properties: Mapping[str, str]) -> bool:
    if ((properties["ActiveState"], properties["SubState"]) not in (("inactive", "dead"), ("failed", "failed"))
            or properties["MainPID"] != "0" or properties["ControlPID"] != "0" or properties["Job"] not in ("", "0")):
        return False
    control_group = properties["ControlGroup"]
    if not control_group:
        return True
    group_path = PurePosixPath(control_group)
    if not group_path.is_absolute() or group_path == PurePosixPath("/") or ".." in group_path.parts:
        return False
    group = CGROUP_ROOT / control_group.lstrip("/")
    try:
        events = dict(line.split() for line in (group / "cgroup.events").read_text().splitlines())
        return events.get("populated") == "0"
    except FileNotFoundError:
        try:
            group.stat()
        except FileNotFoundError:
            return True
        except OSError:
            return False
        return False
    except (OSError, ValueError):
        return False


def stop_service() -> bool:
    properties = service_properties()
    timeout = stop_wait_timeout(properties["TimeoutStopUSec"]) if properties is not None else None
    if timeout is None:
        return False
    stopped = run_systemctl("stop", timeout=timeout)
    properties = service_properties()
    if properties is None or not service_quiescent(properties):
        return False
    if not stopped:
        LOGGER.warning("Service stop reported failure, but the unit is fully stopped")
    return True


def _authenticate_webui() -> str:
    config = current_set(load_policy()).effective.get("plugins", {})
    webui = config.get("entari_plugin_webui", config.get("webui"))
    reference = webui.get("password") if isinstance(webui, Mapping) else None
    password = expand_environment_template(reference, os.environ) if isinstance(reference, str) else None
    if not password:
        raise ValueError("Controller requires the configured WebUI password environment reference")
    request = urllib.request.Request(
        API_URL + "/api/auth/login", data=json.dumps({"password": password}).encode(),
        headers={"Content-Type": "application/json", "Origin": API_URL}, method="POST",
    )
    with _API_OPENER.open(request, timeout=3) as response:
        result = json.load(response)
        cookie = SimpleCookie()
        for header in response.headers.get_all("Set-Cookie", []):
            cookie.load(header)
    session = cookie.get("webui_sid")
    if not isinstance(result, dict) or result.get("success") is not True or session is None:
        raise ValueError("WebUI authentication did not establish a session")
    if re.fullmatch(r"[A-Za-z0-9_-]{16,128}", session.value) is None:
        raise ValueError("WebUI returned an invalid session identifier")
    return session.value


def request_json(path: str) -> Mapping[str, object]:
    global _WEBUI_SESSION

    def fetch():
        headers = {"Cookie": f"webui_sid={_WEBUI_SESSION}"} if _WEBUI_SESSION else {}
        with _API_OPENER.open(urllib.request.Request(API_URL + path, headers=headers), timeout=2) as response:
            return json.load(response)

    try:
        result = fetch()
    except urllib.error.HTTPError as error:
        if error.code != 401:
            raise
        _WEBUI_SESSION = _authenticate_webui()
        result = fetch()
    if not isinstance(result, dict):
        raise ValueError("API response must be an object")
    return result


def runtime_health_status() -> tuple[bool, Mapping[str, object] | None]:
    try:
        if not run_systemctl("is-active", "--quiet", timeout=SYSTEMCTL_QUERY_TIMEOUT):
            return False, None
        healthy = request_json("/api/health").get("status") == "ok"
        return healthy, request_json("/api/config-apply/status")
    except (OSError, ValueError, urllib.error.URLError):
        return False, None


def required_plugins(candidate: ConfigSetSnapshot) -> set[str]:
    validate_config(candidate.effective, os.environ)
    required = {"llm", "webui_config_apply"}
    for key, value in candidate.effective.get("plugins", {}).items():
        if key.startswith(("$", "~", "?")):
            continue
        if isinstance(value, Mapping) and (value.get("$disable") or value.get("$optional")):
            continue
        required.add("$" if key.startswith(".") else key)
    return required


def status_ready(status: Mapping[str, object], expected: str, required: set[str], *, require_synced: bool = False) -> bool:
    keys = status.get("loaded_config_keys")
    if status.get("success") is not True or status.get("hash_scope") != HASH_SCOPE:
        return False
    if require_synced and (status.get("saved_sha256") != expected or status.get("in_sync") is not True):
        return False
    return (status.get("running_sha256") == expected and isinstance(keys, list)
            and all(isinstance(key, str) for key in keys) and required.issubset(keys))


def wait_for_health(candidate: ConfigSetSnapshot, required: set[str], policy: SourcePolicy, timeout: float = 90) -> bool:
    deadline = time.monotonic() + timeout
    consecutive = 0
    while time.monotonic() < deadline:
        if current_set(policy).digest != candidate.digest:
            return False
        healthy, status = runtime_health_status()
        ready = healthy and status is not None and status_ready(status, candidate.digest, required, require_synced=True)
        consecutive = consecutive + 1 if ready else 0
        if consecutive >= 5:
            return True
        time.sleep(1)
    return False


def already_applied(candidate: ConfigSetSnapshot, required: set[str], policy: SourcePolicy) -> bool:
    deadline = time.monotonic() + NATIVE_APPLY_TIMEOUT
    consecutive = 0
    while current_set(policy).digest == candidate.digest:
        healthy, status = runtime_health_status()
        if status is None or status.get("saved_sha256") != candidate.digest or status.get("hash_scope") != HASH_SCOPE:
            return False
        application = status.get("last_application")
        if isinstance(application, Mapping) and application.get("candidate_sha256") == candidate.digest:
            if application.get("result") == "applying" and application.get("mode") == "hot_reload":
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return False
                consecutive = 0
                time.sleep(min(1, remaining))
                continue
            if application.get("result") != "applied":
                return False
        if not healthy or not status_ready(status, candidate.digest, required, require_synced=True):
            return False
        consecutive += 1
        if consecutive >= 5:
            return current_set(policy).digest == candidate.digest
        time.sleep(1)
    return False


def promote(candidate: ConfigSetSnapshot) -> None:
    directory = STATE_DIR / "snapshots" / uuid4().hex
    directory.parent.mkdir(mode=0o700, exist_ok=True)
    save_config_set(candidate, directory)
    atomic_write(LAST_GOOD_PATH, json.dumps({"snapshot": directory.name, "hash_scope": HASH_SCOPE}).encode())


def load_last_good(policy: SourcePolicy) -> ConfigSetSnapshot:
    pointer = json.loads(LAST_GOOD_PATH.read_bytes())
    name = pointer.get("snapshot") if isinstance(pointer, dict) else None
    if not isinstance(name, str) or re.fullmatch(r"[0-9a-f]{32}", name) is None or pointer.get("hash_scope") != HASH_SCOPE:
        raise ValueError("The complete last-good baseline is unavailable")
    return load_config_set(STATE_DIR / "snapshots" / name, policy=policy, state_dir=CONFIG_SET_STATE_DIR)


def restore_last_good(failed: ConfigSetSnapshot, last_good: ConfigSetSnapshot, request_id: str | None,
                      policy: SourcePolicy, *, reason: str, rejected: bool) -> bool:
    save_config_set(failed, STATE_DIR / ("failed-" + uuid4().hex))
    record_status("restarting", failed, request_id, reason=reason)
    # No configuration-set lock spans this stop. Shutdown can finish its own CAS.
    if not stop_service():
        record_status("rollback_failed", failed, request_id, reason="Bot could not be stopped for recovery")
        return False
    try:
        restored = restore_config_set(last_good, failed)
    except Exception:
        # In particular do not queue then overwrite a third-party edit. Leave it
        # in place, fail closed, and require a deliberate operator decision.
        record_status("rollback_failed", failed, request_id, reason="Recovery conflicts with a newer configuration set")
        return False
    record_status("verifying", failed, request_id, reason=reason)
    if not run_systemctl("start") or not wait_for_health(restored, required_plugins(restored), policy):
        record_status("rollback_failed", failed, request_id, reason="Previous configuration did not recover")
        return False
    record_status("rejected" if rejected else "rolled_back", failed, request_id, reason=reason)
    return True


def apply_candidate(candidate: ConfigSetSnapshot, last_good: ConfigSetSnapshot, request_id: str | None,
                    policy: SourcePolicy) -> bool:
    try:
        required = required_plugins(candidate)
    except ValueError:
        return restore_last_good(candidate, last_good, request_id, policy,
                                 reason="Saved configuration failed validation", rejected=True)
    if candidate.digest != last_good.digest or request_id:
        record_status("checking", candidate, request_id)
    if not request_id and already_applied(candidate, required, policy):
        if candidate.digest == last_good.digest:
            # Our own rollback write retriggers the watcher. Do not erase the
            # useful failed-and-restored explanation with an unchanged notice.
            if not STATUS_PATH.is_file():
                record_status("unchanged", candidate, request_id)
            return True
        promote(candidate)
        record_status("applied", candidate, request_id, application_mode="hot_reload")
        return True
    record_status("restarting", candidate, request_id)
    if not stop_service():
        record_status("rollback_failed", candidate, request_id, reason="Bot could not be stopped")
        return False
    # A newer complete set written while stop was settling wins, never the stale
    # pre-stop snapshot. Validate it before starting; no stale memory is written.
    candidate = current_set(policy)
    try:
        required = required_plugins(candidate)
    except ValueError:
        return restore_last_good(candidate, last_good, request_id, policy,
                                 reason="Saved configuration failed validation", rejected=True)
    record_status("verifying", candidate, request_id)
    started = run_systemctl("start")
    verified = started and wait_for_health(candidate, required, policy)
    if current_set(policy).digest != candidate.digest:
        return True
    if not verified:
        return restore_last_good(candidate, last_good, request_id, policy,
                                 reason="Saved configuration failed runtime readiness verification", rejected=False)
    promote(candidate)
    record_status("applied", candidate, request_id)
    return True


def sync_systemd(policy: SourcePolicy) -> None:
    """Explicit root administration: derive all permissions from one allowlist."""
    files = sorted(str(path) for path in policy.allowed_files)
    watches = sorted({*files, *(str(path) for path in policy.allowed_directories)})
    blocks = {
        "chtholly-config-apply.path": "[Path]\nPathModified=\n" + "".join(f"PathModified={path}\n" for path in watches)
            + f"PathModified={REQUEST_PATH}\n",
        "chtholly-config-apply.service": "[Service]\n" + "".join(f"ReadWritePaths={path}\n" for path in files),
        SERVICE_NAME: "[Service]\n" + "".join(f"ReadWritePaths={path}\n" for path in files),
    }
    for unit, content in blocks.items():
        directory = SYSTEMD_DIR / (unit + ".d")
        directory.mkdir(mode=0o755, parents=True, exist_ok=True)
        atomic_write(directory / "40-config-files.conf", content.encode(), mode=0o644)
    subprocess.run(["/usr/bin/systemctl", "daemon-reload"], check=True, timeout=SYSTEMCTL_TIMEOUT)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    action = parser.add_mutually_exclusive_group()
    action.add_argument("--sync-systemd", action="store_true")
    action.add_argument("--recover-only", action="store_true")
    action.add_argument("--initialize-baseline", action="store_true")
    args = parser.parse_args(argv)
    require_linux_root()
    policy = load_policy()
    if args.sync_systemd:
        sync_systemd(policy)
        return 0
    recover_config_set(CONFIG_PATH, policy=policy, state_dir=CONFIG_SET_STATE_DIR)
    if args.recover_only:
        current_set(policy)
        return 0
    if args.initialize_baseline:
        candidate = current_set(policy)
        if not wait_for_health(candidate, required_plugins(candidate), policy):
            raise RuntimeError("The initial complete baseline is not running and healthy")
        promote(candidate)
        record_status("applied", candidate, None)
        return 0
    import fcntl

    with LOCK_PATH.open("a+b") as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        while True:
            request_id = take_restart_request()
            last_good = load_last_good(policy)
            candidate = read_stable_candidate(policy)
            if not apply_candidate(candidate, last_good, request_id, policy):
                return 1
            if current_set(policy).digest != load_last_good(policy).digest:
                continue
            return 0


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="[%(name)s] %(message)s")
    try:
        raise SystemExit(main())
    except Exception as exc:
        LOGGER.error("Configuration application failed (%s)", type(exc).__name__)
        try:
            record_status("rollback_failed", None, None, reason="Configuration controller failed; running baseline unverified")
        except OSError:
            LOGGER.error("Configuration status could not be written")
        raise SystemExit(1) from None
