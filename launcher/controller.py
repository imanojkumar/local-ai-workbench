import hashlib
import os
import secrets
import socket
import subprocess
import threading
import time
import webbrowser
from dataclasses import dataclass
from pathlib import Path

import httpx
from app.runtime_paths import is_frozen
from app.external_process import open_external


WORKBENCH_URL = "http://127.0.0.1:8000"
WORKBENCH_SERVICE = "local-ai-workbench"


class ControllerError(RuntimeError):
    pass


@dataclass(frozen=True)
class BackendProbe:
    recognized: bool
    port_in_use: bool
    owned: bool
    health: dict | None = None
    error: str = ""
    foreign: bool = False
    transient: bool = False


@dataclass(frozen=True)
class RuntimeSnapshot:
    workbench_state: str
    workbench_label: str
    ollama_state: str
    ollama_label: str
    backend_owned: bool
    ollama_owned: bool
    can_open: bool
    can_start_backend: bool
    can_stop_backend: bool
    can_start_ollama: bool
    can_restart_ollama: bool
    detail: str = ""


class LocalApiClient:
    def __init__(self, base_url=WORKBENCH_URL, timeout=2.0):
        self.base_url = base_url.rstrip("/")
        self.client = httpx.Client(timeout=timeout, follow_redirects=False, trust_env=False)
        self._request_lock = threading.RLock()
        self._status_lock = threading.RLock()
        self._identity_lock = threading.RLock()

    def health(self):
        with self._identity_lock:
            response = self.client.get(f"{self.base_url}/api/ready")
            if response.status_code == 404:
                # Recognize an older external Workbench without taking ownership.
                response = self.client.get(f"{self.base_url}/api/health")
            response.raise_for_status()
            try:
                payload = response.json()
            except ValueError:
                return {"_invalid_response": True}
            return payload if isinstance(payload, dict) else {"_invalid_response": True}

    def ollama_status(self):
        # Fetch the session before taking the status lock. Close takes the
        # request lock first, and slow status reads need only the status lock.
        headers = self._session_headers()
        with self._status_lock:
            response = self.client.get(f"{self.base_url}/api/health", headers=headers)
            response.raise_for_status()
            runtime = response.json().get("ollama_status")
            if not isinstance(runtime, dict):
                raise ValueError("Invalid Ollama status response")
            return runtime

    def _session_headers(self):
        with self._request_lock:
            session = self.client.get(f"{self.base_url}/api/local-session")
            session.raise_for_status()
            return {"Origin": self.base_url, "X-CSRF-Token": session.json()["csrf_token"]}

    def _ollama_action(self, action):
        with self._request_lock:
            response = self.client.post(
                f"{self.base_url}/api/ollama/{action}",
                headers=self._session_headers(),
            )
            response.raise_for_status()
            return response.json()

    def start_ollama(self):
        return self._ollama_action("start")

    def restart_ollama(self):
        return self._ollama_action("restart")

    def shutdown_backend(self, controller_token):
        with self._request_lock:
            response = self.client.post(
                f"{self.base_url}/api/internal/controller/shutdown",
                headers={"X-Workbench-Controller": controller_token},
            )
            response.raise_for_status()
            return response.json()

    def close(self):
        # When draining all HTTP operations, keep request -> status -> identity.
        with self._request_lock, self._status_lock, self._identity_lock:
            self.client.close()


def is_port_in_use(host="127.0.0.1", port=8000):
    try:
        with socket.create_connection((host, port), timeout=0.35):
            return True
    except OSError:
        return False


class WorkbenchController:
    def __init__(
        self,
        root,
        logger,
        log_path,
        api=None,
        popen=None,
        port_in_use=None,
        browser_open=None,
        path_open=None,
        sleep=None,
        monotonic=None,
        thread_starter=None,
        startup_timeout=15.0,
        health_grace_seconds=6.0,
    ):
        self.root = Path(root).resolve()
        self.frozen = is_frozen()
        self.python = (self.root / "LocalAIWorkbenchBackend.exe" if self.frozen
                       else self.root / ".venv" / "Scripts" / "python.exe")
        self.logger = logger
        self.log_path = Path(log_path)
        self.api = api or LocalApiClient()
        self._popen = popen or subprocess.Popen
        self._port_in_use = port_in_use or is_port_in_use
        self._browser_open = browser_open or (lambda url: open_external(webbrowser.open, url))
        self._path_open = path_open or (lambda path: open_external(os.startfile, path))
        self._sleep = sleep or time.sleep
        self._monotonic = monotonic or time.monotonic
        self._thread_starter = thread_starter or self._start_thread
        self.startup_timeout = startup_timeout
        self.health_grace_seconds = health_grace_seconds
        self._lock = threading.RLock()
        self._probe_lock = threading.RLock()
        self._backend_process = None
        self._controller_token = ""
        self._controller_proof = ""
        self._stopping = False
        self._last_error = ""
        self._backend_ready = False
        self._last_good_health = None
        self._last_good_owned = False
        self._last_good_at = None

    @staticmethod
    def _start_thread(target, args=(), name="WorkbenchWorker"):
        thread = threading.Thread(target=target, args=args, name=name, daemon=True)
        thread.start()
        return thread

    def _owns_live_process(self):
        return (
            self._backend_process is not None
            and self._backend_process.poll() is None
            and bool(self._controller_token)
        )

    def probe_backend(self):
        with self._probe_lock:
            owned_process = self._owns_live_process()
            try:
                health = self.api.health()
            except Exception as exc:
                port_busy = self._port_in_use()
                now = self._monotonic()
                cache_is_fresh = (
                    port_busy
                    and self._last_good_health is not None
                    and self._last_good_at is not None
                    and now - self._last_good_at <= self.health_grace_seconds
                )
                if cache_is_fresh:
                    return BackendProbe(
                        recognized=True,
                        port_in_use=True,
                        owned=owned_process and self._last_good_owned,
                        health=self._last_good_health,
                        error="Workbench health check is temporarily delayed.",
                        transient=True,
                    )
                return BackendProbe(
                    recognized=False,
                    port_in_use=port_busy,
                    owned=owned_process,
                    error=(
                        "Port 8000 is accepting connections, but Workbench identity "
                        "could not be verified."
                        if port_busy
                        else str(exc)
                    ),
                    transient=port_busy or owned_process,
                )

            recognized = (
                health.get("app") is True
                and health.get("service") == WORKBENCH_SERVICE
                and (health.get("ready") is True or isinstance(health.get("ollama_status"), dict))
            )
            if not recognized:
                return BackendProbe(
                    recognized=False,
                    port_in_use=True,
                    owned=False,
                    health=health,
                    error="Port 8000 is serving an application that is not Local AI Workbench.",
                    foreign=True,
                )

            owned = (
                owned_process
                and health.get("controller_proof") == self._controller_proof
            )
            self._last_good_health = health
            self._last_good_owned = owned
            self._last_good_at = self._monotonic()
            if owned:
                self._backend_ready = True
            return BackendProbe(
                recognized=True,
                port_in_use=True,
                owned=owned,
                health=health,
            )

    def snapshot(self):
        if self._stopping:
            return RuntimeSnapshot(
                "stopping", "Workbench: Stopping", "unknown", "Ollama: Unknown",
                True, False, False, False, False, False, False,
            )
        observed_process = self._backend_process
        probe = self.probe_backend()
        if observed_process is not None and self._backend_process is None and not self._last_error:
            return RuntimeSnapshot(
                "stopped", "Workbench: Stopped", "unknown", "Ollama: Unknown",
                False, False, False, True, False, False, False,
            )
        if probe.recognized:
            workbench_state = "running_owned" if probe.owned else "running_external"
            workbench_label = (
                "Workbench: Running (health delayed)"
                if probe.transient
                else "Workbench: Running"
            )
            details = []
            if not probe.owned:
                details.append("Existing Workbench is not owned by this tray.")
            if probe.transient:
                details.append(probe.error)
            runtime = probe.health.get("ollama_status")
            if not isinstance(runtime, dict):
                try:
                    runtime = self.api.ollama_status()
                except Exception:
                    # Runtime failure must never invalidate Workbench identity.
                    runtime = {"state": "temporarily_unavailable", "owned": False}
            if self._stopping or (probe.owned and not self._owns_live_process()):
                return RuntimeSnapshot(
                    "stopping" if self._stopping else "stopped",
                    "Workbench: Stopping" if self._stopping else "Workbench: Stopped",
                    "unknown", "Ollama: Unknown", self._stopping, False, False,
                    not self._stopping, False, False, False,
                )
            ollama_state = runtime.get("state", "offline")
            ollama_owned = bool(runtime.get("owned"))
            management = runtime.get("management") or (
                "managed" if ollama_owned else "external"
            )
            connected_labels = {
                "connected": f"Ollama: Connected - {management}",
                "no_models": f"Ollama: Connected - {management} (no models)",
            }
            labels = {
                "starting": "Ollama: Starting",
                "error": "Ollama: Error",
                "offline": "Ollama: Offline",
                "temporarily_unavailable": "Ollama: Temporarily unavailable",
                "health_delayed": "Ollama: Health check delayed",
                "model_loading": "Ollama: Preparing model",
                "generating": "Ollama: Generating",
            }
            ollama_label = connected_labels.get(
                ollama_state, labels.get(ollama_state, "Ollama: Unknown")
            )
            if management == "external" and ollama_state in {"connected", "no_models", "health_delayed", "model_loading", "generating"}:
                details.append("Ollama is externally managed; restart is unavailable.")
            if runtime.get("error"):
                details.append(runtime["error"])
            return RuntimeSnapshot(
                workbench_state=workbench_state,
                workbench_label=workbench_label,
                ollama_state=ollama_state,
                ollama_label=ollama_label,
                backend_owned=probe.owned,
                ollama_owned=ollama_owned,
                can_open=True,
                can_start_backend=False,
                can_stop_backend=probe.owned,
                can_start_ollama=ollama_state in {"offline", "error"},
                can_restart_ollama=bool(runtime.get("can_restart")) and ollama_owned,
                detail=" ".join(details),
            )

        if probe.foreign:
            return RuntimeSnapshot(
                "port_conflict", "Workbench: Port conflict", "unknown", "Ollama: Unknown",
                False, False, False, False, False, False, False,
                probe.error or "Port 8000 is occupied by another application.",
            )

        if probe.transient:
            starting = probe.owned and self._owns_live_process() and not self._backend_ready and not self._stopping
            return RuntimeSnapshot(
                "starting" if starting else "temporarily_unavailable",
                "Workbench: Starting" if starting else "Workbench: Temporarily unavailable",
                "unknown", "Ollama: Unknown",
                probe.owned, False, False, False, probe.owned, False, False,
                probe.error,
            )

        state = "error" if self._last_error else "stopped"
        return RuntimeSnapshot(
            state,
            "Workbench: Error - View Logs" if self._last_error else "Workbench: Stopped",
            "unknown",
            "Ollama: Unknown",
            False,
            False,
            False,
            True,
            False,
            False,
            False,
            self._last_error,
        )

    def _read_backend_output(self, process):
        stream = getattr(process, "stdout", None)
        if stream is None:
            return
        try:
            for line in stream:
                line = line.rstrip()
                if line:
                    self.logger.info("backend %s", line)
        except Exception:
            self.logger.exception("Backend log reader failed")

    def _monitor_backend(self, process):
        try:
            exit_code = process.wait()
        except Exception:
            self.logger.exception("Backend monitor failed")
            return
        with self._lock:
            if self._backend_process is process:
                if not self._stopping:
                    self._last_error = (
                        f"Workbench backend exited unexpectedly (exit code {exit_code}). "
                        "Open View Logs for the startup or runtime traceback."
                    )
                    self.logger.error(self._last_error)
                self._backend_process = None
                self._controller_token = ""
                self._controller_proof = ""
                self._backend_ready = False
                self._last_good_health = None
                self._last_good_owned = False
                self._last_good_at = None

    def start_backend(self, open_browser=False):
        with self._lock:
            probe = self.probe_backend()
            if probe.recognized:
                self.logger.info("Using an existing Workbench backend")
                if open_browser:
                    self._browser_open(WORKBENCH_URL)
                return "existing"
            if probe.owned:
                self.logger.info("Owned Workbench backend is still starting")
                return "starting"
            if probe.port_in_use:
                self._last_error = probe.error or "Port 8000 is occupied."
                self.logger.error(self._last_error)
                raise ControllerError(self._last_error)
            if not self.python.is_file():
                self._last_error = (f"Packaged backend was not found: {self.python}" if self.frozen
                                    else f"Virtual-environment Python was not found: {self.python}")
                self.logger.error(self._last_error)
                raise ControllerError(self._last_error)

            token = secrets.token_urlsafe(32)
            proof = hashlib.sha256(token.encode("utf-8")).hexdigest()
            environment = os.environ.copy()
            environment["LAI_CONTROLLER_TOKEN"] = token
            if self.frozen:
                environment["PYINSTALLER_RESET_ENVIRONMENT"] = "1"
            creation_flags = (
                getattr(subprocess, "CREATE_NO_WINDOW", 0)
                | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
            )
            command = ([str(self.python)] if self.frozen else
                       [str(self.python), "-m", "launcher.backend_runner"])
            self.logger.info("Starting owned Workbench backend")
            try:
                process = self._popen(
                    command,
                    cwd=str(self.root),
                    env=environment,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    bufsize=1,
                    shell=False,
                    creationflags=creation_flags,
                )
            except OSError as exc:
                self._last_error = f"Workbench backend could not start: {exc}"
                self.logger.exception(self._last_error)
                raise ControllerError(self._last_error) from exc

            self._backend_process = process
            self._controller_token = token
            self._controller_proof = proof
            self._stopping = False
            self._last_error = ""
            self._backend_ready = False
            self._thread_starter(
                self._read_backend_output, (process,), "WorkbenchBackendLog"
            )
            self._thread_starter(
                self._monitor_backend, (process,), "WorkbenchBackendMonitor"
            )

        deadline = self._monotonic() + self.startup_timeout
        while self._monotonic() < deadline:
            if process.poll() is not None:
                self._last_error = (
                    f"Workbench backend exited during startup (exit code {process.returncode}). "
                    "Open View Logs for the startup traceback."
                )
                raise ControllerError(self._last_error)
            probe = self.probe_backend()
            if probe.recognized and probe.owned:
                self._backend_ready = True
                self.logger.info("Workbench backend is ready")
                if open_browser:
                    self._browser_open(WORKBENCH_URL)
                return "started"
            self._sleep(0.25)

        timeout_error = "Workbench backend did not become ready before the startup timeout."
        self._last_error = timeout_error
        self.logger.error(timeout_error)
        self.stop_backend()
        self._last_error = timeout_error
        raise ControllerError(timeout_error)

    def stop_backend(self, graceful_timeout=8.0):
        with self._lock:
            process = self._backend_process
            token = self._controller_token
            if process is None or process.poll() is not None or not token:
                return False
            self._stopping = True
            self.logger.info("Stopping owned Workbench backend")
            try:
                self.api.shutdown_backend(token)
            except Exception as exc:
                self.logger.warning("Graceful backend shutdown request failed: %s", exc)

            try:
                process.wait(timeout=graceful_timeout)
            except subprocess.TimeoutExpired:
                self.logger.warning("Owned backend did not stop gracefully; terminating it")
                process.terminate()
                try:
                    process.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    self.logger.error("Owned backend required forced termination")
                    process.kill()
                    process.wait(timeout=3)

            if self._backend_process is process:
                self._backend_process = None
                self._controller_token = ""
                self._controller_proof = ""
                self._backend_ready = False
                self._last_good_health = None
                self._last_good_owned = False
                self._last_good_at = None
            self._stopping = False
            self._last_error = ""
            self.logger.info("Owned Workbench backend stopped")
            return True

    def open_workbench(self):
        if not self.probe_backend().recognized:
            raise ControllerError("Workbench is not running.")
        self._browser_open(WORKBENCH_URL)

    def start_ollama(self):
        if not self.probe_backend().recognized:
            raise ControllerError("Start the Workbench backend before starting Ollama.")
        result = self.api.start_ollama()
        if result.get("state") == "error":
            self.logger.error("Ollama startup failed: %s", result.get("error", "unknown error"))
        else:
            self.logger.info("Ollama startup requested")
        return result

    def restart_ollama(self):
        snapshot = self.snapshot()
        if not snapshot.can_restart_ollama:
            raise ControllerError(
                "Restart is disabled because this Workbench session does not own Ollama."
            )
        result = self.api.restart_ollama()
        if result.get("state") == "error":
            self.logger.error("Ollama restart failed: %s", result.get("error", "unknown error"))
        else:
            self.logger.info("Workbench-owned Ollama restart requested")
        return result

    def view_logs(self):
        self.log_path.parent.mkdir(parents=True, exist_ok=True)
        self.log_path.touch(exist_ok=True)
        self._path_open(str(self.log_path))

    def close(self):
        self.stop_backend()
        self.api.close()
