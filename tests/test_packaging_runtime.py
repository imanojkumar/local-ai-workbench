import asyncio
import hashlib
import logging
import os
import sys
from pathlib import Path
from unittest.mock import Mock

import pytest

from app import runtime_paths
from app.external_process import external_environment
from launcher.controller import ControllerError, WorkbenchController
from launcher.portable_diagnostics import offline_api_checks, verify_runtime


def frozen(monkeypatch, tmp_path):
    bundle = tmp_path / "Portable folder" / "_internal"
    bundle.mkdir(parents=True)
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "_MEIPASS", str(bundle), raising=False)
    monkeypatch.setattr(sys, "executable", str(bundle.parent / "LocalAIWorkbench.exe"))
    return bundle


def test_frozen_paths_separate_resources_executables_and_writes(monkeypatch, tmp_path):
    bundle = frozen(monkeypatch, tmp_path)
    local = tmp_path / "User profile" / "Local"
    monkeypatch.setenv("LOCALAPPDATA", str(local))
    assert runtime_paths.resource_root() == bundle
    assert runtime_paths.application_dir() == bundle.parent
    assert runtime_paths.user_data_dir() == local / "LocalAIWorkbench"
    assert not runtime_paths.user_data_dir().is_relative_to(bundle.parent)


def test_relative_user_directory_does_not_write_in_application(monkeypatch):
    monkeypatch.setenv("LOCALAPPDATA", ".")
    assert runtime_paths.user_data_dir().is_absolute()
    assert runtime_paths.user_data_dir().is_relative_to(Path.home())


def test_external_environment_preserves_model_location_and_removes_secrets(monkeypatch, tmp_path):
    bundle = frozen(monkeypatch, tmp_path)
    original = {"LAI_CONTROLLER_TOKEN": "secret", "_PYI_ARCHIVE_FILE": "bundle.exe",
                "PYINSTALLER_RESET_ENVIRONMENT": "1", "OLLAMA_MODELS": r"E:\My Models",
                "PATH": os.pathsep.join([str(bundle), str(bundle / "native"), r"C:\Windows\System32"])}
    result = external_environment(original)
    assert result["OLLAMA_MODELS"] == original["OLLAMA_MODELS"]
    assert result["PATH"] == r"C:\Windows\System32"
    assert "LAI_CONTROLLER_TOKEN" not in result
    assert not any(key.startswith("_PYI_") for key in result)
    assert "PYINSTALLER_RESET_ENVIRONMENT" not in result
    assert original["LAI_CONTROLLER_TOKEN"] == "secret"


def test_source_external_launch_also_removes_controller_secret():
    assert external_environment({"LAI_CONTROLLER_TOKEN": "secret", "OLLAMA_MODELS": "keep"}) == {"OLLAMA_MODELS": "keep"}


def test_frozen_external_dll_path_is_restored_when_launch_raises(monkeypatch, tmp_path):
    from app import external_process
    bundle = frozen(monkeypatch, tmp_path)

    def get_directory(_size, buffer):
        if buffer is not None:
            buffer.value = str(bundle)
        return len(str(bundle))

    kernel = Mock()
    kernel.GetDllDirectoryW = Mock(side_effect=get_directory)
    kernel.SetDllDirectoryW = Mock(return_value=True)
    monkeypatch.setattr(external_process.ctypes.windll, "kernel32", kernel)
    with pytest.raises(RuntimeError, match="launch failed"):
        with external_process.external_dll_search():
            raise RuntimeError("launch failed")
    assert [call.args[0] for call in kernel.SetDllDirectoryW.call_args_list] == [None, str(bundle)]


def test_ollama_spawn_is_hidden_and_does_not_inherit_controller_token(monkeypatch):
    from app.services import ollama_service as ollama
    monkeypatch.setenv("LAI_CONTROLLER_TOKEN", "secret")
    monkeypatch.setenv("OLLAMA_MODELS", r"E:\Keep My Models")
    monkeypatch.setattr(ollama, "BASE", "http://127.0.0.1:11434")
    popen = Mock()
    monkeypatch.setattr(ollama.subprocess, "Popen", popen)
    ollama._spawn(Path(r"C:\Ollama\ollama.exe"))
    options = popen.call_args.kwargs
    assert "LAI_CONTROLLER_TOKEN" not in options["env"]
    assert options["env"]["OLLAMA_MODELS"] == r"E:\Keep My Models"
    assert options["creationflags"] & __import__("subprocess").CREATE_NO_WINDOW
    assert options["shell"] is False


def test_frozen_controller_launches_backend_exe_with_fresh_bootloader(monkeypatch, tmp_path):
    bundle = frozen(monkeypatch, tmp_path)
    backend = bundle.parent / "LocalAIWorkbenchBackend.exe"
    backend.touch()
    api = Mock()
    api.health.side_effect = OSError("offline")
    process = Mock()
    process.poll.return_value = None
    launched = {}

    def popen(command, **options):
        launched.update(command=command, **options)
        proof = hashlib.sha256(options["env"]["LAI_CONTROLLER_TOKEN"].encode()).hexdigest()
        api.health.side_effect = None
        api.health.return_value = {"app": True, "service": "local-ai-workbench", "ready": True,
                                   "controller_proof": proof}
        return process

    controller = WorkbenchController(bundle.parent, logging.getLogger("packaging-test"), tmp_path / "log",
        api=api, popen=popen, port_in_use=lambda: False, thread_starter=lambda *_: None)
    assert controller.start_backend() == "started"
    assert launched["command"] == [str(backend)]
    assert launched["env"]["PYINSTALLER_RESET_ENVIRONMENT"] == "1"
    assert launched["cwd"] == str(bundle.parent)
    assert launched["shell"] is False
    assert launched["creationflags"] & __import__("subprocess").CREATE_NO_WINDOW
    assert controller.probe_backend().owned


def test_missing_frozen_backend_reports_actionable_error(monkeypatch, tmp_path):
    bundle = frozen(monkeypatch, tmp_path)
    api = Mock()
    api.health.side_effect = OSError("offline")
    popen = Mock()
    controller = WorkbenchController(bundle.parent, logging.getLogger("packaging-test"), tmp_path / "log",
        api=api, popen=popen, port_in_use=lambda: False)
    with pytest.raises(ControllerError, match="Packaged backend was not found"):
        controller.start_backend()
    popen.assert_not_called()


def test_port_conflict_diagnostics_never_contacts_or_starts_backend(monkeypatch):
    from launcher import controller
    monkeypatch.setattr(controller, "is_port_in_use", lambda: True)
    factory = Mock(side_effect=AssertionError("Must not create controller"))
    monkeypatch.setattr(controller, "WorkbenchController", factory)
    payload, code = verify_runtime()
    assert code == 3 and payload["status"] == "PORT_CONFLICT"
    factory.assert_not_called()


def test_packaged_api_smoke_uses_only_memory_upstream():
    result = asyncio.run(offline_api_checks())
    assert result["mock_chat_stream"]
    assert result["csrf_origin_rejection"]
    assert result["real_ollama_requests"] == 0


def test_backend_is_loopback_single_worker_and_has_no_websocket_dependency(monkeypatch):
    from launcher import backend_runner
    config = Mock()
    monkeypatch.setattr(backend_runner.uvicorn, "Config", config)
    server = Mock()
    monkeypatch.setattr(backend_runner.uvicorn, "Server", Mock(return_value=server))
    backend_runner.main()
    assert config.call_args.kwargs["host"] == "127.0.0.1"
    assert config.call_args.kwargs["port"] == 8000
    assert config.call_args.kwargs["ws"] == "none"
    assert config.call_args.kwargs["loop"] == "asyncio"
    server.run.assert_called_once()
    backend_runner.app.state.controller_shutdown()
    assert server.should_exit is True


def test_frozen_backend_logging_uses_user_directory(monkeypatch, tmp_path):
    from launcher import backend_runner
    frozen(monkeypatch, tmp_path)
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "profile"))
    config = Mock()
    monkeypatch.setattr(backend_runner.uvicorn, "Config", config)
    monkeypatch.setattr(backend_runner.uvicorn, "Server", Mock())
    backend_runner.main()
    handler = config.call_args.kwargs["log_config"]["handlers"]["file"]
    assert handler["filename"] == str(tmp_path / "profile/LocalAIWorkbench/logs/backend.log")
    assert handler["maxBytes"] == 1_000_000


def test_real_uvicorn_config_initializes_frozen_rotating_logging(monkeypatch, tmp_path):
    """The first G2 EXE crashed here; mocking Config concealed the KeyError."""
    from launcher import backend_runner
    frozen(monkeypatch, tmp_path)
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "profile"))
    server = Mock()
    factory = Mock(return_value=server)
    monkeypatch.setattr(backend_runner.uvicorn, "Server", factory)
    try:
        backend_runner.main()  # Real Config and dictConfig; only server.run is mocked.
        config = factory.call_args.args[0]
        assert isinstance(config, backend_runner.uvicorn.Config)
        assert config.host == "127.0.0.1" and config.port == 8000
        log = logging.getLogger("uvicorn.error")
        log.error("frozen initialization regression marker")
        handler = log.handlers[0]
        assert isinstance(handler, logging.handlers.RotatingFileHandler)
        handler.flush()
        text = (tmp_path / "profile/LocalAIWorkbench/logs/backend.log").read_text(encoding="utf-8")
        assert "frozen initialization regression marker" in text
        assert "\x1b[" not in text
        server.run.assert_called_once()
    finally:
        for name in ("uvicorn", "uvicorn.error", "uvicorn.access"):
            logger = logging.getLogger(name)
            for handler in list(logger.handlers):
                handler.close()
                logger.removeHandler(handler)


def test_failed_frozen_child_exposes_exit_code_and_log_hint(monkeypatch, tmp_path):
    bundle = frozen(monkeypatch, tmp_path)
    (bundle.parent / "LocalAIWorkbenchBackend.exe").touch()
    api = Mock()
    api.health.side_effect = OSError("offline")
    process = Mock(returncode=1)
    process.poll.return_value = 1
    controller = WorkbenchController(bundle.parent, logging.getLogger("startup-failure-test"),
        tmp_path / "log", api=api, popen=Mock(return_value=process),
        port_in_use=lambda: False, thread_starter=lambda *_: None)
    with pytest.raises(ControllerError, match="exit code 1"):
        controller.start_backend(open_browser=True)
    snapshot = controller.snapshot()
    assert snapshot.workbench_state == "error"
    assert "View Logs" in snapshot.workbench_label
    assert "exit code 1" in snapshot.detail
    assert "startup traceback" in snapshot.detail
    api.shutdown_backend.assert_not_called()
