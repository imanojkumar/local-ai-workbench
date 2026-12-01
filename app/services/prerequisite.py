"""Discovery and explicitly requested installation of the pinned Windows Ollama prerequisite."""

import asyncio
import hashlib
import os
import re
import shutil
import socket
import subprocess
import tempfile
from pathlib import Path
from urllib.parse import urljoin, urlsplit

import httpx

from app.external_process import external_dll_search, external_environment
from app.runtime_paths import user_data_dir
from . import hardware, ollama_service as ollama, setup_settings as settings


PIN = {
    "version": "0.40.18",
    "bytes": 1953587080,
    "sha256": "ad2bb47aa969b21cf8dd81b2d9f9a6d5030270ed242ef55087118c37c510acc2",
    "publisher": "Ollama Inc.",
    "url": "https://github.com/ollama/ollama/releases/download/v0.40.18/OllamaSetup.exe",
    "source": "https://github.com/ollama/ollama/releases/tag/v0.40.18",
}
DEFAULT_ENDPOINT = "http://127.0.0.1:11434"
DOWNLOAD_HOSTS = {"github.com", "release-assets.githubusercontent.com", "objects.githubusercontent.com"}
STAGING_RESERVE = 512 * 1024**2
SIGNATURE_CHECK = r"""
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)
$sig = Get-AuthenticodeSignature -LiteralPath $env:LAI_FILE_TO_VERIFY
if ($sig.Status -ne 'Valid' -or $sig.SignerCertificate.Subject -notmatch '(^|,\s*)O=Ollama Inc\.(,|$)') { exit 1 }
'valid'
"""


class PrerequisiteError(ValueError):
    pass


def discovered_installation():
    try:
        path = ollama.find_executable()
        if path:
            return str(path), True
        local = os.environ.get("LOCALAPPDATA")
        if local:
            (Path(local) / "Programs/Ollama/ollama.exe").stat()
            return None, True
    except FileNotFoundError:
        pass
    except OSError:
        return None, True
    return None, bool(
        settings.installation_records() or os.getenv("OLLAMA_EXECUTABLE")
        or settings.load_settings().get("ollama_executable")
    )


def loopback_port_unused(endpoint):
    """Confirm a generic connect failure is an unused local port on Windows."""
    address = urlsplit(endpoint)
    if address.hostname not in {"127.0.0.1", "::1"} or not address.port:
        return False
    family = socket.AF_INET6 if address.hostname == "::1" else socket.AF_INET
    try:
        with socket.socket(family) as listener:
            if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
                listener.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            listener.bind((address.hostname, address.port))
        return True
    except OSError:
        return False


async def probe_api(endpoint):
    endpoint = settings.local_endpoint(endpoint)
    """Check Ollama protocol and inventory without starting an external service."""
    try:
        async with httpx.AsyncClient(timeout=2.5, trust_env=False, follow_redirects=False) as client:
            version = await client.get(f"{endpoint}/api/version")
            version.raise_for_status()
            payload = version.json()
            number = payload.get("version") if isinstance(payload, dict) else None
            if not isinstance(number, str) or not re.fullmatch(r"\d+\.\d+\.\d+(?:[-+][a-zA-Z0-9.-]+)?", number):
                return {"api": "incompatible", "version": None, "models": None}
            tags = await client.get(f"{endpoint}/api/tags")
            tags.raise_for_status()
            inventory = tags.json()
            models = inventory.get("models") if isinstance(inventory, dict) else None
            if not isinstance(models, list):
                raise ValueError
            entries = []
            for item in models:
                if not isinstance(item, dict) or not isinstance(name := item.get("name") or item.get("model"), str):
                    continue
                detail = item.get("details")
                detail = detail if isinstance(detail, dict) else {}
                entries.append({"name": name, "size": item.get("size"),
                                "parameter_size": detail.get("parameter_size"),
                                "quantization_level": detail.get("quantization_level")})
            return {"api": "operational", "version": number,
                    "models": [item["name"] for item in entries], "model_details": entries}
    except httpx.ConnectError as exc:
        cause = exc
        refused = False
        while cause is not None:
            if getattr(cause, "errno", None) in {61, 111, 10061} or getattr(cause, "winerror", None) == 10061:
                refused = True
                break
            cause = cause.__cause__
        # httpcore's Windows transport can discard the original errno. Verify
        # that an ambiguous failure really points to an unused loopback port.
        refused = refused or "10061" in str(exc) or "connection refused" in str(exc).lower()
        if not refused and str(exc) == "All connection attempts failed":
            refused = loopback_port_unused(endpoint)
        return {"api": "offline" if refused else "inaccessible", "version": None, "models": None}
    except (httpx.HTTPStatusError, ValueError):
        return {"api": "incompatible", "version": None, "models": None}
    except httpx.HTTPError:
        return {"api": "inaccessible", "version": None, "models": None}


async def discover(endpoint=None):
    executable, present = await asyncio.to_thread(discovered_installation)
    address = endpoint or ollama.BASE
    try:
        address = settings.local_endpoint(address)
    except ValueError:
        api = {"api": "external_override", "version": None, "models": None}
    else:
        api = await probe_api(address)
    state = api["api"]
    if state == "offline":
        state = "installed_offline" if executable else "inaccessible" if present else "absent"
    inherited = settings.inherited_model_path()
    proposed = settings.load_settings().get("model_path")
    # An external daemon can have a different user environment. Do not label
    # this process's configured path as the other daemon's effective path.
    owned = ollama._owned_process_running()
    effective = ollama.owned_model_path() if owned else None
    return {
        **api, "state": state, "executable": executable, "endpoint": address,
        "owned": owned, "configured_model_path": inherited or proposed,
        "effective_model_path": effective,
        "proposed_model_path": settings.proposed_model_path(),
        "can_configure_model_path": not inherited and state not in {"incompatible", "inaccessible", "external_override"},
    }


def verify_publisher(path):
    try:
        result = hardware.powershell(SIGNATURE_CHECK, extra_environment={"LAI_FILE_TO_VERIFY": str(path)}, timeout=45)
    except (OSError, ValueError, subprocess.SubprocessError):
        raise PrerequisiteError("Windows could not verify the Ollama Inc. publisher signature.") from None
    if result.strip() != "valid":
        raise PrerequisiteError("Windows could not verify the Ollama Inc. publisher signature.")


def validate_executable(value):
    path = settings.local_path(value)
    if path.name.lower() != "ollama.exe" or not path.is_file():
        raise PrerequisiteError("Select an existing ollama.exe on a local drive.")
    verify_publisher(path)
    return path


def verify_url(url):
    try:
        parts = urlsplit(url)
        allowed = (parts.scheme == "https" and parts.hostname in DOWNLOAD_HOSTS
                   and parts.username is None and parts.password is None
                   and parts.port in {None, 443} and not parts.fragment
                   and not any(character.isspace() or ord(character) < 32 or character == "\\" for character in url))
    except ValueError:
        allowed = False
    if not allowed:
        raise PrerequisiteError("Ollama’s download redirected to an unapproved location.")


async def download_installer(path, job):
    url = PIN["url"]
    digest = hashlib.sha256()
    async with httpx.AsyncClient(timeout=httpx.Timeout(25, connect=10), follow_redirects=False, trust_env=False) as client:
        for _ in range(6):
            verify_url(url)
            async with client.stream("GET", url, headers={"Accept-Encoding": "identity"}) as response:
                if response.is_redirect:
                    location = response.headers.get("location")
                    if not location:
                        raise PrerequisiteError("Ollama’s download returned an incomplete redirect.")
                    url = urljoin(url, location)
                    continue
                response.raise_for_status()
                with path.open("xb") as file:
                    async for block in response.aiter_bytes(1024 * 1024):
                        job.progress += len(block)
                        if job.progress > PIN["bytes"]:
                            raise PrerequisiteError("The Ollama download exceeded the pinned release size.")
                        digest.update(block)
                        file.write(block)
                break
        else:
            raise PrerequisiteError("Ollama’s download redirected too many times.")
    if job.progress != PIN["bytes"] or digest.hexdigest() != PIN["sha256"]:
        raise PrerequisiteError("The downloaded file does not match the pinned Ollama release.")


def launch_installer(path):
    # The official interactive installer owns its prompts and any elevation
    # policy. Workbench never passes a silent or forced elevation flag.
    with external_dll_search():
        return subprocess.Popen([str(path), "/NORESTART"], env=external_environment(), shell=False)


class OllamaInstall:
    active = {"downloading", "verifying", "installing"}

    def __init__(self):
        self.task = None
        self.stage = "idle"
        self.message = ""
        self.progress = 0
        self.cancel_requested = False

    def status(self):
        return {
            "stage": self.stage, "message": self.message, "downloaded_bytes": self.progress,
            "total_bytes": PIN["bytes"], "cancelable": self.stage in {"downloading", "verifying"},
        }

    def begin(self):
        if self.task and not self.task.done():
            raise PrerequisiteError("An Ollama installation request is already in progress.")
        if os.name != "nt":
            raise PrerequisiteError("This Ollama setup is for Windows.")
        self.stage, self.message, self.progress = "downloading", "Preparing the official Ollama download.", 0
        self.cancel_requested = False
        self.task = asyncio.create_task(self.run())
        return self.status()

    def cancel(self):
        if self.stage in {"downloading", "verifying"}:
            self.cancel_requested = True
            if self.stage == "downloading" and self.task:
                self.task.cancel()
                self.stage, self.message = "cancelled", "Ollama download cancelled."
        return self.status()

    async def require_absent(self):
        view = await discover(DEFAULT_ENDPOINT)
        if view["state"] != "absent" or settings.local_endpoint(ollama.BASE) != DEFAULT_ENDPOINT:
            raise PrerequisiteError("An Ollama installation, API, or custom configuration already exists or could not be ruled out. Choose reuse or skip.")

    async def run(self):
        try:
            await self.require_absent()
            root = settings.local_path(str(user_data_dir()))
            root.mkdir(parents=True, exist_ok=True)
            root = settings.local_path(str(root))
            if shutil.disk_usage(root).free < PIN["bytes"] + STAGING_RESERVE:
                raise PrerequisiteError("The Workbench staging drive needs more free space for the Ollama download.")
            with tempfile.TemporaryDirectory(prefix="ollama-setup-", dir=root) as directory:
                path = Path(directory) / "OllamaSetup.exe"
                self.message = "Downloading the pinned Ollama installer."
                await download_installer(path, self)
                self.stage, self.message = "verifying", "Checking SHA-256 and Windows publisher signature."
                await asyncio.to_thread(verify_publisher, path)
                if self.cancel_requested:
                    raise asyncio.CancelledError
                await self.require_absent()
                if self.cancel_requested:
                    raise asyncio.CancelledError
                self.stage, self.message = "installing", "Continue in the official Ollama installer window."
                process = launch_installer(path)
                with process:
                    exit_code = await asyncio.to_thread(process.wait)
                if exit_code != 0:
                    raise PrerequisiteError(f"Ollama setup stopped with exit code {exit_code}. You can retry or continue with Workbench.")
                view = await discover(DEFAULT_ENDPOINT)
                if view["state"] not in {"operational", "installed_offline"}:
                    raise PrerequisiteError("Ollama setup exited, but Workbench could not verify an installation. Check Ollama before retrying.")
                self.stage = "installed"
                self.message = "Ollama is responding." if view["state"] == "operational" else "Ollama is installed. Start it to enable inference."
        except asyncio.CancelledError:
            self.stage, self.message = "cancelled", "Ollama download cancelled."
        except PrerequisiteError as exc:
            self.stage, self.message = "failed", str(exc)
        except (OSError, ValueError, httpx.HTTPError) as exc:
            self.stage = "failed"
            self.message = ("The Ollama download was interrupted or unavailable. Retry when online."
                            if isinstance(exc, httpx.HTTPError) else
                            "Windows could not complete Ollama setup. Check the staging drive and permissions, then retry.")
