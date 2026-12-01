import asyncio
import json
import os
import shutil
import subprocess
import time
from pathlib import Path
from urllib.parse import urlparse

import httpx
from anyio import CancelScope
from .model_identifiers import local_model_identity, model_identity, validate_model_identifier
from . import inference, setup_settings
from app.external_process import external_dll_search, external_environment
from app.runtime_paths import configuration_defaults


def _configured_base():
    base = os.getenv("OLLAMA_BASE_URL", "").strip()
    if not base:
        base = setup_settings.load_settings().get("ollama_endpoint") or configuration_defaults()["ollama_base_url"]
    try:
        return setup_settings.local_endpoint(base)
    except ValueError:
        return None


BASE = _configured_base()
LOCAL_RUNNER_VERSIONS = {"0.40.18", "0.40.19"}
MAX_UPSTREAM_RECORD_BYTES = 512 * 1024
STARTUP_TIMEOUT_SECONDS = 20.0
POLL_INTERVAL_SECONDS = 0.5

_start_lock = asyncio.Lock()
_startup_task = None
_startup_error = None
_owned_process = None
activity = {}
_last_health = None
_last_poll = None
_health_probe = None


class ChatServiceError(RuntimeError):
    code = "ollama_inference_failed"
    public_message = "Ollama could not complete the inference request."
    status_code = 502


class OllamaUnavailableError(ChatServiceError):
    code = "ollama_unavailable"
    public_message = "Ollama became unavailable before inference could start."
    status_code = 503


class ModelLoadError(ChatServiceError):
    code = "model_load_failed"
    public_message = "Ollama could not load this model with the available memory."


class OllamaStreamError(ChatServiceError):
    code = "stream_interrupted"
    public_message = "The Ollama response stream was interrupted."


class ContextError(ChatServiceError):
    code = "context_overflow"
    public_message = "This conversation exceeds the available context. Increase context or start a new conversation."
    status_code = 422


class ContextUnsupported(ChatServiceError):
    code = "context_unsupported"
    public_message = "This Ollama version or model does not support verified explicit context control. Use Runtime default."
    status_code = 422


class LocalityUnverified(ChatServiceError):
    code = "locality_unverified"
    public_message = "Choose a verified locally installed model. Cloud inference and unverified runtimes are unavailable."
    status_code = 422


class ResponseTooLarge(ChatServiceError):
    code = "response_too_large"
    public_message = "The response reached the Workbench size limit. Earlier text was retained."


def _async_client(**kwargs):
    kwargs.update(trust_env=False, follow_redirects=False)
    return httpx.AsyncClient(**kwargs)


def local_model_ref(name):
    local_model_identity(name)
    return f"{name}:local"


async def bounded_lines(response, limit=MAX_UPSTREAM_RECORD_BYTES):
    pending = bytearray()
    async for block in response.aiter_bytes():
        parts = block.split(b"\n")
        for i, part in enumerate(parts):
            if len(pending) + len(part) > limit:
                raise ResponseTooLarge()
            pending.extend(part)
            if i < len(parts) - 1:
                yield bytes(pending)
                pending.clear()
    if pending:
        yield bytes(pending)


def _chat_error(detail):
    normalized = str(detail).lower()
    if "context" in normalized and any(word in normalized for word in ("exceed", "overflow", "too long", "too large", "maximum", "no space")):
        return ContextError()
    if "failed to allocate" in normalized or "error loading model" in normalized:
        return ModelLoadError()
    return ChatServiceError()


async def response_error_detail(response):
    try:
        line = await anext(bounded_lines(response, limit=65536), b"")
        return json.loads(line).get("error", "")
    except (ValueError, AttributeError, ChatServiceError, httpx.HTTPError):
        return ""


class OllamaChatStream:
    def __init__(self, client, response_context, response):
        self._client = client
        self._response_context = response_context
        self._lines = bounded_lines(response)
        self._closed = False
        self.completed = False
        self.metrics = {}

    def __aiter__(self):
        return self

    async def __anext__(self):
        try:
            while True:
                line = await anext(self._lines)
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except json.JSONDecodeError as exc:
                    raise OllamaStreamError() from exc
                if not isinstance(obj, dict):
                    raise OllamaStreamError()
                if obj.get("error"):
                    raise _chat_error(obj["error"])
                if obj.get("done") is True:
                    self.completed = True
                    self.metrics = inference.response_metrics(obj)
                message = obj.get("message")
                content = message.get("content") if isinstance(message, dict) else None
                if isinstance(content, str) and content:
                    return content
                if self.completed:
                    raise StopAsyncIteration
        except StopAsyncIteration:
            await self.aclose()
            if not self.completed:
                raise OllamaStreamError() from None
            raise
        except asyncio.CancelledError:
            await self.aclose()
            raise
        except ChatServiceError:
            await self.aclose()
            raise
        except httpx.HTTPError as exc:
            await self.aclose()
            raise OllamaStreamError() from exc

    async def aclose(self):
        if self._closed:
            return
        self._closed = True
        with CancelScope(shield=True):
            try:
                await self._response_context.__aexit__(None, None, None)
            finally:
                await self._client.aclose()


async def runtime_metadata(name, *, maximum=True, running=True):
    ref = local_model_ref(name)
    result = {"model_max_context": None, "effective_context": None, "loaded_bytes": None, "vram_bytes": None}
    if BASE is None:
        return result
    if maximum and await runner_version() in LOCAL_RUNNER_VERSIONS:
        try:
            result["model_max_context"] = inference.model_context(await local_model_details(ref))
        except LocalityUnverified:
            pass
    if not running:
        return result
    async with _async_client(timeout=2.0, trust_env=False) as client:
        if running:
            try:
                response = await client.get(f"{BASE}/api/ps")
                response.raise_for_status()
                for row in response.json().get("models") or []:
                    if isinstance(row, dict) and _same_model(name, row.get("name") or row.get("model")):
                        for key, source in (("effective_context", "context_length"), ("loaded_bytes", "size"), ("vram_bytes", "size_vram")):
                            if type(row.get(source)) is int and row[source] >= 0:
                                result[key] = row[source]
                        break
            except (httpx.HTTPError, ValueError, AttributeError, TypeError):
                pass
    return result


async def runner_version():
    if BASE is None:
        return None
    try:
        async with _async_client(timeout=2.0, trust_env=False) as client:
            response = await client.get(f"{BASE}/api/version")
            response.raise_for_status()
            return response.json().get("version")
    except (httpx.HTTPError, ValueError, AttributeError):
        return None


async def open_chat_stream(payload):
    if BASE is None:
        raise LocalityUnverified()
    try:
        name = local_model_ref(payload["model"])
    except ValueError:
        raise LocalityUnverified() from None
    requested = payload.get("context_length")
    version = await runner_version()
    guard = inference.supports_overflow_guard(version)
    if requested and not guard:
        raise ContextUnsupported()
    if version not in LOCAL_RUNNER_VERSIONS:
        raise LocalityUnverified()
    metadata = await local_model_details(name)
    if requested:
        limit = inference.model_context(metadata)
        if (not limit and requested > 32768) or (limit and requested > limit):
            raise ContextUnsupported()
        if (payload.get("max_tokens") or 0) >= requested:
            raise ContextError()
    body = inference.chat_body({**payload, "model": name}, guard=guard)
    client = _async_client(timeout=httpx.Timeout(None, connect=5.0), trust_env=False)
    response_context = client.stream("POST", f"{BASE}/api/chat", json=body)
    try:
        response = await response_context.__aenter__()
    except asyncio.CancelledError:
        with CancelScope(shield=True):
            await client.aclose()
        raise
    except httpx.HTTPError as exc:
        await client.aclose()
        raise OllamaUnavailableError() from exc

    if not response.is_success:
        try:
            error = _chat_error(await response_error_detail(response))
        finally:
            with CancelScope(shield=True):
                try:
                    await response_context.__aexit__(None, None, None)
                finally:
                    await client.aclose()
        raise error

    return OllamaChatStream(client, response_context, response)


async def local_model_details(ref):
    # Explicit local sourcing also protects inference if a model alias changes
    # after the metadata check. Only reviewed upstream versions use this format.
    try:
        async with _async_client(timeout=3.0, trust_env=False) as client:
            response = await client.post(f"{BASE}/api/show", json={"model": ref})
            response.raise_for_status()
            info = response.json()
        if (isinstance(info, dict) and not info.get("remote_host") and not info.get("remote_model")
                and isinstance(info.get("model_info"), dict)
                and isinstance(info["model_info"].get("general.architecture"), str)
                and info["model_info"]["general.architecture"]):
            return info
    except (httpx.HTTPError, ValueError):
        pass
    raise LocalityUnverified()


def _owned_process_running():
    return _owned_process is not None and _owned_process.poll() is None


async def _fetch_models(timeout=3):
    if BASE is None:
        raise ValueError("Only local Ollama endpoints are supported.")
    async with _async_client(timeout=timeout, trust_env=False) as client:
        response = await client.get(f"{BASE}/api/tags")
        response.raise_for_status()
        payload = response.json()
        if not isinstance(payload, dict) or not isinstance(payload.get("models"), list):
            raise ValueError("Invalid installed-model inventory")
        return payload["models"]


async def health():
    try:
        await _fetch_models()
        return True
    except Exception:
        return False


async def status():
    if BASE is None:
        return {**unavailable_status(), "state": "error",
                "error": "Only a valid loopback Ollama endpoint is supported."}
    global _startup_error

    timed_out = False
    try:
        found_models = await _fetch_models()
        _startup_error = None
        owned = _owned_process_running()
        return {
            "state": "connected" if found_models else "no_models",
            "connected": True,
            "model_count": len(found_models),
            "owned": owned,
            "management": "managed" if owned else "external",
            "can_restart": owned,
        }
    except httpx.TimeoutException:
        timed_out = True
    except httpx.ConnectError:
        pass
    except (httpx.HTTPError, ValueError):
        timed_out = True
    except Exception:
        timed_out = True

    if _startup_task is not None and not _startup_task.done():
        return {
            "state": "starting",
            "connected": False,
            "model_count": 0,
            "owned": _owned_process_running(),
            "management": "managed" if _owned_process_running() else "none",
            "can_restart": _owned_process_running(),
            "message": "Ollama is starting.",
        }

    if _startup_error:
        return {
            "state": "error",
            "connected": False,
            "model_count": 0,
            "owned": _owned_process_running(),
            "management": "managed" if _owned_process_running() else "none",
            "can_restart": _owned_process_running(),
            "error": _startup_error,
        }

    if timed_out:
        return unavailable_status()

    return {
        "state": "offline",
        "connected": False,
        "model_count": 0,
        "owned": False,
        "management": "none",
        "can_restart": False,
    }


def unavailable_status():
    owned = _owned_process_running()
    starting = _startup_task is not None and not _startup_task.done()
    return {
        "state": "starting" if starting else "temporarily_unavailable",
        "connected": False,
        "model_count": 0,
        "owned": owned,
        "management": "managed" if owned else "unknown",
        "can_restart": owned and not starting,
        "message": "Waiting for the local Ollama API. Try again or check Ollama logs.",
    }


async def _observe_status(timeout):
    global _last_health, _last_poll
    began = time.monotonic()
    try:
        observed = await asyncio.wait_for(status(), timeout)
    except (TimeoutError, httpx.TimeoutException):
        observed = unavailable_status()
    except Exception:
        observed = unavailable_status()
    previous = _last_poll[1]["state"] if _last_poll else None
    state = observed["state"]
    if state != previous and (state in {"offline", "temporarily_unavailable"} or previous in {"offline", "temporarily_unavailable"}):
        inference.log_event("ollama_probe_transition", state=state, previous=previous,
                            reason={"offline": "connection_failure", "temporarily_unavailable": "probe_deadline_or_error"}.get(state),
                            latency_ms=round((time.monotonic() - began) * 1000))
    if observed["connected"]:
        _last_health = (time.monotonic(), observed)
    elif state == "offline":
        _last_health = None
    _last_poll = (time.monotonic(), observed)
    return observed


async def monitored_status(timeout):
    global _health_probe
    now = time.monotonic()
    if _last_poll and now - _last_poll[0] < 1.5:
        observed = _last_poll[1]
    else:
        if _health_probe is None or _health_probe.done():
            _health_probe = asyncio.create_task(_observe_status(timeout))
        observed = await asyncio.shield(_health_probe)
    state = observed["state"]
    if state == "temporarily_unavailable" and _last_health and now - _last_health[0] <= 8:
        observed = {**_last_health[1], "state": "health_delayed", "health_delayed": True}
    if activity and observed["state"] in {"connected", "no_models", "health_delayed"}:
        # Real connectivity errors still win over an active request.
        phase = "generating" if "generating" in activity.values() else "model_loading"
        return {**observed, "state": phase, "active_chats": len(activity)}
    return observed


def _configured_executable():
    configured = os.getenv("OLLAMA_EXECUTABLE", "").strip() or setup_settings.load_settings().get("ollama_executable")
    if not configured:
        return None

    candidate = Path(configured).expanduser()
    if not candidate.is_absolute():
        return None
    candidate = candidate.resolve()
    if candidate.name.lower() not in {"ollama.exe", "ollama"} or not candidate.is_file():
        return None
    return candidate


def find_executable():
    configured = _configured_executable()
    if configured:
        return configured

    on_path = shutil.which("ollama")
    if on_path:
        candidate = Path(on_path).resolve()
        if candidate.is_file():
            return candidate

    for location in setup_settings.installation_records():
        if location is not None:
            candidate = location / "ollama.exe"
            if candidate.is_file():
                return candidate.resolve()

    local_app_data = os.getenv("LOCALAPPDATA", "").strip()
    if local_app_data:
        for relative in (
            Path("Programs") / "Ollama" / "ollama.exe",
            Path("Ollama") / "ollama.exe",
        ):
            candidate = (Path(local_app_data) / relative).resolve()
            if candidate.is_file():
                return candidate
    return None


def _start_environment():
    if BASE is None:
        raise RuntimeError("Automatic startup requires a loopback OLLAMA_BASE_URL.")
    parsed = urlparse(BASE)
    if parsed.scheme != "http" or parsed.hostname not in {"127.0.0.1", "localhost", "::1"}:
        raise RuntimeError("Automatic startup requires a loopback OLLAMA_BASE_URL.")
    if parsed.path not in {"", "/"} or parsed.query or parsed.fragment:
        raise RuntimeError("OLLAMA_BASE_URL must identify the local Ollama API root.")

    environment = external_environment()
    environment["OLLAMA_HOST"] = parsed.netloc
    environment["OLLAMA_NO_CLOUD"] = "1"
    if "OLLAMA_MODELS" not in environment:
        model_store = setup_settings.inherited_model_path() or setup_settings.load_settings().get("model_path")
        if model_store:
            environment["OLLAMA_MODELS"] = model_store
    return environment


def _spawn(executable):
    global _spawned_model_path
    creation_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    environment = _start_environment()
    with external_dll_search():
        process = subprocess.Popen(
            [str(executable), "serve"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            shell=False,
            creationflags=creation_flags,
            env=environment,
        )
    _spawned_model_path = environment.get("OLLAMA_MODELS") or str(Path.home() / ".ollama" / "models")
    return process


_spawned_model_path = None


def owned_model_path():
    return _spawned_model_path if _owned_process_running() else None


async def _wait_for_readiness(process):
    global _startup_error

    loop = asyncio.get_running_loop()
    deadline = loop.time() + STARTUP_TIMEOUT_SECONDS
    while loop.time() < deadline:
        if process.poll() is not None:
            _startup_error = (
                f"Ollama exited before becoming ready (exit code {process.returncode})."
            )
            return
        try:
            await _fetch_models(timeout=2)
            _startup_error = None
            return
        except Exception:
            await asyncio.sleep(POLL_INTERVAL_SECONDS)
    _startup_error = "Ollama did not become ready before the startup timeout."


async def start():
    global _owned_process, _startup_error, _startup_task

    async with _start_lock:
        current = await status()
        if current["state"] in {"connected", "no_models", "starting", "temporarily_unavailable"}:
            return current

        if _owned_process_running():
            _startup_error = None
            _startup_task = asyncio.create_task(_wait_for_readiness(_owned_process))
            return {
                "state": "starting",
                "connected": False,
                "model_count": 0,
                "owned": True,
                "management": "managed",
                "message": "Workbench is checking the Ollama process it already started.",
            }

        executable = find_executable()
        if executable is None:
            _startup_error = (
                "Ollama executable was not found. Install Ollama or set "
                "OLLAMA_EXECUTABLE to its absolute path before starting Workbench."
            )
            return await status()

        try:
            _owned_process = _spawn(executable)
        except (OSError, RuntimeError) as exc:
            _startup_error = f"Ollama could not be started: {exc}"
            return await status()

        _startup_error = None
        _startup_task = asyncio.create_task(_wait_for_readiness(_owned_process))
        return {
            "state": "starting",
            "connected": False,
            "model_count": 0,
            "owned": True,
            "management": "managed",
            "message": "Ollama startup was requested.",
        }


async def restart():
    global _owned_process, _startup_error, _startup_task

    async with _start_lock:
        if not _owned_process_running():
            current = await status()
            return {
                **current,
                "can_restart": False,
                "error": "Ollama was not started by this Workbench session and cannot be restarted safely.",
            }

        process = _owned_process
        if _startup_task is not None and not _startup_task.done():
            _startup_task.cancel()
        try:
            process.terminate()
            await asyncio.to_thread(process.wait, timeout=5)
        except subprocess.TimeoutExpired:
            _startup_error = "The Workbench-owned Ollama process did not stop in time."
            return {
                "state": "error",
                "connected": False,
                "model_count": 0,
                "owned": True,
                "management": "managed",
                "can_restart": False,
                "error": _startup_error,
            }
        except OSError as exc:
            _startup_error = f"The Workbench-owned Ollama process could not be stopped: {exc}"
            return {
                "state": "error",
                "connected": False,
                "model_count": 0,
                "owned": _owned_process_running(),
                "management": "managed" if _owned_process_running() else "none",
                "can_restart": False,
                "error": _startup_error,
            }

        _owned_process = None
        _startup_task = None
        executable = find_executable()
        if executable is None:
            _startup_error = "Ollama stopped, but its executable could not be found for restart."
            return {
                "state": "error",
                "connected": False,
                "model_count": 0,
                "owned": False,
                "management": "none",
                "can_restart": False,
                "error": _startup_error,
            }

        try:
            _owned_process = _spawn(executable)
        except (OSError, RuntimeError) as exc:
            _startup_error = f"Ollama stopped but could not be restarted: {exc}"
            return {
                "state": "error",
                "connected": False,
                "model_count": 0,
                "owned": False,
                "management": "none",
                "can_restart": False,
                "error": _startup_error,
            }

        _startup_error = None
        _startup_task = asyncio.create_task(_wait_for_readiness(_owned_process))
        return {
            "state": "starting",
            "connected": False,
            "model_count": 0,
            "owned": True,
            "management": "managed",
            "can_restart": False,
            "message": "The Workbench-owned Ollama process is restarting.",
        }


async def models():
    visible = []
    for row in await _fetch_models(timeout=8):
        if not isinstance(row, dict) or row.get("remote_host") or row.get("remote_model"):
            continue
        try:
            local_model_identity(row.get("name") or row.get("model"))
        except ValueError:
            continue
        visible.append(row)
    return visible


async def chat_stream(payload):
    stream = await open_chat_stream(payload)
    try:
        async for chunk in stream:
            yield chunk
    finally:
        await stream.aclose()


def _pull_event(event):
    return json.dumps(event, ensure_ascii=True) + "\n"


def _pull_error(detail="", status_code=None):
    """Classify failures without exposing upstream paths, credentials or bodies."""
    detail = str(detail).lower()
    if any(text in detail for text in ("disk full", "no space left", "not enough space", "insufficient disk")):
        return {"code": "download_disk_full", "error": "The model drive is full. Free disk space on that drive, then retry."}
    if any(text in detail for text in ("permission denied", "access is denied", "access denied")):
        return {"code": "download_permission_denied", "error": "Ollama cannot write to its model directory. Check its permissions, then retry."}
    if status_code in {401, 403}:
        return {"code": "download_access_denied", "error": "Ollama could not access this model. Check the model name and registry access."}
    if status_code == 404:
        return {"code": "download_not_found", "error": "The model or tag was not found. Choose an available variant."}
    if any(text in detail for text in ("timeout", "timed out", "connection", "network", "lookup", "tls")):
        return {"code": "download_network_error", "error": "The download connection failed. Check the network and Ollama, then retry."}
    return {"code": "download_server_error", "error": "Ollama could not finish the download. Check Ollama logs and retry."}


def _same_model(requested, installed):
    try:
        return model_identity(requested) == model_identity(installed)
    except ValueError:
        return False


async def pull_stream(name):
    """Forward progress, but emit success only after terminal AND inventory checks.

    Closing/cancelling this iterator closes its upstream request. Partial blobs
    and other installed models are left entirely under Ollama's management.
    """
    local_model_identity(name, official_registry=True)
    terminal = False
    try:
        async with _async_client(timeout=httpx.Timeout(60.0, connect=5.0)) as client:
            async with client.stream(
                "POST", f"{BASE}/api/pull", json={"model": name, "stream": True}
            ) as response:
                if not response.is_success:
                    detail = await response_error_detail(response)
                    yield _pull_event(_pull_error(detail, response.status_code))
                    return
                async for line in bounded_lines(response, limit=65_536):
                    if not line.strip():
                        continue
                    try:
                        event = json.loads(line)
                    except ValueError:
                        event = None
                    if not isinstance(event, dict) or not isinstance(event.get("status", ""), str):
                        yield _pull_event({"code": "download_invalid_stream", "error": "Ollama returned invalid download progress. Check Ollama and retry."})
                        return
                    if event.get("error"):
                        yield _pull_event(_pull_error(event["error"]))
                        return
                    if event.get("status") == "success":
                        terminal = True
                    elif terminal or not event.get("status"):
                        yield _pull_event({"code": "download_invalid_stream", "error": "Ollama returned invalid download progress. Check Ollama and retry."})
                        return
                    else:
                        # Never forward an unverified upstream success marker.
                        progress = {key: event[key] for key in ("status", "digest", "total", "completed") if key in event}
                        yield _pull_event(progress)
        if not terminal:
            yield _pull_event({"code": "download_incomplete", "error": "The download ended before completion. Check the connection and retry."})
            return
        try:
            inventory = await models()
        except Exception:
            yield _pull_event({"code": "download_verification_failed", "error": "Download completion could not be verified. Check Ollama and retry to verify the model."})
            return
        if not any(_same_model(name, item.get("name") or item.get("model", "")) for item in inventory if isinstance(item, dict)):
            yield _pull_event({"code": "download_model_missing", "error": "Ollama reported completion, but the requested model is not installed. Check Ollama logs and retry."})
            return
        yield _pull_event({"status": "success", "verified": True, "name": name})
    except asyncio.CancelledError:
        raise
    except ResponseTooLarge:
        yield _pull_event({"code": "download_invalid_stream", "error": "Ollama exceeded the download progress limit."})
    except httpx.ConnectError:
        yield _pull_event({"code": "download_network_error", "error": "Could not connect to Ollama. Check that Ollama is running, then retry."})
    except httpx.HTTPError:
        yield _pull_event({"code": "download_interrupted", "error": "The download connection was interrupted. Check the network and Ollama, then retry."})
