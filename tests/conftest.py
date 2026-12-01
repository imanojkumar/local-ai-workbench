import asyncio
import socket
import sys
from pathlib import Path

import httpx
import pytest


ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.services import ollama_service as ollama


@pytest.fixture(autouse=True)
def prohibit_network_connections(monkeypatch):
    """Every HTTP interaction in this suite uses a synthetic transport."""
    def blocked(*_args, **_kwargs):
        raise AssertionError("Unexpected real connection during an isolated test")

    monkeypatch.setattr(socket, "create_connection", blocked)
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", blocked)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", blocked)


@pytest.fixture(autouse=True)
def reset_ollama_lifecycle_state():
    ollama._last_health = ollama._last_poll = ollama._health_probe = None
    ollama.activity.clear()
    task = ollama._startup_task
    if task is not None and not task.done():
        task.cancel()
    ollama._startup_task = None
    ollama._startup_error = None
    ollama._owned_process = None
    ollama._start_lock = asyncio.Lock()
    yield
    task = ollama._startup_task
    if task is not None and not task.done():
        task.cancel()
