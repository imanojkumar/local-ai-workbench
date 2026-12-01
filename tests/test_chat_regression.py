import asyncio
import json
from contextlib import suppress
from pathlib import Path

import httpx
import pytest

from app.services import ollama_service as ollama


PAYLOAD = {
    "model": "gpt-oss:latest",
    "messages": [{"role": "user", "content": "hello"}],
    "system": "Be concise.",
    "temperature": 0.2,
}


def install_transport(monkeypatch, handler):
    def local_upstream(request):
        if request.url.path == "/api/version":
            return httpx.Response(200, json={"version": "0.40.19"})
        if request.url.path == "/api/show":
            return httpx.Response(200, json={"model_info": {"general.architecture": "test"}})
        return handler(request)

    transport = httpx.MockTransport(local_upstream)
    monkeypatch.setattr(
        ollama,
        "_async_client",
        lambda **kwargs: httpx.AsyncClient(transport=transport, **kwargs),
    )


async def collect(stream):
    return "".join([chunk async for chunk in stream])


def test_native_ollama_generation_streams_content(monkeypatch):
    captured = {}

    def handler(request):
        captured.update(json.loads(request.content))
        return httpx.Response(
            200,
            content=(
                b'{"message":{"content":"hello"},"done":false}\n'
                b'{"message":{"content":" world"},"done":true}\n'
            ),
        )

    install_transport(monkeypatch, handler)

    assert asyncio.run(collect(ollama.chat_stream(PAYLOAD))) == "hello world"
    assert captured["model"] == "gpt-oss:latest:local"
    assert captured["stream"] is True
    assert captured["messages"][0]["role"] == "system"


def test_model_allocation_error_is_sanitized(monkeypatch):
    def handler(_request):
        return httpx.Response(
            500,
            json={"error": "failed to allocate CUDA_Host buffer at C:/private/path"},
        )

    install_transport(monkeypatch, handler)

    with pytest.raises(ollama.ModelLoadError) as raised:
        asyncio.run(collect(ollama.chat_stream(PAYLOAD)))

    assert "private" not in raised.value.public_message
    assert raised.value.code == "model_load_failed"


def test_ollama_connection_failure_is_distinct(monkeypatch):
    def handler(request):
        raise httpx.ConnectError("offline", request=request)

    install_transport(monkeypatch, handler)

    with pytest.raises(ollama.OllamaUnavailableError):
        asyncio.run(collect(ollama.chat_stream(PAYLOAD)))


def test_partial_stream_then_connection_interruption(monkeypatch):
    class BrokenStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b'{"message":{"content":"partial"},"done":false}\n'
            raise httpx.ReadError("connection closed")

    install_transport(
        monkeypatch,
        lambda _request: httpx.Response(200, stream=BrokenStream()),
    )

    async def scenario():
        stream = ollama.chat_stream(PAYLOAD)
        assert await anext(stream) == "partial"
        with pytest.raises(ollama.OllamaStreamError):
            await anext(stream)

    asyncio.run(scenario())


def test_slow_first_token_is_not_timed_out(monkeypatch):
    class SlowStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            await asyncio.sleep(0.02)
            yield b'{"message":{"content":"ready"},"done":true}\n'

    install_transport(
        monkeypatch,
        lambda _request: httpx.Response(200, stream=SlowStream()),
    )

    assert asyncio.run(collect(ollama.chat_stream(PAYLOAD))) == "ready"


def test_stream_cancellation_closes_upstream(monkeypatch):
    class BlockingStream(httpx.AsyncByteStream):
        def __init__(self):
            self.entered = asyncio.Event()
            self.closed = False

        async def __aiter__(self):
            self.entered.set()
            await asyncio.Event().wait()
            yield b""

        async def aclose(self):
            self.closed = True

    upstream = BlockingStream()
    install_transport(
        monkeypatch,
        lambda _request: httpx.Response(200, stream=upstream),
    )

    async def scenario():
        stream = ollama.chat_stream(PAYLOAD)
        pending = asyncio.create_task(anext(stream))
        await upstream.entered.wait()
        pending.cancel()
        with suppress(asyncio.CancelledError):
            await pending
        await stream.aclose()

    asyncio.run(scenario())
    assert upstream.closed is True


def test_browser_chat_has_specific_failure_classification():
    source = (Path(__file__).parents[1] / "frontend" / "js" / "app.js").read_text(
        encoding="utf-8"
    )

    assert "Model could not be loaded" in source
    assert "Ollama unavailable" in source
    assert "Stream interrupted" in source
    assert "Backend unavailable" in source
    assert "chatResponseError(r)" in source
