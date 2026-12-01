import asyncio
import json
from contextlib import suppress
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from fastapi.testclient import TestClient

from app import main
from app.local_security import SESSION_COOKIE
from app.services import ollama_service as ollama


LOCAL = {"host": "127.0.0.1:8000", "origin": "http://127.0.0.1:8000"}


@pytest.fixture
def client():
    with TestClient(main.app, base_url=LOCAL["origin"], client=("127.0.0.1", 50000)) as local:
        yield local


def authorized(client):
    token = client.get("/api/local-session", headers=LOCAL).json()["csrf_token"]
    return {**LOCAL, "x-csrf-token": token}


@pytest.mark.parametrize("change", [
    {"host": "attacker.invalid"},
    {"origin": "https://attacker.invalid"},
    {"origin": "null"},
    {"origin": ""},
    {"x-csrf-token": ""},
    {"x-csrf-token": "wrong"},
])
def test_pull_rejects_invalid_local_context(client, monkeypatch, change):
    stream = Mock()
    monkeypatch.setattr(ollama, "pull_stream", stream)
    response = client.post("/api/pull", headers={**authorized(client), **change}, json={"name": "qwen:test"})
    assert response.status_code == 403
    stream.assert_not_called()


def test_pull_rejects_token_without_session_cookie(client, monkeypatch):
    headers = authorized(client)
    client.cookies.clear()
    stream = Mock()
    monkeypatch.setattr(ollama, "pull_stream", stream)
    assert client.post("/api/pull", headers=headers, json={"name": "qwen:test"}).status_code == 403
    stream.assert_not_called()


def test_pull_rejects_non_loopback_client(client, monkeypatch):
    stream = Mock()
    monkeypatch.setattr(ollama, "pull_stream", stream)
    with TestClient(main.app, base_url=LOCAL["origin"], client=("203.0.113.1", 50000)) as remote:
        headers = authorized(client)
        remote.cookies.set(SESSION_COOKIE, client.cookies[SESSION_COOKIE])
        response = remote.post("/api/pull", headers=headers, json={"name": "qwen:test"})
    assert response.status_code == 403
    stream.assert_not_called()


@pytest.mark.parametrize("name", ["../model", "model:../bad", "model:", "model?x=1", "https://host/model", "a//b", "%2e%2e/model"])
def test_pull_rejects_bad_identifier_before_upstream(client, monkeypatch, name):
    stream = Mock()
    monkeypatch.setattr(ollama, "pull_stream", stream)
    response = client.post("/api/pull/preview", headers=authorized(client), json={"name": name})
    assert response.status_code == 422
    stream.assert_not_called()


def install_transport(monkeypatch, handler, inventory=None):
    transport = httpx.MockTransport(handler)
    monkeypatch.setattr(ollama, "_async_client", lambda **kwargs: httpx.AsyncClient(transport=transport, **kwargs))
    fetch = AsyncMock(return_value=inventory if inventory is not None else [{"name": "qwen:test"}])
    monkeypatch.setattr(ollama, "_fetch_models", fetch)
    return fetch


def collect(name="qwen:test"):
    async def run():
        return [json.loads(event) async for event in ollama.pull_stream(name)]
    return asyncio.run(run())


@pytest.mark.parametrize("name", ["qwen:test", "qwen", "acme/model:Q4_K_M", "registry.ollama.ai/acme/model:tag"])
def test_authenticated_pull_streams_only_verified_success(client, monkeypatch, name):
    captured = []
    def handler(request):
        captured.append(json.loads(request.content))
        return httpx.Response(200, content=b'{"status":"pulling manifest"}\n{"status":"success"}\n')
    inventory = install_transport(monkeypatch, handler, [{"name": name}])
    monkeypatch.setattr(main.model_advisor, "download_review", AsyncMock(return_value={"blocked": False}))
    monkeypatch.setattr(main.model_advisor, "download_storage", lambda _name: {"blocked": False})
    headers = authorized(client)
    preview = client.post("/api/pull/preview", headers=headers, json={"name": name})
    response = client.post("/api/pull", headers=headers, json={
        "name": name, "informed": True, "confirmation": preview.json()["confirmation"],
    })
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("application/x-ndjson")
    events = [json.loads(line) for line in response.text.splitlines()]
    assert events[0] == {"status": "pulling manifest"}
    assert events[-1] == {"status": "success", "verified": True, "name": name}
    assert captured == [{"model": name, "stream": True}]
    inventory.assert_awaited_once()


def test_pull_rejects_another_sessions_csrf_token(client, monkeypatch):
    first = authorized(client)
    client.cookies.clear()
    second = authorized(client)
    assert first["x-csrf-token"] != second["x-csrf-token"]
    stream = Mock()
    monkeypatch.setattr(ollama, "pull_stream", stream)
    assert client.post("/api/pull", headers=first, json={"name": "qwen:test"}).status_code == 403
    stream.assert_not_called()


def test_non_ascii_csrf_token_is_rejected_without_server_error(client):
    authorized(client)
    response = client.post("/api/pull", headers=[
        (b"origin", LOCAL["origin"].encode()), (b"x-csrf-token", b"\xff"),
    ], json={"name": "qwen:test"})
    assert response.status_code == 403


@pytest.mark.parametrize(("content", "code"), [
    (b'{"error":"disk full at C:/private/path"}\n', "download_disk_full"),
    (b'{"error":"no space left on device"}\n', "download_disk_full"),
    (b'{"error":"permission denied C:/private/path"}\n', "download_permission_denied"),
    (b'{"error":"network connection failed"}\n', "download_network_error"),
    (b'{"error":"internal error secret"}\n', "download_server_error"),
    (b'{"status":"pulling manifest"}\n', "download_incomplete"),
    (b'', "download_incomplete"),
    (b'{"status":', "download_invalid_stream"),
    (b'[]\n', "download_invalid_stream"),
    (b'{"status":"success"}\n{"error":"disk full"}\n', "download_disk_full"),
])
def test_pull_failures_never_emit_success(monkeypatch, content, code):
    inventory = install_transport(monkeypatch, lambda request: httpx.Response(200, content=content))
    events = collect()
    assert events[-1]["code"] == code
    assert not any(event.get("status") == "success" for event in events)
    assert "private" not in json.dumps(events) and "secret" not in json.dumps(events)
    inventory.assert_not_awaited()


@pytest.mark.parametrize(("status", "code"), [(401, "download_access_denied"), (404, "download_not_found"), (500, "download_server_error"), (507, "download_disk_full")])
def test_pull_upstream_http_errors_are_safe(monkeypatch, status, code):
    install_transport(monkeypatch, lambda request: httpx.Response(status, json={"error": "disk full" if status == 507 else "private upstream details"}))
    events = collect()
    assert events == [{"code": code, "error": events[0]["error"]}]
    assert "private" not in events[0]["error"]


def test_pull_checks_default_tag_and_explicit_library_alias(monkeypatch):
    install_transport(monkeypatch, lambda request: httpx.Response(200, content=b'{"status":"success"}'), [{"name": "registry.ollama.ai/library/qwen:latest"}])
    assert collect("qwen")[-1]["verified"] is True


def test_pull_terminal_success_requires_exact_installed_model(monkeypatch):
    install_transport(monkeypatch, lambda request: httpx.Response(200, content=b'{"status":"success"}\n'), [{"name": "qwen:other"}])
    assert collect()[-1]["code"] == "download_model_missing"


def test_pull_existing_model_does_not_make_incomplete_download_successful(monkeypatch):
    install_transport(monkeypatch, lambda request: httpx.Response(200, content=b'{"status":"downloading"}\n'))
    assert collect()[-1]["code"] == "download_incomplete"


def test_pull_inventory_unavailable_is_not_success(monkeypatch):
    fetch = install_transport(monkeypatch, lambda request: httpx.Response(200, content=b'{"status":"success"}\n'))
    fetch.side_effect = httpx.ConnectError("offline")
    assert collect()[-1]["code"] == "download_verification_failed"


def test_pull_interruption_closes_upstream(monkeypatch):
    class BrokenStream(httpx.AsyncByteStream):
        closed = False
        async def __aiter__(self):
            yield b'{"status":"downloading"}\n'
            raise httpx.ReadError("private details")
        async def aclose(self):
            self.closed = True
    stream = BrokenStream()
    install_transport(monkeypatch, lambda request: httpx.Response(200, stream=stream))
    events = collect()
    assert events[-1]["code"] == "download_interrupted"
    assert stream.closed


def test_pull_connection_failure_is_actionable(monkeypatch):
    def unavailable(request):
        raise httpx.ConnectError("private details", request=request)
    install_transport(monkeypatch, unavailable)
    assert collect()[-1]["code"] == "download_network_error"


def test_cancelling_pull_closes_upstream_without_inventory_or_delete(monkeypatch):
    class BlockingStream(httpx.AsyncByteStream):
        closed = False
        def __init__(self):
            self.entered = asyncio.Event()
        async def __aiter__(self):
            self.entered.set()
            await asyncio.Event().wait()
            yield b''
        async def aclose(self):
            self.closed = True
    stream = BlockingStream()
    inventory = install_transport(monkeypatch, lambda request: httpx.Response(200, stream=stream))
    async def run():
        download = ollama.pull_stream("qwen:test")
        pending = asyncio.create_task(anext(download))
        await stream.entered.wait()
        pending.cancel()
        with suppress(asyncio.CancelledError):
            await pending
        await download.aclose()
    asyncio.run(run())
    assert stream.closed
    inventory.assert_not_awaited()


def test_real_inventory_adapter_verifies_pull_without_deleting_other_models(monkeypatch):
    requests = []
    inventory = [{"name": "qwen:test"}, {"name": "keep:existing"}]
    def handler(request):
        requests.append((request.method, request.url.path))
        if request.method == "POST" and request.url.path == "/api/pull":
            assert json.loads(request.content) == {"model": "qwen:test", "stream": True}
            return httpx.Response(200, content=b'{"status":"success"}\n')
        assert request.method == "GET" and request.url.path == "/api/tags"
        return httpx.Response(200, json={"models": inventory})
    original = httpx.AsyncClient
    transport = httpx.MockTransport(handler)
    monkeypatch.setattr(ollama.httpx, "AsyncClient", lambda **kwargs: original(transport=transport, **kwargs))
    assert collect()[-1]["verified"] is True
    assert requests == [("POST", "/api/pull"), ("GET", "/api/tags")]
    assert inventory == [{"name": "qwen:test"}, {"name": "keep:existing"}]


def test_cancellation_during_inventory_verification_is_not_success(monkeypatch):
    entered = asyncio.Event()
    closed = asyncio.Event()
    fetch = install_transport(monkeypatch, lambda request: httpx.Response(200, content=b'{"status":"success"}\n'))
    async def slow_inventory(**kwargs):
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            closed.set()
    fetch.side_effect = slow_inventory
    async def run():
        download = ollama.pull_stream("qwen:test")
        pending = asyncio.create_task(anext(download))
        await entered.wait()
        pending.cancel()
        with pytest.raises(asyncio.CancelledError):
            await pending
        await download.aclose()
    asyncio.run(run())
    assert closed.is_set()
