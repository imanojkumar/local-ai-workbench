"""Opt-in diagnostics with no model downloads or externally owned process stops."""
import asyncio
import hashlib
import json
import logging
import sys
import uuid
from pathlib import Path

import httpx

from app.runtime_paths import application_dir, configuration_defaults, is_frozen, resource_root
from app.version import VERSION


async def offline_api_checks():
    # Exercise the packaged FastAPI/HTTPX/stream stack using memory-only Ollama.
    from app.main import app
    from app.services import ollama_service as ollama
    from app.services import model_advisor
    original = ollama._async_client
    original_review = model_advisor.download_review
    original_storage = model_advisor.download_storage
    calls = []

    def upstream(request):
        calls.append(request.url.path)
        if request.url.path == "/api/chat":
            return httpx.Response(200, content=b'{"message":{"content":"packaged stream"},"done":true}\n')
        if request.url.path == "/api/show":
            return httpx.Response(200, json={"model_info": {"general.architecture": "test", "test.context_length": 8192}})
        if request.url.path == "/api/ps":
            return httpx.Response(200, json={"models": [{"name": "diagnostic:latest", "context_length": 4096}]})
        if request.url.path == "/api/tags":
            return httpx.Response(200, json={"models": [{"name": "diagnostic:latest"}]})
        if request.url.path == "/api/pull":
            return httpx.Response(200, content=b'{"error":"disk full"}\n')
        return httpx.Response(200, json={"version": "0.40.19"})

    ollama._async_client = lambda **kwargs: httpx.AsyncClient(transport=httpx.MockTransport(upstream), **kwargs)
    async def mock_review(name, context):
        return {"name": name, "blocked": False}

    model_advisor.download_review = mock_review
    model_advisor.download_storage = lambda name: {"blocked": False}
    try:
        transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 12345))
        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8000") as client:
            ready = await client.get("/api/ready")
            assert ready.status_code == 200 and ready.json()["ready"] is True
            assert not calls, "Identity unexpectedly contacted Ollama"
            for path in ("/", "/static/css/app.css", "/static/js/app.js",
                         "/static/css/setup.css", "/static/js/setup.js", "/guide/", "/guide/quick-start.css",
                         "/static/vendor/markdown-it-14.3.3.min.js", "/static/vendor/dompurify-3.5.0.min.js"):
                assert (await client.get(path)).status_code == 200, path
            denied = await client.post("/api/pull", json={"name": "diagnostic:latest"})
            assert denied.status_code == 403 and not calls
            denied = await client.post("/api/setup/state")
            assert denied.status_code == 403 and not calls
            token = (await client.get("/api/local-session")).json()["csrf_token"]
            headers = {"Origin": "http://127.0.0.1:8000", "X-CSRF-Token": token}
            denied = await client.post("/api/pull", json={"name": "diagnostic:latest"},
                                       headers={**headers, "Origin": "https://example.invalid"})
            assert denied.status_code == 403 and not calls
            request = {"name": "diagnostic:latest"}
            preview = await client.post("/api/pull/preview", json=request, headers=headers)
            confirmation = preview.json()["confirmation"]
            failed = await client.post("/api/pull", json={**request, "informed": True, "confirmation": confirmation},
                                       headers=headers)
            assert '"error"' in failed.text and '"verified": true' not in failed.text
            response = await client.post("/api/chat", headers=headers, json={"model": "diagnostic:latest", "messages": []})
            assert response.status_code == 200 and response.text == "packaged stream"
            events = await client.post("/api/chat", headers=headers, json={
                "model": "diagnostic:latest", "messages": [], "context_length": 4096, "events": True,
            })
            assert events.status_code == 200 and '"effective_context": 4096' in events.text
    finally:
        ollama._async_client = original
        model_advisor.download_review = original_review
        model_advisor.download_storage = original_storage
    return {"independent_identity": True, "static_routes": True, "csrf_origin_rejection": True,
            "mock_download_error": True, "mock_chat_stream": True, "mock_context_events": True,
            "real_ollama_requests": 0}


def resource_checks(role):
    root = resource_root()
    required = ["frontend/index.html", "frontend/css/app.css", "frontend/js/app.js",
                "frontend/vendor/markdown-it-14.3.3.min.js", "frontend/vendor/dompurify-3.5.0.min.js"]
    if is_frozen():
        required += ["config/defaults.json", "config/model-catalogue.v1.json", "assets/workbench.ico",
                     "docs/quick-start/index.html", "docs/quick-start/quick-start.css",
                     "build-info/requirements-win-x64.lock", "third-party/CPython-LICENSE.txt"]
    hashes = {}
    for name in required:
        path = root / name
        if not path.is_file():
            raise FileNotFoundError(f"Missing packaged resource: {name}")
        hashes[name] = hashlib.sha256(path.read_bytes()).hexdigest()
    assert configuration_defaults()["ollama_base_url"] == "http://127.0.0.1:11434"
    from launcher.single_instance import SingleInstance
    name = "Local\\LocalAIWorkbench.Diagnostic." + uuid.uuid4().hex
    first, second = SingleInstance(name), SingleInstance(name)
    try:
        assert first.acquire()
        assert not second.acquire(), "Duplicate mutex was accepted"
    finally:
        second.release()
        first.release()
    if role == "tray":
        from launcher.tray_app import TrayApplication
        from launcher.controller import WorkbenchController
        controller = WorkbenchController(application_dir(), logging.getLogger("diagnostic"), Path("unused.log"))
        try:
            tray = TrayApplication(controller)
            assert tray.icon.icon.size[0] >= 16
            assert len(list(tray.icon.menu.items)) >= 10
        finally:
            controller.api.close()
    return {"version": VERSION, "role": role, "frozen": is_frozen(),
            "executable": sys.executable, "resource_root": str(root), "resources_sha256": hashes,
            "single_instance_mutex": True, "tray_menu_constructed": role == "tray",
            "tray_event_loop_tested": False, "offline_api": asyncio.run(offline_api_checks())}


def verify_runtime():
    from launcher.controller import WorkbenchController, is_port_in_use
    from launcher.logging_config import configure_logging
    # Refuse before any HTTP request or process creation; never reuse an existing backend.
    if is_port_in_use():
        return {"status": "PORT_CONFLICT", "detail": "Port 8000 is occupied; no process started or stopped."}, 3
    from launcher.single_instance import SingleInstance
    lock = SingleInstance()
    if not lock.acquire():
        return {"status": "TRAY_ALREADY_RUNNING", "detail": "No process started or stopped."}, 3
    logger, log_path = configure_logging()
    controller = WorkbenchController(application_dir(), logger, log_path)
    try:
        result = controller.start_backend(open_browser=False)
        if result != "started":
            return {"status": "PORT_RACE", "detail": "An existing backend was detected and left untouched."}, 3
        probe = controller.probe_backend()
        assert probe.recognized and probe.owned
        with httpx.Client(base_url="http://127.0.0.1:8000", timeout=5, trust_env=False) as client:
            for path in ("/", "/static/js/app.js", "/static/vendor/dompurify-3.5.0.min.js"):
                assert client.get(path).status_code == 200
            assert client.post("/api/internal/controller/shutdown",
                               headers={"X-Workbench-Controller": "invalid"}).status_code == 403
            assert client.post("/api/pull", json={"name": "diagnostic:latest"}).status_code == 403
        # This mode verifies graceful shutdown specifically; never force-stop on timeout.
        process = controller._backend_process
        controller.api.shutdown_backend(controller._controller_token)
        process.wait(timeout=15)
        assert process.returncode == 0
        controller._backend_process = None
        return {"status": "PASS", "controller_identity": True, "static_http": True,
                "unauthorized_shutdown_rejected": True, "download_without_session_rejected": True,
                "graceful_exit_code": process.returncode, "real_ollama_requests": 0}, 0
    finally:
        # Never call close()/stop_backend(): diagnostics must not force a process down.
        controller.api.close()
        lock.release()


def command(role, arguments):
    if len(arguments) != 2 or arguments[0] not in {"--check-resources", "--verify-runtime"}:
        raise ValueError("Use --check-resources REPORT.json or --verify-runtime REPORT.json")
    report = Path(arguments[1]).resolve()
    if report.is_relative_to(application_dir()):
        raise ValueError("Diagnostic output must be outside the read-only application folder")
    try:
        payload, code = ((resource_checks(role), 0) if arguments[0] == "--check-resources" else verify_runtime())
    except Exception as exc:
        payload, code = {"status": "FAIL", "error": f"{type(exc).__name__}: {exc}"}, 1
    report.parent.mkdir(parents=True, exist_ok=True)
    report.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    return code
