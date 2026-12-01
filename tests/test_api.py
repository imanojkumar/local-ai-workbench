import asyncio
from unittest.mock import AsyncMock, Mock

from fastapi.testclient import TestClient

from app import main


ORIGIN = "http://127.0.0.1:8000"
client = TestClient(main.app, base_url=ORIGIN, client=("127.0.0.1", 50000))
LOCAL_HEADERS = {"host": "127.0.0.1:8000"}


def authorized_headers():
    token = client.get("/api/local-session").json()["csrf_token"]
    return {"origin": ORIGIN, "x-csrf-token": token}


def test_health_preserves_boolean_and_adds_structured_status(monkeypatch):
    monkeypatch.setattr(
        main.ollama,
        "status",
        AsyncMock(return_value={
            "state": "no_models",
            "connected": True,
            "model_count": 0,
            "owned": False,
        }),
    )

    response = client.get("/api/health", headers=authorized_headers())

    assert response.status_code == 200
    assert response.json()["ollama"] is True
    assert response.json()["ollama_status"]["state"] == "no_models"


def test_start_rejects_cross_origin_request(monkeypatch):
    start = AsyncMock()
    monkeypatch.setattr(main.ollama, "start", start)

    response = client.post(
        "/api/ollama/start",
        headers={**LOCAL_HEADERS, "origin": "https://attacker.example"},
    )

    assert response.status_code == 403
    start.assert_not_awaited()


def test_start_requires_csrf_token(monkeypatch):
    start = AsyncMock()
    monkeypatch.setattr(main.ollama, "start", start)

    response = client.post(
        "/api/ollama/start",
        headers={**LOCAL_HEADERS, "origin": "http://127.0.0.1:8000"},
    )

    assert response.status_code == 403
    start.assert_not_awaited()


def test_authorized_start_returns_structured_state(monkeypatch):
    expected = {
        "state": "starting",
        "connected": False,
        "model_count": 0,
        "owned": True,
    }
    start = AsyncMock(return_value=expected)
    monkeypatch.setattr(main.ollama, "start", start)

    session = client.get("/api/local-session", headers=LOCAL_HEADERS)
    token = session.json()["csrf_token"]
    response = client.post(
        "/api/ollama/start",
        headers={
            **LOCAL_HEADERS,
            "origin": "http://127.0.0.1:8000",
            "x-csrf-token": token,
        },
    )

    assert response.status_code == 200
    assert response.json() == expected
    start.assert_awaited_once()


def test_authorized_restart_uses_same_local_security_boundary(monkeypatch):
    expected = {
        "state": "starting",
        "connected": False,
        "model_count": 0,
        "owned": True,
    }
    restart = AsyncMock(return_value=expected)
    monkeypatch.setattr(main.ollama, "restart", restart)

    session = client.get("/api/local-session", headers=LOCAL_HEADERS)
    token = session.json()["csrf_token"]
    response = client.post(
        "/api/ollama/restart",
        headers={
            **LOCAL_HEADERS,
            "origin": "http://127.0.0.1:8000",
            "x-csrf-token": token,
        },
    )

    assert response.status_code == 200
    assert response.json() == expected
    restart.assert_awaited_once()


def test_controller_shutdown_is_hidden_without_launch_token():
    response = client.post(
        "/api/internal/controller/shutdown",
        headers=LOCAL_HEADERS,
    )

    assert response.status_code == 404


def test_controller_shutdown_requires_exact_launch_token(monkeypatch):
    callback = Mock()
    monkeypatch.setattr(main, "CONTROLLER_TOKEN", "test-controller-token")
    main.app.state.controller_shutdown = callback
    try:
        rejected = client.post(
            "/api/internal/controller/shutdown",
            headers={**LOCAL_HEADERS, "x-workbench-controller": "wrong"},
        )
        accepted = client.post(
            "/api/internal/controller/shutdown",
            headers={
                **LOCAL_HEADERS,
                "x-workbench-controller": "test-controller-token",
            },
        )
    finally:
        main.app.state.controller_shutdown = None

    assert rejected.status_code == 403
    assert accepted.status_code == 200
    callback.assert_called_once()


def test_models_contract_is_preserved(monkeypatch):
    models = [{"name": "qwen:test", "size": 1234}]
    monkeypatch.setattr(main.ollama, "models", AsyncMock(return_value=models))

    response = client.get("/api/models", headers=authorized_headers())

    assert response.status_code == 200
    assert response.json() == {"models": models}


def test_chat_contract_is_preserved(monkeypatch):
    async def stream(_payload):
        async def chunks():
            yield "hello"
            yield " world"
        return chunks()

    monkeypatch.setattr(main.ollama, "health", AsyncMock(return_value=True))
    monkeypatch.setattr(main.ollama, "open_chat_stream", stream)

    response = client.post(
        "/api/chat",
        headers=authorized_headers(),
        json={"model": "qwen:test", "messages": [{"role": "user", "content": "Hi"}]},
    )

    assert response.status_code == 200
    assert response.text == "hello world"


def test_chat_allows_slow_model_warmup_before_stream_headers(monkeypatch):
    async def stream(_payload):
        await asyncio.sleep(0.02)
        async def chunks():
            yield "ready"
        return chunks()

    monkeypatch.setattr(main.ollama, "health", AsyncMock(return_value=True))
    monkeypatch.setattr(main.ollama, "open_chat_stream", stream)

    response = client.post(
        "/api/chat",
        headers=authorized_headers(),
        json={"model": "qwen:test", "messages": [{"role": "user", "content": "Hi"}]},
    )

    assert response.status_code == 200
    assert response.text == "ready"


def test_model_load_failure_returns_error_before_stream_headers(monkeypatch):
    async def stream(_payload):
        raise main.ollama.ModelLoadError()

    monkeypatch.setattr(main.ollama, "health", AsyncMock(return_value=True))
    monkeypatch.setattr(main.ollama, "open_chat_stream", stream)

    response = client.post(
        "/api/chat",
        headers=authorized_headers(),
        json={"model": "gpt-oss:latest", "messages": [{"role": "user", "content": "Hi"}]},
    )

    assert response.status_code == 502
    assert response.json()["detail"] == {
        "code": "model_load_failed",
        "message": "Ollama could not load this model with the available memory.",
    }


def test_chat_reports_ollama_unavailable(monkeypatch):
    monkeypatch.setattr(main.ollama, "health", AsyncMock(return_value=False))

    response = client.post(
        "/api/chat",
        headers=authorized_headers(),
        json={"model": "qwen:test", "messages": [{"role": "user", "content": "Hi"}]},
    )

    assert response.status_code == 503
    assert response.json()["detail"]["code"] == "ollama_unavailable"


def test_empty_inference_stream_is_left_for_browser_classification(monkeypatch):
    async def stream(_payload):
        async def chunks():
            if False:
                yield ""
        return chunks()

    monkeypatch.setattr(main.ollama, "health", AsyncMock(return_value=True))
    monkeypatch.setattr(main.ollama, "open_chat_stream", stream)

    response = client.post(
        "/api/chat",
        headers=authorized_headers(),
        json={"model": "qwen:test", "messages": [{"role": "user", "content": "Hi"}]},
    )

    assert response.status_code == 200
    assert response.text == ""


def test_cancellation_while_model_is_loading_closes_open_task(monkeypatch):
    cancelled = asyncio.Event()

    async def open_stream(_payload):
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    class DisconnectedRequest:
        async def is_disconnected(self):
            return True

    monkeypatch.setattr(main.ollama, "open_chat_stream", open_stream)

    async def scenario():
        try:
            await main._open_chat_stream(DisconnectedRequest(), {})
        except main.HTTPException as exc:
            assert exc.status_code == 499

    asyncio.run(scenario())
    assert cancelled.is_set()
