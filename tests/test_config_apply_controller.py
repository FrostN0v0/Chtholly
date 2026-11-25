"""Whole-set controller contracts at portable OS and service boundaries."""

import json
from types import SimpleNamespace
from pathlib import Path
from importlib.util import module_from_spec, spec_from_file_location

import pytest

from utils.webui_config_core.file_set import HASH_SCOPE, ConfigSetError, SourcePolicy, config_set_lock


@pytest.fixture
def controller(tmp_path, monkeypatch):
    # Importing the controller must not import grp/fcntl on Windows. Linux-only
    # work happens behind the explicit root entry and normal OS functions.
    path = Path(__file__).resolve().parents[1] / "scripts" / "chtholly_config_apply.py"
    spec = spec_from_file_location("_config_apply_controller_test", path)
    module = module_from_spec(spec)
    spec.loader.exec_module(module)
    state_dir = tmp_path / "controller"
    state_dir.mkdir()
    source_dir = tmp_path / "configuration"
    source_dir.mkdir()
    journal = tmp_path / "journal"
    monkeypatch.setenv("CHTHOLLY_CONFIG_SET_STATE_DIR", str(journal))
    for name, target in {
        "CONFIG_PATH": tmp_path / "entari.json",
        "MANAGED_PATH": tmp_path / "managed.json",
        "LAST_GOOD_PATH": state_dir / "last-good.json",
        "STATUS_PATH": state_dir / "status.json",
        "PUBLIC_STATUS_PATH": state_dir / "public-status.json",
        "CONFIG_SET_STATE_DIR": journal,
        "STATE_DIR": state_dir,
        "SYSTEMD_DIR": tmp_path / "systemd",
        "CGROUP_ROOT": tmp_path / "cgroups",
    }.items():
        monkeypatch.setattr(module, name, target)
    monkeypatch.setattr(module, "bot_gid", lambda: 0)
    monkeypatch.setattr(module, "atomic_write", lambda target, data, **options: target.write_bytes(data))
    extra = source_dir / "llm.json"
    policy = SourcePolicy(frozenset({module.CONFIG_PATH, extra}), frozenset({source_dir}))
    monkeypatch.setattr(module, "load_policy", lambda: policy)
    module.CONFIG_PATH.write_text(json.dumps({"plugins": {"$files": [str(source_dir)], "webui_config_apply": {}}}))

    def write_model(model):
        extra.write_text(json.dumps({"models": [{"name": model}]}))
        return module.current_set(policy)

    old = write_model("old")
    module.promote(old)
    candidate = write_model("candidate")
    group = module.CGROUP_ROOT / "test.service"
    group.mkdir(parents=True)
    (group / "cgroup.events").write_text("populated 1\n")
    state = SimpleNamespace(
        module=module, policy=policy, old=old, candidate=candidate,
        extra=extra, write_model=write_model, running=candidate.digest,
        active=True, health="ok", status_calls=0, operations=[], sleeps=[],
        now=0.0, last_application=None, status_filter=None, after_stop=None,
        start_results=[], stop_duration=0, stop_returncode=0, stop_overrides={},
        stop_populated=False, show_timeout=False, show_returncode=0,
        group=group, unit={"ActiveState": "active", "SubState": "running", "MainPID": "100",
                           "ControlPID": "0", "Job": "", "ControlGroup": "/test.service", "TimeoutStopUSec": "1min 30s"},
    )

    def systemctl(command, *, timeout, **options):
        operation = command[1]
        if operation == "show":
            if state.show_timeout:
                raise module.subprocess.TimeoutExpired(command, timeout)
            return module.subprocess.CompletedProcess(command, state.show_returncode,
                stdout="\n".join(f"{key}={value}" for key, value in state.unit.items()))
        if operation == "daemon-reload":
            state.operations.append(operation)
            return module.subprocess.CompletedProcess(command, 0)
        assert command[-1] == module.SERVICE_NAME
        state.operations.append(operation)
        if operation == "is-active":
            return module.subprocess.CompletedProcess(command, 0 if state.active else 3)
        if operation == "stop":
            # The controller's separate apply lock may span stop. The set write
            # lock must be free so native shutdown/bind can complete its CAS.
            with config_set_lock(module.CONFIG_PATH, state_dir=journal, timeout=0.1):
                pass
            state.unit.update(ActiveState="deactivating", SubState="stop-sigterm", Job="17")
            if state.stop_duration > timeout:
                state.now += timeout
                raise module.subprocess.TimeoutExpired(command, timeout)
            state.now += state.stop_duration
            state.active = False
            state.unit.update(ActiveState="inactive", SubState="dead", MainPID="0", ControlPID="0", Job="")
            state.unit.update(state.stop_overrides)
            (group / "cgroup.events").write_text(f"populated {int(state.stop_populated)}\n")
            if state.after_stop is not None:
                state.after_stop()
            return module.subprocess.CompletedProcess(command, state.stop_returncode)
        assert operation == "start"
        assert module.service_quiescent(state.unit)
        started = state.start_results.pop(0) if state.start_results else True
        if started:
            state.active = True
            state.running = module.current_set(policy).digest
            state.last_application = None
            state.unit.update(ActiveState="active", SubState="running", MainPID="101")
            group.mkdir(parents=True, exist_ok=True)
            (group / "cgroup.events").write_text("populated 1\n")
        return module.subprocess.CompletedProcess(command, 0 if started else 1)

    def request_json(path):
        if path == "/api/health":
            return {"status": state.health}
        assert path == "/api/config-apply/status"
        state.status_calls += 1
        saved = module.current_set(policy).digest
        status = {"success": True, "hash_scope": HASH_SCOPE, "running_sha256": state.running,
                  "saved_sha256": saved, "in_sync": state.running == saved,
                  "loaded_config_keys": ["llm", "webui_config_apply"]}
        if state.last_application is not None:
            status["last_application"] = dict(state.last_application)
        if state.status_filter is not None:
            state.status_filter(status)
        return status

    def sleep(seconds):
        state.sleeps.append(seconds)
        state.now += seconds

    monkeypatch.setattr(module.subprocess, "run", systemctl)
    state.real_request_json = module.request_json
    monkeypatch.setattr(module, "request_json", request_json)
    monkeypatch.setattr(module.time, "sleep", sleep)
    monkeypatch.setattr(module.time, "monotonic", lambda: state.now)
    state.apply = lambda request=None: module.apply_candidate(candidate, old, request, policy)
    state.status = lambda: json.loads(module.STATUS_PATH.read_bytes())
    return state


def test_external_only_native_save_promotes_whole_set_after_five_checks(controller):
    state = controller
    main = state.module.CONFIG_PATH.read_bytes()
    assert state.apply()
    assert state.status_calls == 5
    assert state.sleeps == [1] * 4
    assert "stop" not in state.operations
    assert state.module.load_last_good(state.policy).digest == state.candidate.digest
    assert state.module.CONFIG_PATH.read_bytes() == main
    assert state.status()["hash_scope"] == HASH_SCOPE
    assert state.status()["application_mode"] == "hot_reload"


@pytest.mark.parametrize("duration", [70, 90])
def test_long_stop_keeps_set_lock_available_and_starts_only_quiescent_unit(controller, duration):
    state = controller
    state.stop_duration = duration
    assert state.apply("a" * 32)
    assert state.operations[:2] == ["stop", "start"]
    assert state.now == duration + 4
    assert state.running == state.candidate.digest


@pytest.mark.parametrize("returncode", [0, 1])
@pytest.mark.parametrize(("overrides", "populated"), [
    ({"ActiveState": "deactivating", "SubState": "stop-sigterm"}, False),
    ({"MainPID": "100"}, False), ({"ControlPID": "101"}, False),
    ({"Job": "18"}, False), ({}, True),
])
def test_stop_result_does_not_substitute_for_quiescence(controller, returncode, overrides, populated):
    state = controller
    state.stop_returncode = returncode
    state.stop_overrides = overrides
    state.stop_populated = populated
    assert not state.apply("b" * 32)
    assert state.operations == ["stop"]
    assert state.module.current_set(state.policy).digest == state.candidate.digest
    assert state.status()["result"] == "rollback_failed"


def test_failed_systemd_stop_job_is_safe_only_after_all_processes_are_gone(controller):
    state = controller
    state.stop_returncode = 1
    state.stop_overrides = {"ActiveState": "failed", "SubState": "failed"}
    assert state.apply("c" * 32)
    assert state.operations[:2] == ["stop", "start"]


@pytest.mark.parametrize("timeout", ["infinity", "0s", "121s", "3min", "invalid"])
def test_unbounded_stop_timeout_fails_without_start_or_source_write(controller, timeout):
    state = controller
    state.unit["TimeoutStopUSec"] = timeout
    assert not state.apply("d" * 32)
    assert state.operations == []
    assert state.module.current_set(state.policy).digest == state.candidate.digest


def test_unfinished_stop_never_starts_or_replaces_configuration(controller):
    state = controller
    state.stop_duration = 150
    assert not state.apply("e" * 32)
    assert state.now == 105
    assert state.operations == ["stop"]
    assert state.module.load_last_good(state.policy).digest == state.old.digest


def test_external_edit_during_stop_supersedes_stale_candidate(controller):
    state = controller
    newer = None

    def update():
        nonlocal newer
        newer = state.write_model("newer")

    state.after_stop = update
    assert state.apply("f" * 32)
    assert state.running == newer.digest
    assert state.module.load_last_good(state.policy).digest == newer.digest
    assert state.status()["candidate_sha256"] == newer.digest


def test_failed_candidate_restores_complete_baseline(controller):
    state = controller
    state.start_results = [False, True]
    assert state.apply("1" * 32)
    assert state.operations == ["stop", "start", "stop", "start", *(["is-active"] * 5)]
    assert state.module.current_set(state.policy).digest == state.old.digest
    assert state.running == state.old.digest
    assert state.status()["result"] == "rolled_back"


def test_third_party_write_during_recovery_is_preserved_and_start_refused(controller):
    state = controller
    state.start_results = [False]
    stops = 0
    newer = None

    def update_during_recovery():
        nonlocal stops, newer
        stops += 1
        if stops == 2:
            newer = state.write_model("third-party")

    state.after_stop = update_during_recovery
    assert not state.apply("2" * 32)
    assert state.module.current_set(state.policy).digest == newer.digest
    assert state.operations.count("start") == 1
    assert state.module.load_last_good(state.policy).digest == state.old.digest
    assert state.status()["result"] == "rollback_failed"


def test_native_application_wait_is_bounded_and_pending_is_not_applied(controller):
    state = controller
    state.running = state.old.digest
    state.last_application = {"result": "applying", "candidate_sha256": state.candidate.digest, "mode": "hot_reload"}
    assert state.apply()
    assert state.now == state.module.NATIVE_APPLY_TIMEOUT + 4
    assert state.operations.count("start") == 1


@pytest.mark.parametrize("defect", ["wrong_scope", "missing_saved", "unsynced", "missing_plugin", "stale_running"])
def test_untrusted_runtime_status_cannot_promote_candidate(controller, defect):
    state = controller

    def damage(status):
        if "start" in state.operations:
            return
        if defect == "wrong_scope":
            status["hash_scope"] = "main-file-only"
        elif defect == "missing_saved":
            status.pop("saved_sha256")
        elif defect == "unsynced":
            status["in_sync"] = False
        elif defect == "missing_plugin":
            status["loaded_config_keys"] = ["llm"]
        else:
            status["running_sha256"] = state.old.digest

    state.status_filter = damage
    assert state.apply()
    assert state.operations.count("start") == 1
    assert state.status()["application_mode"] == "restart"


def test_browser_files_cannot_expand_root_authorization(controller):
    state = controller
    document = json.loads(state.module.CONFIG_PATH.read_bytes())
    outside = state.module.CONFIG_PATH.parent / "not-authorized.json"
    outside.write_text("{}")
    document["plugins"]["$files"].append(str(outside))
    state.module.CONFIG_PATH.write_text(json.dumps(document))
    with pytest.raises(ConfigSetError) as error:
        state.module.current_set(state.policy)
    assert error.value.code == "unauthorized_source"


def test_sync_systemd_derives_watches_and_exact_mounts_from_same_allowlist(controller):
    state = controller
    module = state.module
    module.sync_systemd(state.policy)
    watcher = (module.SYSTEMD_DIR / "chtholly-config-apply.path.d" / "40-config-files.conf").read_text()
    for path in state.policy.allowed_files | state.policy.allowed_directories:
        assert f"PathModified={path}\n" in watcher
    for unit in (module.SERVICE_NAME, "chtholly-config-apply.service"):
        content = (module.SYSTEMD_DIR / (unit + ".d") / "40-config-files.conf").read_text()
        for path in state.policy.allowed_files:
            assert f"ReadWritePaths={path}\n" in content
        for directory in state.policy.allowed_directories:
            assert f"ReadWritePaths={directory}\n" not in content
    assert state.operations == ["daemon-reload"]


def test_managed_authorization_rejects_non_root_or_writable_file(controller, monkeypatch):
    module = controller.module
    monkeypatch.setattr(Path, "lstat", lambda self: SimpleNamespace(st_mode=0o100660, st_uid=0))
    with pytest.raises(ValueError):
        module._trusted_path(module.MANAGED_PATH)
    monkeypatch.setattr(Path, "lstat", lambda self: SimpleNamespace(st_mode=0o100600, st_uid=1000))
    with pytest.raises(ValueError):
        module._trusted_path(module.MANAGED_PATH)


def test_newer_save_during_health_verification_is_not_rolled_back_or_promoted_as_old(controller):
    state = controller
    newer = None

    def replace_during_probe(status):
        nonlocal newer
        if newer is None:
            newer = state.write_model("during-verification")
            state.running = newer.digest

    state.status_filter = replace_during_probe
    assert state.apply("3" * 32)
    assert state.module.current_set(state.policy).digest == newer.digest
    assert state.module.load_last_good(state.policy).digest == state.old.digest
    assert state.operations.count("stop") == 1


def test_controller_authenticates_secure_loopback_cookie_and_renews_after_restart(controller, monkeypatch):
    from http.server import BaseHTTPRequestHandler, HTTPServer
    from threading import Thread

    state = controller
    module = state.module
    document = json.loads(module.CONFIG_PATH.read_bytes())
    document["plugins"]["webui"] = {"password": "${{ env.CONTROLLER_TEST_PASSWORD }}"}
    module.CONFIG_PATH.write_text(json.dumps(document))
    monkeypatch.setenv("CONTROLLER_TEST_PASSWORD", "isolated-not-a-real-password")
    session = {"token": "a" * 32, "logins": 0, "requests": []}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            pass

        def do_GET(self):
            session["requests"].append(self.headers.get("Cookie"))
            if self.headers.get("Cookie") != "webui_sid=" + session["token"]:
                self.send_response(401)
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b'{"success":true}')

        def do_POST(self):
            assert self.path == "/api/auth/login"
            payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            assert payload == {"password": "isolated-not-a-real-password"}
            assert self.headers.get("Origin") == module.API_URL
            session["logins"] += 1
            self.send_response(200)
            self.send_header("Set-Cookie", f"webui_sid={session['token']}; Secure; HttpOnly; SameSite=Strict; Path=/")
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b'{"success":true}')

    server = HTTPServer(("127.0.0.1", 0), Handler)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    monkeypatch.setattr(module, "API_URL", f"http://127.0.0.1:{server.server_port}")
    try:
        assert state.real_request_json("/api/config-apply/status")["success"] is True
        session["token"] = "b" * 32
        assert state.real_request_json("/api/config-apply/status")["success"] is True
        assert session["logins"] == 2
        assert session["requests"] == [None, "webui_sid=" + "a" * 32, "webui_sid=" + "a" * 32, "webui_sid=" + "b" * 32]
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_watcher_retrigger_after_rollback_retains_failed_and_restored_explanation(controller):
    state = controller
    state.start_results = [False, True]
    assert state.apply("4" * 32)
    previous = state.module.STATUS_PATH.read_bytes()
    restored = state.module.current_set(state.policy)
    baseline = state.module.load_last_good(state.policy)
    assert state.module.apply_candidate(restored, baseline, None, state.policy)
    assert state.module.STATUS_PATH.read_bytes() == previous
    assert state.status()["result"] == "rolled_back"
