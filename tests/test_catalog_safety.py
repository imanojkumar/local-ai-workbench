import asyncio
from unittest.mock import Mock

import httpx
import pytest
from fastapi.testclient import TestClient

from app import main
from app.services import catalog_service as catalog
from app.services.model_identifiers import model_identity, validate_model_identifier


@pytest.mark.parametrize("name", [
    ".", "..", "../model", "model/..", "./model", "model/.",
    "model:..", "model:.", "model:", "model:bad/tag", "model::tag",
    "%2e%2e/model", "%252e%252e/model", "model%2ftag", "model\\tag",
    "/model", "model/", "a//b", "a/b/c/d", "model?x=1", "model#fragment",
    "https://host/model", "model name", "model\n", "", "x" * 81,
])
def test_bad_catalogue_identifier_is_rejected_before_http(monkeypatch, name):
    client = Mock()
    monkeypatch.setattr(catalog.httpx, "AsyncClient", client)
    with pytest.raises(ValueError):
        asyncio.run(catalog.model_detail(name))
    client.assert_not_called()


@pytest.mark.parametrize("name", ["qwen3", "qwen2.5:1.5b", "acme/model-name:Q4_K_M", "_private/_model:tag_1", "llama3.2:latest"])
def test_legitimate_names_and_tags_remain_valid(name):
    assert validate_model_identifier(name) == name


def test_registry_names_are_valid_only_for_pull_references():
    name = "registry.example:5000/acme/model:tag"
    assert validate_model_identifier(name, allow_registry=True) == name
    with pytest.raises(ValueError):
        validate_model_identifier(name)
    assert model_identity("qwen") == model_identity("registry.ollama.ai/library/qwen:latest")
    assert model_identity("qwen:test") != model_identity("qwen:latest")


@pytest.mark.parametrize("name", ["host:99999/acme/model", "bad..host/acme/model", "host:0/acme/model"])
def test_invalid_registry_is_rejected(name):
    with pytest.raises(ValueError):
        validate_model_identifier(name, allow_registry=True)


def test_tagged_namespaced_catalogue_details_remain_supported(monkeypatch):
    requested = []
    def handler(request):
        requested.append(str(request.url))
        return httpx.Response(200, text='<p>acme/model:Q4_K_M 1GB · 4K context window · Text · 1 month ago</p>')
    original = httpx.AsyncClient
    transport = httpx.MockTransport(handler)
    monkeypatch.setattr(catalog.httpx, "AsyncClient", lambda **kwargs: original(transport=transport, **kwargs))
    result = asyncio.run(catalog.model_detail("acme/model:Q4_K_M"))
    assert requested == ["https://ollama.com/library/acme/model:Q4_K_M"]
    assert result["local_variants"][0]["tag"] == "acme/model:Q4_K_M"


def test_catalogue_search_ignores_traversal_links(monkeypatch):
    original = httpx.AsyncClient
    transport = httpx.MockTransport(lambda request: httpx.Response(200, text='<a href="/library/..">Bad</a><a href="/library/qwen3">qwen3 8B</a>'))
    monkeypatch.setattr(catalog.httpx, "AsyncClient", lambda **kwargs: original(transport=transport, **kwargs))
    assert [item["name"] for item in asyncio.run(catalog.search_models("qwen"))] == ["qwen3"]


def test_encoded_traversal_route_does_not_fetch_catalogue(monkeypatch):
    upstream = Mock()
    monkeypatch.setattr(catalog.httpx, "AsyncClient", upstream)
    origin = "http://127.0.0.1:8000"
    with TestClient(main.app, base_url=origin, client=("127.0.0.1", 50000)) as client:
        token = client.get("/api/local-session").json()["csrf_token"]
        response = client.get("/api/catalog/model/%252e%252e%2Fmodel", headers={"X-CSRF-Token": token})
    assert response.status_code == 400
    upstream.assert_not_called()
