import asyncio
import ipaddress
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from app import main
from app.services import catalog_service as catalog, hardware, inference, model_advisor, ollama_service as ollama
from scripts import benchmark_gpt_oss as benchmark


ORIGIN = "http://127.0.0.1:8000"
CHAT = {"model": "gpt-oss:latest", "messages": [{"role": "user", "content": "Keep this turn"}], "system": "Keep this system text"}


@pytest.mark.parametrize("bad", [
    {"context_length": 4000}, {"context_length": "4096"}, {"max_tokens": 0},
    {"max_tokens": 32769}, {"keep_alive_seconds": -1}, {"keep_alive_seconds": 3601},
    {"keep_alive_seconds": True}, {"temperature": 2.1},
])
def test_inference_validation(bad):
    with pytest.raises(ValidationError):
        inference.ChatIn(**CHAT, **bad)


def mock_client(monkeypatch, handler):
    original = httpx.AsyncClient
    monkeypatch.setattr(ollama, "_async_client", lambda **kwargs: original(transport=httpx.MockTransport(handler), **kwargs))


def test_explicit_context_keeps_full_messages_and_uses_pinned_contract(monkeypatch):
    calls = []

    def handler(request):
        calls.append(request)
        if request.url.path == "/api/version":
            return httpx.Response(200, json={"version": "0.40.19"})
        if request.url.path == "/api/show":
            return httpx.Response(200, json={"model_info": {"general.architecture": "gptoss", "gptoss.context_length": 131072}})
        return httpx.Response(200, content=b'{"message":{"content":"ok"},"done":true,"eval_count":8,"eval_duration":2000000000}\n')

    mock_client(monkeypatch, handler)

    async def scenario():
        stream = await ollama.open_chat_stream({**CHAT, "context_length": 4096, "max_tokens": 256, "keep_alive_seconds": 0})
        assert [part async for part in stream] == ["ok"]
        assert stream.metrics == {"eval_count": 8, "eval_duration": 2000000000, "tokens_per_second": 4.0}

    asyncio.run(scenario())
    assert [request.url.path for request in calls] == ["/api/version", "/api/show", "/api/chat"]
    body = json.loads(calls[-1].content)
    assert body["options"] == {"temperature": 0.7, "num_ctx": 4096, "num_predict": 256}
    assert body["keep_alive"] == 0 and body["truncate"] is False and body["shift"] is False
    assert body["messages"] == [{"role": "system", "content": CHAT["system"]}, *CHAT["messages"]]


def test_auto_omits_implicit_runtime_overrides():
    body = inference.chat_body(CHAT)
    assert "num_ctx" not in body["options"] and "num_predict" not in body["options"]
    assert "keep_alive" not in body and "truncate" not in body


@pytest.mark.parametrize(("version", "maximum", "settings", "error"), [
    ("0.40.17", 32768, {"context_length": 4096}, ollama.ContextUnsupported),
    ("0.40.19", 16384, {"context_length": 32768}, ollama.ContextUnsupported),
    ("0.40.19", None, {"context_length": 65536}, ollama.ContextUnsupported),
    ("0.40.19", 32768, {"context_length": 2048, "max_tokens": 2048}, ollama.ContextError),
])
def test_unsafe_context_request_fails_before_generation(monkeypatch, version, maximum, settings, error):
    monkeypatch.setattr(ollama, "runner_version", AsyncMock(return_value=version))
    monkeypatch.setattr(ollama, "local_model_details", AsyncMock(return_value={
        "model_info": {"general.architecture": "test", "test.context_length": maximum},
    }))
    outgoing = Mock()
    monkeypatch.setattr(ollama, "_async_client", outgoing)
    with pytest.raises(error):
        asyncio.run(ollama.open_chat_stream({**CHAT, **settings}))
    outgoing.assert_not_called()


def test_ollama_prompt_overflow_is_typed_and_sanitized(monkeypatch):
    monkeypatch.setattr(ollama, "runner_version", AsyncMock(return_value="0.40.19"))
    monkeypatch.setattr(ollama, "local_model_details", AsyncMock(return_value={}))
    mock_client(monkeypatch, lambda request: httpx.Response(413, json={
        "error": "prompt is too large for context window; user text must stay private"
    }))
    with pytest.raises(ollama.ContextError) as error:
        asyncio.run(ollama.open_chat_stream(CHAT))
    assert "private" not in error.value.public_message


def test_chat_events_require_local_session_and_report_effective_metrics(monkeypatch):
    mock_client(monkeypatch, lambda request: httpx.Response(200, content=(
        b'{"message":{"content":"hi"},"done":false}\n{"done":true,"eval_count":2,"eval_duration":1000000000}\n'
    )))
    monkeypatch.setattr(ollama, "runner_version", AsyncMock(return_value="0.40.19"))
    monkeypatch.setattr(ollama, "local_model_details", AsyncMock(return_value={}))
    monkeypatch.setattr(ollama, "runtime_metadata", AsyncMock(return_value={"effective_context": 4096}))
    with TestClient(main.app, base_url=ORIGIN, client=("127.0.0.1", 45001)) as client:
        assert client.post("/api/chat", json={**CHAT, "events": True}).status_code == 403
        token = client.get("/api/local-session").json()["csrf_token"]
        out = client.post("/api/chat", json={**CHAT, "events": True},
                          headers={"Origin": ORIGIN, "X-CSRF-Token": token})
    assert out.headers["content-type"].startswith("application/x-ndjson")
    assert [json.loads(line) for line in out.text.splitlines()] == [
        {"type": "text", "text": "hi"},
        {"type": "done", "metrics": {"effective_context": 4096, "eval_count": 2,
                                     "eval_duration": 1000000000, "tokens_per_second": 2.0}},
    ]
    assert ollama.activity == {}


@pytest.mark.parametrize("initial_chunk", [False, True])
def test_asgi_disconnect_finishes_upstream_closure_and_releases_response(initial_chunk):
    async def scenario():
        release = asyncio.Event()
        closed = []

        async def body():
            try:
                if initial_chunk:
                    yield "partial"
                await asyncio.Event().wait()
            finally:
                await asyncio.sleep(0)  # body finalizer may see a cancelled AnyIO scope

        async def cleanup():
            await asyncio.sleep(0)
            closed.append("upstream closed")

        async def receive():
            if initial_chunk:
                await release.wait()
            return {"type": "http.disconnect"}

        async def send(message):
            if message["type"] == "http.response.body":
                release.set()

        response = main.ManagedResponse(body(), cleanup=cleanup)
        await asyncio.wait_for(response({"type": "http", "asgi": {"spec_version": "2.3"}}, receive, send), 1)
        assert closed == ["upstream closed"]

    asyncio.run(scenario())


def test_probe_delay_then_offline_and_recovery_preserves_active_chat_state(monkeypatch):
    online = {"state": "connected", "connected": True, "model_count": 2, "owned": False}
    unavailable = {"state": "temporarily_unavailable", "connected": False}
    disconnected = {"state": "offline", "connected": False}
    status = AsyncMock(side_effect=[online, unavailable, disconnected, online])
    monkeypatch.setattr(ollama, "status", status)

    async def scenario():
        initial = await asyncio.gather(ollama.monitored_status(1), ollama.monitored_status(1))
        assert initial == [online, online]
        assert status.await_count == 1
        ollama.activity.update(a="model_loading", b="generating")
        ollama._last_poll = None
        observed = await ollama.monitored_status(1)
        assert observed["state"] == "generating" and observed["health_delayed"] and observed["active_chats"] == 2
        ollama._last_poll = None
        assert (await ollama.monitored_status(1))["state"] == "offline"
        ollama._last_poll = None
        ollama.activity.clear()
        assert (await ollama.monitored_status(1))["state"] == "connected"

    asyncio.run(scenario())


def test_full_active_chat_disconnect_closes_upstream_and_allows_next_response(monkeypatch):
    seen = []

    class Blocking(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b'{"message":{"content":"partial"},"done":false}\n'
            await asyncio.Event().wait()

        async def aclose(self):
            await asyncio.sleep(0)
            seen.append("closed")

    async def version():
        return "0.40.19"

    monkeypatch.setattr(ollama, "runner_version", version)
    monkeypatch.setattr(ollama, "local_model_details", AsyncMock(return_value={}))
    monkeypatch.setattr(ollama, "runtime_metadata", AsyncMock(return_value={}))
    def upstream(request):
        if not seen:
            return httpx.Response(200, stream=Blocking())
        return httpx.Response(200, content=b'{"message":{"content":"recovered"},"done":true}\n')

    mock_client(monkeypatch, upstream)

    async def scenario():
        reached = asyncio.Event()
        request = SimpleNamespace(is_disconnected=AsyncMock(return_value=False))
        response = await main.chat(inference.ChatIn(**CHAT, events=True), request)

        async def receive():
            await reached.wait()
            return {"type": "http.disconnect"}

        async def send(message):
            if message["type"] == "http.response.body" and b"partial" in message.get("body", b""):
                reached.set()

        await asyncio.wait_for(response({"type": "http", "asgi": {"spec_version": "2.3"}}, receive, send), 1)
        assert seen == ["closed"] and ollama.activity == {}
        replacement = await main.chat(inference.ChatIn(**CHAT, events=True), request)
        recovery = []

        async def collect(message):
            recovery.append(message.get("body", b""))

        async def no_disconnect():
            await asyncio.Event().wait()

        await replacement({"type": "http", "asgi": {"spec_version": "2.3"}}, no_disconnect, collect)
        assert b"recovered" in b"".join(recovery) and ollama.activity == {}

    asyncio.run(scenario())


def test_snapshot_cannot_show_starting_when_owned_process_stops_during_probe(tmp_path):
    import logging
    from launcher.controller import BackendProbe, WorkbenchController
    controller = WorkbenchController(tmp_path, logging.getLogger("rc5-test"), tmp_path / "tray.log", api=Mock())
    controller._backend_process = Mock()

    def probe():
        controller._backend_process = None
        return BackendProbe(recognized=False, port_in_use=True, owned=True, transient=True)

    controller.probe_backend = probe
    assert controller.snapshot().workbench_state == "stopped"
    controller._stopping = True
    assert controller.snapshot().workbench_state == "stopping"


def test_semantic_download_stats_for_synthetic_catalogue_cards():
    path = Path(__file__).parent / "fixtures/catalog-search-synthetic.html"
    rows = catalog.parse_search(path.read_text(encoding="utf-8"))
    assert [row["name"] for row in rows] == ["test-harbor", "test-lantern", "test-orchard", "test-cloud", "changed-markup"]
    harbor, lantern, orchard, cloud, changed = rows
    assert harbor["downloads_value"] == 23489012 and harbor["parameters"] == ["2b", "11b"]
    assert lantern["downloads"] == "7,123,045" and lantern["description"] == "A mock reasoning entry."
    assert orchard["downloads_value"] == 306128 and orchard["variants"] == 4
    assert cloud["downloads"] is None and "12B" in cloud["description"]
    assert changed["downloads"] is None and not changed["parameters"]


def test_variant_rows_keep_cloud_and_unknown_distinct():
    rows = catalog.parse_variants("""
    <a href="/library/gpt-oss:20b">gpt-oss:20b abc • 14GB • 128K context window • Text input • 1 month ago</a>
    <a href="/library/gpt-oss:20b">gpt-oss:20b</a>
    <a href="/library/gpt-oss:20b-cloud">gpt-oss:20b-cloud abc • Low Usage • 128K context window • Text</a>
    <a href="/library/gpt-oss:unmeasured">gpt-oss:unmeasured</a>
    """, "gpt-oss")
    assert rows[0]["local"] and rows[0]["download_bytes"] == 14_000_000_000
    assert rows[1]["cloud"] and not rows[1]["local"]
    assert not rows[2]["cloud"] and not rows[2]["local"]


def test_effective_storage_only_blocks_when_independently_known(monkeypatch):
    from app.services import setup_settings
    monkeypatch.setattr(setup_settings, "inherited_model_path", lambda: r"D:\ConfiguredOnly")
    monkeypatch.setattr(ollama, "owned_model_path", lambda: None)
    info = model_advisor.download_storage("qwen3:0.6b")
    assert info["configured_path"] and info["effective_path"] is None and not info["blocked"]
    monkeypatch.setattr(ollama, "owned_model_path", lambda: r"D:\OwnedOnly")
    monkeypatch.setattr(setup_settings, "writable_ancestor", lambda path: path)
    monkeypatch.setattr(model_advisor.shutil, "disk_usage", lambda path: SimpleNamespace(free=0))
    assert model_advisor.download_storage("qwen3:0.6b")["blocked"]


def test_duplicate_pull_and_low_space_are_blocked_before_upstream(monkeypatch):
    from app.services.model_identifiers import model_identity
    pull = Mock()
    monkeypatch.setattr(ollama, "pull_stream", pull)
    monkeypatch.setattr(model_advisor, "download_review", AsyncMock(return_value={"blocked": False}))
    with TestClient(main.app, base_url=ORIGIN, client=("127.0.0.1", 45001)) as client:
        token = client.get("/api/local-session").json()["csrf_token"]
        headers = {"Origin": ORIGIN, "X-CSRF-Token": token}
        preview = client.post("/api/pull/preview", headers=headers, json={"name": "qwen3:0.6b"})
        request = {"name": "qwen3:0.6b", "informed": True, "confirmation": preview.json()["confirmation"]}
        key = model_identity(request["name"])
        main._pulls.add(key)
        try:
            assert client.post("/api/pull", json=request, headers=headers).status_code == 409
        finally:
            main._pulls.discard(key)
        monkeypatch.setattr(model_advisor, "download_storage", lambda name: {"blocked": True})
        assert client.post("/api/pull", json=request, headers=headers).status_code == 409
    pull.assert_not_called()


def test_listener_exposure_distinguishes_wildcard_and_unrelated_process():
    ip = ipaddress.ip_address
    assert hardware.listener_exposure([(ip("::"), 11434, 12)], "127.0.0.1", 11434)
    assert hardware.listener_exposure([(ip("127.0.0.1"), 11434, 12), (ip("::"), 11434, 13)], "127.0.0.1", 11434) is False
    assert hardware.listener_exposure([], "127.0.0.1", 11434) is None


def test_already_installed_unknown_catalogue_model_ranks_before_downloads():
    profile = {"memory": {"available_bytes": 1_000_000_000}, "gpus": []}
    result = model_advisor.recommend(profile, installed=["gpt-oss:latest"], free_bytes=None, context=4096,
                                     installed_details=[{"name": "gpt-oss:latest", "size": 14_000_000_000}])
    top = result["models"][0]
    assert top["installed"] is True and top["suitability"] == "limited"
    assert top["installed_bytes"] == 14_000_000_000 and top["bytes"] is None


def test_advisor_prioritizes_purpose_and_does_not_double_count_available_vram():
    gpus = [{"kind": "discrete", "dedicated_bytes": 8 * 1024**3, "available_vram_bytes": 1,
             "direct3d12": True, "shared_limit_bytes": 20 * 1024**3}]
    result = model_advisor.recommend({"memory": {"available_bytes": 2 * 1024**3}, "gpus": gpus},
                                     installed=[], free_bytes=None, context=4096, purpose="coding")
    assert result["models"][0]["id"] == "qwen2.5-coder:3b"
    assert all(model["suitability"] != "gpu_candidate" for model in result["models"])


def test_benchmark_reuses_identical_payload_and_records_available_metrics():
    requests = []

    def upstream(request):
        if request.url.path == "/api/ps":
            return httpx.Response(200, json={"models": [{"name": benchmark.MODEL, "context_length": 4096, "size": 10, "size_vram": 2}]})
        requests.append(json.loads(request.content))
        return httpx.Response(200, text='{"message":{"thinking":"private reasoning"}}\n{"message":{"content":"response"},"done":true,"load_duration":42,"eval_count":2,"eval_duration":1000000000}\n')

    with httpx.Client(transport=httpx.MockTransport(upstream)) as client:
        values = iter((0.0, 2.0, 3.0))
        first = benchmark.run_trial(client, 4096, "cold", clock=lambda: next(values))
        second = benchmark.run_trial(client, 4096, "warm")
    assert requests[0] == requests[1]
    assert first["first_visible_token_seconds"] == 2.0 and first["elapsed_seconds"] == 3.0
    assert first["effective_context"] == 4096 and first["model_vram_fraction"] == 0.2
    assert second["ollama_metrics"]["tokens_per_second"] == 2.0
    assert "private reasoning" not in json.dumps(first)
