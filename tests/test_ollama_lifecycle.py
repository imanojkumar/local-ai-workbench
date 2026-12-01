import asyncio
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import httpx

from app.services import ollama_service as ollama


def offline_error():
    return httpx.ConnectError("offline")


def test_already_running_does_not_spawn(monkeypatch):
    fetch = AsyncMock(return_value=[{"name": "qwen:test"}])
    spawn = Mock()
    monkeypatch.setattr(ollama, "_fetch_models", fetch)
    monkeypatch.setattr(ollama, "_spawn", spawn)

    result = asyncio.run(ollama.start())

    assert result["state"] == "connected"
    assert result["model_count"] == 1
    assert result["owned"] is False
    spawn.assert_not_called()


def test_connected_with_no_models_is_distinct(monkeypatch):
    monkeypatch.setattr(ollama, "_fetch_models", AsyncMock(return_value=[]))

    result = asyncio.run(ollama.status())

    assert result == {
        "state": "no_models",
        "connected": True,
        "model_count": 0,
        "owned": False,
        "management": "external",
        "can_restart": False,
    }


def test_missing_executable_returns_actionable_error(monkeypatch):
    monkeypatch.setattr(ollama, "_fetch_models", AsyncMock(side_effect=offline_error()))
    monkeypatch.setattr(ollama, "find_executable", Mock(return_value=None))

    result = asyncio.run(ollama.start())

    assert result["state"] == "error"
    assert "executable was not found" in result["error"]


def test_offline_start_succeeds_in_background(monkeypatch):
    process = Mock()
    process.poll.return_value = None
    fetch = AsyncMock(side_effect=[offline_error(), []])
    monkeypatch.setattr(ollama, "_fetch_models", fetch)
    monkeypatch.setattr(ollama, "find_executable", Mock(return_value=Path("C:/Ollama/ollama.exe")))
    monkeypatch.setattr(ollama, "_spawn", Mock(return_value=process))

    async def scenario():
        result = await ollama.start()
        await ollama._startup_task
        return result

    result = asyncio.run(scenario())

    assert result["state"] == "starting"
    assert result["owned"] is True
    assert result["management"] == "managed"
    assert ollama._startup_error is None


def test_startup_timeout_becomes_error(monkeypatch):
    process = Mock()
    process.poll.return_value = None
    monkeypatch.setattr(ollama, "_fetch_models", AsyncMock(side_effect=offline_error()))
    monkeypatch.setattr(ollama, "find_executable", Mock(return_value=Path("C:/Ollama/ollama.exe")))
    monkeypatch.setattr(ollama, "_spawn", Mock(return_value=process))
    monkeypatch.setattr(ollama, "STARTUP_TIMEOUT_SECONDS", 0)

    async def scenario():
        await ollama.start()
        await ollama._startup_task
        return await ollama.status()

    result = asyncio.run(scenario())

    assert result["state"] == "error"
    assert "startup timeout" in result["error"]


def test_concurrent_starts_spawn_only_once(monkeypatch):
    process = Mock()
    process.poll.return_value = None
    release = asyncio.Event()
    spawn = Mock(return_value=process)
    monkeypatch.setattr(ollama, "_fetch_models", AsyncMock(side_effect=offline_error()))
    monkeypatch.setattr(ollama, "find_executable", Mock(return_value=Path("C:/Ollama/ollama.exe")))
    monkeypatch.setattr(ollama, "_spawn", spawn)

    async def wait_until_released(_process):
        await release.wait()

    monkeypatch.setattr(ollama, "_wait_for_readiness", wait_until_released)

    async def scenario():
        first, second = await asyncio.gather(ollama.start(), ollama.start())
        release.set()
        await ollama._startup_task
        return first, second

    first, second = asyncio.run(scenario())

    assert first["state"] == second["state"] == "starting"
    spawn.assert_called_once()


def test_retry_reuses_owned_running_process(monkeypatch):
    process = Mock()
    process.poll.return_value = None
    ollama._owned_process = process
    ollama._startup_error = "Previous readiness check timed out."
    release = asyncio.Event()
    spawn = Mock()
    monkeypatch.setattr(ollama, "_fetch_models", AsyncMock(side_effect=offline_error()))
    monkeypatch.setattr(ollama, "_spawn", spawn)

    async def wait_until_released(_process):
        await release.wait()

    monkeypatch.setattr(ollama, "_wait_for_readiness", wait_until_released)

    async def scenario():
        result = await ollama.start()
        release.set()
        await ollama._startup_task
        return result

    result = asyncio.run(scenario())

    assert result["state"] == "starting"
    assert result["owned"] is True
    assert result["management"] == "managed"
    spawn.assert_not_called()


def test_restart_refuses_external_ollama(monkeypatch):
    monkeypatch.setattr(ollama, "_fetch_models", AsyncMock(return_value=[]))

    result = asyncio.run(ollama.restart())

    assert result["state"] == "no_models"
    assert result["management"] == "external"
    assert result["can_restart"] is False
    assert "cannot be restarted safely" in result["error"]


def test_restart_replaces_only_owned_process(monkeypatch):
    old_process = Mock()
    old_process.poll.return_value = None
    old_process.wait.return_value = 0
    new_process = Mock()
    new_process.poll.return_value = None
    ollama._owned_process = old_process
    monkeypatch.setattr(
        ollama, "find_executable", Mock(return_value=Path("C:/Ollama/ollama.exe"))
    )
    spawn = Mock(return_value=new_process)
    monkeypatch.setattr(ollama, "_spawn", spawn)
    monkeypatch.setattr(ollama, "_wait_for_readiness", AsyncMock())

    async def scenario():
        result = await ollama.restart()
        await ollama._startup_task
        return result

    result = asyncio.run(scenario())

    old_process.terminate.assert_called_once()
    spawn.assert_called_once()
    assert result["state"] == "starting"
    assert result["owned"] is True
    assert result["management"] == "managed"
