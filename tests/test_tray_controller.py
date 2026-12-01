import hashlib
import logging
import subprocess
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import Mock

import httpx
import pytest

from launcher import tray_app
from launcher.controller import ControllerError, LocalApiClient, WorkbenchController
from launcher.logging_config import SafeAccessLogFilter, configure_logging


def health(proof=None, ollama_state="offline", ollama_owned=False, can_restart=False):
    return {
        "app": True,
        "service": "local-ai-workbench",
        "version": "1.3.0",
        "controller_proof": proof,
        "ollama_status": {
            "state": ollama_state,
            "connected": ollama_state in {"connected", "no_models"},
            "model_count": 1 if ollama_state == "connected" else 0,
            "owned": ollama_owned,
            "management": "managed" if ollama_owned else (
                "external" if ollama_state in {"connected", "no_models"} else "none"
            ),
            "can_restart": can_restart,
        },
    }


class FakeProcess:
    def __init__(self):
        self.returncode = None
        self.stdout = []
        self.terminated = False
        self.killed = False

    def poll(self):
        return self.returncode

    def wait(self, timeout=None):
        if self.returncode is None:
            raise subprocess.TimeoutExpired("backend", timeout)
        return self.returncode

    def terminate(self):
        self.terminated = True
        self.returncode = 0

    def kill(self):
        self.killed = True
        self.returncode = -9


class FakeApi:
    def __init__(self, current_health=None, health_error=False):
        self.current_health = current_health
        self.health_error = health_error
        self.process = None
        self.shutdown_tokens = []
        self.start_calls = 0
        self.restart_calls = 0
        self.closed = False

    def health(self):
        if self.health_error:
            raise OSError("offline")
        return self.current_health

    def shutdown_backend(self, token):
        self.shutdown_tokens.append(token)
        if self.process:
            self.process.returncode = 0
        return {"status": "shutting_down"}

    def start_ollama(self):
        self.start_calls += 1
        return {"state": "starting", "owned": True}

    def restart_ollama(self):
        self.restart_calls += 1
        return {"state": "starting", "owned": True}

    def close(self):
        self.closed = True


class FakeClock:
    def __init__(self):
        self.now = 0.0

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


@pytest.fixture
def logger():
    result = logging.getLogger("test.tray.controller")
    result.handlers.clear()
    result.addHandler(logging.NullHandler())
    return result


def controller(tmp_path, logger, api, **kwargs):
    python = tmp_path / ".venv" / "Scripts" / "python.exe"
    python.parent.mkdir(parents=True)
    python.touch()
    return WorkbenchController(
        tmp_path,
        logger,
        tmp_path / "launcher.log",
        api=api,
        thread_starter=lambda *_args, **_kwargs: None,
        **kwargs,
    )


def test_cold_start_waits_for_identity_then_opens_browser(tmp_path, logger):
    api = FakeApi(health_error=True)
    process = FakeProcess()
    api.process = process
    opened = []

    def popen(_command, **options):
        token = options["env"]["LAI_CONTROLLER_TOKEN"]
        api.health_error = False
        api.current_health = health(hashlib.sha256(token.encode()).hexdigest())
        return process

    app = controller(
        tmp_path,
        logger,
        api,
        popen=popen,
        port_in_use=lambda: False,
        browser_open=opened.append,
    )

    assert app.start_backend(open_browser=True) == "started"
    assert opened == ["http://127.0.0.1:8000"]
    assert app.snapshot().backend_owned is True


def test_existing_backend_is_used_but_not_owned(tmp_path, logger):
    api = FakeApi(health())
    opened = []
    popen = Mock()
    app = controller(
        tmp_path, logger, api, popen=popen,
        port_in_use=lambda: True, browser_open=opened.append,
    )

    assert app.start_backend(open_browser=True) == "existing"
    assert app.snapshot().can_stop_backend is False
    assert opened
    popen.assert_not_called()


def test_unrelated_process_on_port_is_never_terminated(tmp_path, logger):
    api = FakeApi(health_error=True)
    popen = Mock()
    app = controller(tmp_path, logger, api, popen=popen, port_in_use=lambda: True)

    with pytest.raises(ControllerError, match="Port 8000"):
        app.start_backend()

    popen.assert_not_called()
    assert app.stop_backend() is False


def test_verified_foreign_http_service_is_the_only_port_conflict(tmp_path, logger):
    api = FakeApi({"service": "some-other-application"})
    app = controller(tmp_path, logger, api, port_in_use=lambda: True)

    snapshot = app.snapshot()

    assert snapshot.workbench_state == "port_conflict"
    assert snapshot.can_start_backend is False
    assert "not Local AI Workbench" in snapshot.detail


def test_unverified_busy_port_is_temporarily_unavailable_not_conflict(tmp_path, logger):
    api = FakeApi(health_error=True)
    app = controller(tmp_path, logger, api, port_in_use=lambda: True)

    snapshot = app.snapshot()

    assert snapshot.workbench_state == "temporarily_unavailable"
    assert snapshot.workbench_label == "Workbench: Temporarily unavailable"
    assert snapshot.can_start_backend is False


def test_transient_health_failure_uses_recent_recognized_state(tmp_path, logger):
    api = FakeApi(health(ollama_state="connected"))
    clock = FakeClock()
    app = controller(
        tmp_path,
        logger,
        api,
        port_in_use=lambda: True,
        monotonic=clock.monotonic,
    )
    assert app.snapshot().workbench_state == "running_external"

    api.health_error = True
    delayed = app.snapshot()

    assert delayed.workbench_state == "running_external"
    assert delayed.workbench_label == "Workbench: Running (health delayed)"
    assert delayed.ollama_label == "Ollama: Connected - external"
    assert delayed.can_restart_ollama is False

    clock.now = 7.0
    expired = app.snapshot()
    assert expired.workbench_state == "temporarily_unavailable"
    assert expired.workbench_state != "port_conflict"


def test_live_owned_backend_is_not_spawned_twice_while_starting(tmp_path, logger):
    api = FakeApi(health_error=True)
    process = FakeProcess()
    popen = Mock()
    app = controller(
        tmp_path, logger, api, popen=popen, port_in_use=lambda: False,
    )
    app._backend_process = process
    app._controller_token = "owned-token"

    assert app.snapshot().workbench_state == "starting"
    assert app.start_backend() == "starting"
    popen.assert_not_called()


def test_health_timeout_stops_only_owned_backend(tmp_path, logger):
    api = FakeApi(health_error=True)
    process = FakeProcess()
    api.process = process
    clock = FakeClock()
    app = controller(
        tmp_path,
        logger,
        api,
        popen=lambda *_args, **_kwargs: process,
        port_in_use=lambda: False,
        sleep=clock.sleep,
        monotonic=clock.monotonic,
        startup_timeout=0.5,
    )

    with pytest.raises(ControllerError, match="startup timeout"):
        app.start_backend()

    assert api.shutdown_tokens
    assert process.returncode == 0


def test_stop_and_restart_backend_uses_owned_handles(tmp_path, logger):
    api = FakeApi(health_error=True)
    processes = []

    def popen(_command, **options):
        process = FakeProcess()
        processes.append(process)
        api.process = process
        token = options["env"]["LAI_CONTROLLER_TOKEN"]
        api.health_error = False
        api.current_health = health(hashlib.sha256(token.encode()).hexdigest())
        return process

    app = controller(
        tmp_path, logger, api, popen=popen, port_in_use=lambda: False,
    )

    assert app.start_backend() == "started"
    assert app.stop_backend() is True
    api.health_error = True
    assert app.start_backend() == "started"
    assert len(processes) == 2
    assert len(api.shutdown_tokens) == 1


def test_ollama_actions_respect_ownership(tmp_path, logger):
    api = FakeApi(health(ollama_state="offline"))
    app = controller(tmp_path, logger, api, port_in_use=lambda: True)

    assert app.start_ollama()["state"] == "starting"
    assert api.start_calls == 1
    with pytest.raises(ControllerError, match="does not own Ollama"):
        app.restart_ollama()

    api.current_health = health(
        ollama_state="connected", ollama_owned=True, can_restart=True
    )
    assert app.restart_ollama()["state"] == "starting"
    assert api.restart_calls == 1


def test_external_and_managed_ollama_are_labeled_and_gated(tmp_path, logger):
    api = FakeApi(health(ollama_state="connected"))
    app = controller(tmp_path, logger, api, port_in_use=lambda: True)

    external = app.snapshot()
    assert external.ollama_label == "Ollama: Connected - external"
    assert external.can_restart_ollama is False
    assert "externally managed" in external.detail

    api.current_health = health(
        ollama_state="connected", ollama_owned=True, can_restart=True
    )
    managed = app.snapshot()
    assert managed.ollama_label == "Ollama: Connected - managed"
    assert managed.can_restart_ollama is True


def test_view_logs_opens_rotating_log_file(tmp_path, logger):
    opened = []
    log_path = tmp_path / "logs" / "launcher.log"
    app = WorkbenchController(
        tmp_path,
        logger,
        log_path,
        api=FakeApi(health_error=True),
        path_open=opened.append,
    )

    app.view_logs()

    assert log_path.is_file()
    assert opened == [str(log_path)]


def test_exit_closes_api_and_owned_backend(tmp_path, logger):
    api = FakeApi(health_error=True)
    process = FakeProcess()
    api.process = process

    def popen(_command, **options):
        token = options["env"]["LAI_CONTROLLER_TOKEN"]
        api.health_error = False
        api.current_health = health(hashlib.sha256(token.encode()).hexdigest())
        return process

    app = controller(
        tmp_path, logger, api, popen=popen, port_in_use=lambda: False,
    )
    app.start_backend()

    app.close()

    assert process.returncode == 0
    assert api.closed is True


@pytest.mark.parametrize("operation,expected", [
    ("tray-exit", "stopped"), ("backend-stop", "stopped"), ("reuse-and-restart", "running_owned"),
])
def test_lifecycle_completes_while_status_session_is_pending(tmp_path, logger, monkeypatch, operation, expected):
    backend = FakeProcess()
    external_ollama = FakeProcess()
    proof = "fixture-proof"
    requests = []

    def handle(request):
        path = request.url.path
        requests.append(path)
        if path == "/api/ready":
            if backend.poll() is not None:
                return httpx.Response(503)
            return httpx.Response(200, json={
                "app": True, "service": "local-ai-workbench", "ready": True, "controller_proof": proof,
            })
        if path == "/api/local-session":
            return httpx.Response(200, json={"csrf_token": "fixture-session"})
        if path == "/api/health":
            assert request.headers["x-csrf-token"] == "fixture-session"
            return httpx.Response(200, json=health(
                ollama_state="connected" if external_ollama.poll() is None else "offline",
            ))
        if path == "/api/internal/controller/shutdown":
            assert request.headers["x-workbench-controller"] == "fixture-controller"
            backend.returncode = 0
            return httpx.Response(200, json={"status": "shutting_down"})
        pytest.fail(f"Unexpected synthetic request: {path}")

    api = LocalApiClient()
    api.client.close()
    api.client = httpx.Client(transport=httpx.MockTransport(handle))
    spawn = Mock()
    app = controller(tmp_path, logger, api, popen=spawn, port_in_use=lambda: backend.poll() is None)
    app._backend_process = backend
    app._controller_token = "fixture-controller"
    app._controller_proof = proof
    tray = tray_app.TrayApplication.__new__(tray_app.TrayApplication)
    tray.controller = app
    tray.instance_lock = Mock()
    tray.icon = Mock()
    tray.stop_event = threading.Event()
    waiting = threading.Event()
    resume = threading.Event()
    normal_session = api._session_headers

    def gated_session():
        if threading.current_thread().name.startswith("WorkbenchStatusTest"):
            waiting.set()
            assert resume.wait(10), "test did not release status polling"
            # Fixed fixture headers let the old implementation unwind cleanly
            # after the regression fails, without leaving a blocked thread.
            return {"X-CSRF-Token": "fixture-session"}
        return normal_session()

    monkeypatch.setattr(api, "_session_headers", gated_session)

    def lifecycle():
        if operation == "tray-exit":
            tray._exit()
        elif operation == "backend-stop":
            assert app.stop_backend() is True
        else:
            assert app.start_backend() == "existing"
            with pytest.raises(ControllerError, match="does not own Ollama"):
                app.restart_ollama()

    try:
        with (
            ThreadPoolExecutor(max_workers=1, thread_name_prefix="WorkbenchStatusTest") as poll,
            ThreadPoolExecutor(max_workers=1) as action,
        ):
            pending = poll.submit(app.snapshot)
            try:
                assert waiting.wait(5), "status poll never reached its session request"
                action.submit(lifecycle).result(timeout=3)
            finally:
                resume.set()
            during_overlap = pending.result(timeout=5)
        final = app.snapshot()
        assert during_overlap.workbench_state == final.workbench_state == expected
        assert not final.can_restart_ollama
        assert external_ollama.poll() is None and not external_ollama.terminated and not external_ollama.killed
        assert not backend.terminated and not backend.killed
        spawn.assert_not_called()
        assert requests.count("/api/internal/controller/shutdown") == (operation != "reuse-and-restart")
        assert not any(path.startswith("/api/ollama/") for path in requests)
        if operation == "tray-exit":
            assert tray.stop_event.is_set() and api.client.is_closed
            tray.instance_lock.release.assert_called_once()
            tray.icon.stop.assert_called_once()
        else:
            assert not api.client.is_closed
    finally:
        api.close()


def test_rotating_logging_writes_without_sensitive_content(tmp_path):
    logger, log_path = configure_logging(tmp_path)
    logger.info("launcher started")
    for handler in logger.handlers:
        handler.flush()

    assert "launcher started" in log_path.read_text(encoding="utf-8")


def test_access_log_filter_drops_only_successful_health_and_redacts_queries():
    log_filter = SafeAccessLogFilter()
    successful_health = logging.LogRecord(
        "uvicorn.access", logging.INFO, "", 0,
        '%s - "%s %s HTTP/%s" %d',
        (("127.0.0.1", 50000), "GET", "/api/health?probe=secret", "1.1", 200),
        None,
    )
    failed_health = logging.LogRecord(
        "uvicorn.access", logging.INFO, "", 0,
        '%s - "%s %s HTTP/%s" %d',
        (("127.0.0.1", 50000), "GET", "/api/health?probe=secret", "1.1", 503),
        None,
    )
    secured_action = logging.LogRecord(
        "uvicorn.access", logging.INFO, "", 0,
        '%s - "%s %s HTTP/%s" %d',
        (("127.0.0.1", 50000), "POST", "/api/ollama/start?token=secret", "1.1", 403),
        None,
    )

    assert log_filter.filter(successful_health) is False
    assert log_filter.filter(failed_health) is True
    assert log_filter.filter(secured_action) is True
    assert "secret" not in failed_health.getMessage()
    assert "secret" not in secured_action.getMessage()
    assert "503" in failed_health.getMessage()
    assert "403" in secured_action.getMessage()


def test_runtime_failure_does_not_change_backend_identity_or_ownership(tmp_path, logger):
    api = FakeApi({"app": True, "service": "local-ai-workbench", "ready": True, "controller_proof": "proof"})
    api.ollama_status = Mock(side_effect=TimeoutError("slow Ollama"))
    app = controller(tmp_path, logger, api, port_in_use=lambda: True)
    app._backend_process = FakeProcess()
    app._controller_token = "secret"
    app._controller_proof = "proof"
    snapshot = app.snapshot()
    assert snapshot.workbench_state == "running_owned"
    assert snapshot.ollama_state == "temporarily_unavailable"
    assert snapshot.can_open and snapshot.can_stop_backend
    assert not snapshot.can_start_backend and not snapshot.can_restart_ollama


def test_runtime_transitions_never_classify_workbench_as_offline(tmp_path, logger):
    api = FakeApi({"app": True, "service": "local-ai-workbench", "ready": True})
    api.ollama_status = Mock()
    app = controller(tmp_path, logger, api, port_in_use=lambda: True)
    for state in ("connected", "offline", "starting", "temporarily_unavailable", "connected"):
        api.ollama_status.return_value = {"state": state, "owned": False}
        snapshot = app.snapshot()
        assert snapshot.workbench_state == "running_external"
        assert snapshot.ollama_state == state
        assert snapshot.can_open and not snapshot.can_stop_backend and not snapshot.can_restart_ollama


def test_cold_start_checks_only_independent_identity(tmp_path, logger):
    api = FakeApi(health_error=True)
    api.ollama_status = Mock(side_effect=AssertionError("Startup must not wait for Ollama"))
    process = FakeProcess()
    def popen(command, **options):
        api.health_error = False
        api.current_health = {
            "app": True, "service": "local-ai-workbench", "ready": True,
            "controller_proof": hashlib.sha256(options["env"]["LAI_CONTROLLER_TOKEN"].encode()).hexdigest(),
        }
        return process
    app = controller(tmp_path, logger, api, popen=popen, port_in_use=lambda: False)
    assert app.start_backend() == "started"
    api.ollama_status.assert_not_called()


def test_ready_access_logs_are_suppressed_but_failures_are_kept():
    log_filter = SafeAccessLogFilter()
    for status in (200, 503):
        record = logging.LogRecord("uvicorn.access", logging.INFO, "", 0, '%s %s %s %s %s', (("127.0.0.1", 1), "GET", "/api/ready?token=secret", "1.1", status), None)
        assert log_filter.filter(record) is (status != 200)
        assert "secret" not in record.getMessage()
