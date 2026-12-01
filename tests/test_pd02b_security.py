import asyncio
import json
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from fastapi.testclient import TestClient

from app import main
from app.local_security import MAX_BODY_BYTES
from app.services import ollama_service as ollama, prerequisite, setup_settings


ORIGIN = "http://127.0.0.1:8000"


def local_client():
    return TestClient(main.app, base_url=ORIGIN, client=("127.0.0.1", 51000))


def auth(client):
    token = client.get("/api/local-session").json()["csrf_token"]
    return {"Origin": ORIGIN, "X-CSRF-Token": token}


@pytest.mark.parametrize("method,path", [
    ("GET", "/api/models"), ("GET", "/api/health"), ("GET", "/api/catalog/search"),
    ("GET", "/api/runtime/model?name=test:model"),
    ("POST", "/api/chat"), ("POST", "/api/setup/state"), ("DELETE", "/api/models/test"),
])
def test_sensitive_routes_require_session_before_application_work(monkeypatch, method, path):
    denied = AsyncMock(side_effect=AssertionError("A denied request reached the application"))
    monkeypatch.setattr(main.ollama, "models", denied)
    monkeypatch.setattr(main.ollama, "open_chat_stream", denied)
    monkeypatch.setattr(main, "search_models", denied)
    with local_client() as client:
        assert client.request(method, path, json={"events": False}).status_code == 403
    denied.assert_not_called()


def test_entry_protects_assets_and_same_origin_binds_to_host():
    with local_client() as client:
        assert client.get("/", headers={"Host": "example.invalid"}).status_code == 403
        assert client.get("/api/ready", headers={"Origin": "http://localhost:8000"}).status_code == 403
        assert client.get("/api/local-session", headers={"Sec-Fetch-Site": "cross-site"}).status_code == 403
        assert client.get("/api/local-session", headers=[("Host", "127.0.0.1:8000"),
            ("Host", "localhost:8000")]).status_code == 403
        response = client.get("/")
        assert response.status_code == 200
        policy = response.headers["content-security-policy"]
        assert "default-src 'none'" in policy and "connect-src 'self'" in policy
        assert "frame-ancestors 'none'" in policy and "'unsafe-inline'" not in policy
        assert "access-control-allow-origin" not in response.headers
        assert client.get("/api/local-session").headers["cache-control"] == "no-store"


def test_body_limit_and_no_model_deletion(monkeypatch):
    started = AsyncMock()
    monkeypatch.setattr(ollama, "open_chat_stream", started)
    with local_client() as client:
        headers = auth(client)
        assert client.post("/api/chat", headers=headers, content=b"x" * (MAX_BODY_BYTES + 1)).status_code == 413
        assert client.delete("/api/models/example", headers=headers).status_code == 404
    started.assert_not_called()


def reviewed_model(client, monkeypatch, *, ttl=None):
    async def review(_name, _context):
        return {"blocked": False, "effective_path": "fixture", "estimated_bytes": 10}

    monkeypatch.setattr(main.model_advisor, "download_review", review)
    monkeypatch.setattr(main.model_advisor, "download_storage", lambda _name: {
        "blocked": False, "effective_path": "fixture", "estimated_bytes": 10,
    })
    if ttl is not None:
        monkeypatch.setattr(main, "MODEL_REVIEW_TTL", ttl)
    headers = auth(client)
    payload = {"name": "test:latest", "context_length": 8192}
    response = client.post("/api/pull/preview", headers=headers, json=payload)
    assert response.status_code == 200
    return headers, {**payload, "informed": True, "confirmation": response.json()["confirmation"]}


@pytest.mark.parametrize("change", [
    {"informed": None}, {"informed": False}, {"informed": "true"}, {"informed": 1},
    {"context_length": 4096}, {"name": "other:latest"}, {"confirmation": "A" * 43},
])
def test_review_confirmation_is_strict_and_bound(monkeypatch, change):
    stream = Mock()
    monkeypatch.setattr(ollama, "pull_stream", stream)
    with local_client() as client:
        headers, payload = reviewed_model(client, monkeypatch)
        payload.update(change)
        if change.get("informed", True) is None:
            payload.pop("informed")
        assert client.post("/api/pull", headers=headers, json=payload).status_code == 422
    stream.assert_not_called()


def test_review_token_is_session_scoped_and_one_use(monkeypatch):
    async def progress(_name):
        yield '{"status":"success"}\n'

    outgoing = Mock(side_effect=progress)
    monkeypatch.setattr(ollama, "pull_stream", outgoing)
    with local_client() as first, local_client() as second:
        headers, payload = reviewed_model(first, monkeypatch)
        assert second.post("/api/pull", headers=auth(second), json=payload).status_code == 422
        assert first.post("/api/pull", headers=headers, json=payload).status_code == 200
        assert first.post("/api/pull", headers=headers, json=payload).status_code == 422
    outgoing.assert_called_once()


def test_review_expires_and_storage_change_requires_new_review(monkeypatch):
    with local_client() as client:
        headers, payload = reviewed_model(client, monkeypatch, ttl=-1)
        assert client.post("/api/pull", headers=headers, json=payload).status_code == 422
        headers, payload = reviewed_model(client, monkeypatch, ttl=300)
        monkeypatch.setattr(main.model_advisor, "download_storage", lambda _: {
            "blocked": False, "effective_path": "new-fixture", "estimated_bytes": 10,
        })
        assert client.post("/api/pull", headers=headers, json=payload).status_code == 409


@pytest.mark.parametrize("candidate", [
    "https://127.0.0.1:11434", "http://example.invalid:11434",
    "http://127.0.0.2:11434", "http://localhost.:11434", "http://user@localhost:11434",
    "http://127.0.0.1:11434/?mode=1",
])
def test_ollama_config_rejects_noncanonical_endpoints(monkeypatch, candidate):
    monkeypatch.setenv("OLLAMA_BASE_URL", candidate)
    assert ollama._configured_base() is None


def test_client_disables_ambient_proxy_and_redirect(monkeypatch):
    constructor = Mock()
    monkeypatch.setattr(ollama.httpx, "AsyncClient", constructor)
    assert setup_settings.local_endpoint("http://localhost:11434") == "http://127.0.0.1:11434"
    ollama._async_client(trust_env=True, follow_redirects=True)
    constructor.assert_called_once_with(trust_env=False, follow_redirects=False)


def local_ollama(monkeypatch, metadata, calls, *, version="0.40.19"):
    def upstream(request):
        assert request.url.host == "127.0.0.1"
        path = request.url.path
        payload = json.loads(request.content) if request.content else None
        calls.append((path, payload))
        if path == "/api/version":
            return httpx.Response(200, json={"version": version})
        if path == "/api/show":
            return httpx.Response(200, json=metadata)
        return httpx.Response(200, content=b'{"message":{"content":"local fixture"},"done":true}\n')

    monkeypatch.setattr(ollama, "BASE", "http://127.0.0.1:11434")
    monkeypatch.setattr(ollama, "_async_client", lambda **kwargs: httpx.AsyncClient(
        transport=httpx.MockTransport(upstream), **kwargs,
    ))


@pytest.mark.parametrize("metadata", [
    {},
    {"remote_host": "https://example.invalid", "model_info": {"general.architecture": "test"}},
    {"remote_model": "named", "model_info": {"general.architecture": "test"}},
])
def test_cloud_or_unverified_alias_receives_no_prompt(monkeypatch, metadata):
    calls = []
    local_ollama(monkeypatch, metadata, calls)
    with pytest.raises(ollama.LocalityUnverified):
        asyncio.run(ollama.open_chat_stream({"model": "innocent:latest", "messages": []}))
    assert calls == [("/api/version", None), ("/api/show", {"model": "innocent:latest:local"})]


@pytest.mark.parametrize("context", [4096, 8192])
def test_local_only_selector_preserves_context_and_streaming(monkeypatch, context):
    calls = []
    local_ollama(monkeypatch, {"model_info": {"general.architecture": "test", "test.context_length": 32768}}, calls)

    async def run():
        return [chunk async for chunk in ollama.chat_stream({
            "model": "test:latest", "messages": [], "context_length": context, "temperature": 0.35,
        })]

    assert asyncio.run(run()) == ["local fixture"]
    assert calls[-1][1]["model"] == "test:latest:local"
    assert calls[-1][1]["options"] == {"temperature": 0.35, "num_ctx": context}


def test_prerequisite_redirect_requires_expected_https_host():
    for address in ("http://github.com/fixture", "https://example.invalid/fixture", "https://@github.com/fixture"):
        with pytest.raises(prerequisite.PrerequisiteError):
            prerequisite.verify_url(address)
