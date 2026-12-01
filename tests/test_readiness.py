import asyncio
import threading
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from fastapi.testclient import TestClient

from app import main
from app.services import ollama_service as ollama
from launcher.controller import LocalApiClient


def test_ready_returns_identity_and_proof_without_calling_ollama(monkeypatch):
    status = AsyncMock(side_effect=AssertionError("Identity must not probe Ollama"))
    monkeypatch.setattr(ollama, "status", status)
    monkeypatch.setattr(main, "CONTROLLER_PROOF", "proof")
    with TestClient(main.app, base_url="http://127.0.0.1:8000", client=("127.0.0.1", 50000)) as client:
        response = client.get("/api/ready")
    assert response.status_code == 200
    from app.version import VERSION
    assert response.json() == {"app": True, "service": "local-ai-workbench", "version": VERSION, "ready": True, "controller_proof": "proof"}
    status.assert_not_awaited()


def test_ready_stays_available_during_slow_ollama_and_status_is_bounded(monkeypatch):
    entered = asyncio.Event()
    closed = asyncio.Event()
    async def slow_status():
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            closed.set()
    monkeypatch.setattr(ollama, "status", slow_status)
    monkeypatch.setattr(main, "OLLAMA_STATUS_TIMEOUT_SECONDS", 0.02)
    async def run():
        status_task = asyncio.create_task(main.health())
        await entered.wait()
        identity = await asyncio.wait_for(main.ready(), 0.1)
        assert identity["ready"] is True
        assert not status_task.done()
        runtime = await status_task
        assert runtime["ready"] is True
        assert runtime["ollama_status"]["state"] == "temporarily_unavailable"
        assert runtime["ollama"] is False
    asyncio.run(run())
    assert closed.is_set()


def test_status_timeout_preserves_owned_starting_state(monkeypatch):
    async def run():
        startup = asyncio.create_task(asyncio.Event().wait())
        monkeypatch.setattr(ollama, "_startup_task", startup)
        process = Mock()
        process.poll.return_value = None
        monkeypatch.setattr(ollama, "_owned_process", process)
        monkeypatch.setattr(ollama, "status", AsyncMock(side_effect=httpx.ReadTimeout("slow")))
        try:
            result = await main.health()
            assert result["ollama_status"]["state"] == "starting"
            assert result["ollama_status"]["owned"] is True
        finally:
            startup.cancel()
            await asyncio.gather(startup, return_exceptions=True)
    asyncio.run(run())


@pytest.mark.parametrize(("error", "state"), [(httpx.ConnectError("offline"), "offline"), (httpx.ReadTimeout("slow"), "temporarily_unavailable")])
def test_ollama_timeout_and_offline_are_distinct(monkeypatch, error, state):
    monkeypatch.setattr(ollama, "_fetch_models", AsyncMock(side_effect=error))
    assert asyncio.run(ollama.status())["state"] == state


def test_local_api_client_separates_identity_and_runtime_requests():
    paths = []
    def handler(request):
        paths.append(request.url.path)
        if request.url.path == "/api/local-session":
            return httpx.Response(200, json={"csrf_token": "test-session"})
        return httpx.Response(200, json={"app": True, "service": "local-ai-workbench", "ready": True} if request.url.path == "/api/ready" else {"ollama_status": {"state": "offline"}})
    api = LocalApiClient()
    api.client.close()
    api.client = httpx.Client(transport=httpx.MockTransport(handler))
    try:
        assert api.health()["ready"] is True
        assert paths == ["/api/ready"]
        assert api.ollama_status()["state"] == "offline"
        assert paths == ["/api/ready", "/api/local-session", "/api/health"]
    finally:
        api.close()


def test_older_external_backend_remains_recognizable():
    def handler(request):
        if request.url.path == "/api/ready":
            return httpx.Response(404)
        return httpx.Response(200, json={"app": True, "service": "local-ai-workbench", "ollama_status": {"state": "offline"}})
    api = LocalApiClient()
    api.client.close()
    api.client = httpx.Client(transport=httpx.MockTransport(handler))
    try:
        assert api.health()["service"] == "local-ai-workbench"
    finally:
        api.close()


@pytest.mark.parametrize(("blocked_path", "operation"), [("/api/health", "ollama_status"), ("/api/local-session", "start_ollama")])
def test_runtime_or_action_does_not_hold_identity_lock(blocked_path, operation):
    entered = threading.Event()
    release = threading.Event()
    def handler(request):
        if request.url.path == blocked_path:
            entered.set()
            assert release.wait(2), "Test runtime request was not released"
            return httpx.Response(200, json={"csrf_token": "token"} if blocked_path == "/api/local-session" else {"ollama_status": {"state": "offline"}})
        if request.url.path == "/api/ollama/start":
            return httpx.Response(200, json={"state": "starting"})
        if request.url.path == "/api/local-session":
            return httpx.Response(200, json={"csrf_token": "token"})
        return httpx.Response(200, json={"app": True, "service": "local-ai-workbench", "ready": True})
    api = LocalApiClient()
    api.client.close()
    api.client = httpx.Client(transport=httpx.MockTransport(handler))
    errors = []
    def poll():
        try:
            getattr(api, operation)()
        except Exception as error:
            errors.append(error)
    worker = threading.Thread(target=poll)
    worker.start()
    try:
        assert entered.wait(1)
        # A shared identity/runtime lock would prevent this from completing
        # until the mocked runtime timed out. No HTTP listener is involved.
        assert api.health()["ready"] is True
        assert not release.is_set()
    finally:
        release.set()
        worker.join(timeout=3)
        api.close()
    assert not worker.is_alive()
    assert errors == []


def test_slow_external_ollama_does_not_trigger_another_process(monkeypatch):
    monkeypatch.setattr(ollama, "_fetch_models", AsyncMock(side_effect=httpx.ReadTimeout("slow")))
    spawn = Mock()
    monkeypatch.setattr(ollama, "_spawn", spawn)
    assert asyncio.run(ollama.start())["state"] == "temporarily_unavailable"
    spawn.assert_not_called()
