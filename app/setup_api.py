"""Loopback onboarding endpoints, protected by the existing local-action session."""

import asyncio
import os
import tempfile
from pathlib import Path
from typing import Literal

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, ConfigDict, Field, StrictBool

from app.runtime_paths import application_dir, is_frozen, user_data_dir
from app.services import hardware, model_advisor, ollama_service as ollama
from app.services import prerequisite, setup_settings as settings
from app.services.model_identifiers import validate_model_identifier
from app.version import VERSION


install = prerequisite.OllamaInstall()


class LocationIn(BaseModel):
    path: str = Field(max_length=1024)


class AdviceIn(BaseModel):
    path: str | None = Field(default=None, max_length=1024)
    context: Literal[2048, 4096, 8192] = 4096
    purpose: Literal["chat", "coding", "reasoning", "embedding"] | None = None


class ReviewIn(BaseModel):
    choice: Literal["reuse", "connect", "install", "skip"]
    endpoint: str | None = Field(default=None, max_length=128)
    executable: str | None = Field(default=None, max_length=1024)
    model_path: str | None = Field(default=None, max_length=1024)
    model: str | None = Field(default=None, max_length=160)


class ConsentIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    version: str = Field(max_length=32)
    confirmed: StrictBool


def installed_workbench():
    if os.name != "nt" or not is_frozen():
        return False
    import winreg

    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\LocalAIWorkbench\Install") as key:
            path, _ = winreg.QueryValueEx(key, "Path")
    except OSError:
        return False
    return (Path(path) / "versions" / VERSION).resolve() == application_dir().resolve()


def disk_space(path):
    import shutil

    try:
        free = shutil.disk_usage(settings.writable_ancestor(path)).free
    except (ValueError, OSError):
        free = None
    return {"volume": path.anchor, "free_bytes": free}


async def state():
    config = settings.load_settings()
    runtime = await prerequisite.discover()
    selected = config.get("selected_model")
    models = runtime["models"]
    installed = model_advisor.installed_identities(models or [])
    wanted = model_advisor.installed_identities([selected] if selected else [])
    address = config.get("ollama_endpoint")
    pending_endpoint = address if address != ollama.BASE and not os.getenv("OLLAMA_BASE_URL") else None
    if not selected:
        model_state = "none_selected"
    elif pending_endpoint or models is None:
        model_state = "inventory_unavailable"
    else:
        model_state = "verified_installed" if wanted & installed else "not_installed"
    backend_installed = installed_workbench()
    return {
        "version": VERSION, "backend_ready": True, "installed": backend_installed,
        "first_run": backend_installed and not config.get("completed"),
        "completed": config.get("completed", False),
        "choice": config.get("ollama_choice"),
        "runtime": runtime,
        "selected_model": selected, "selected_model_state": model_state,
        "pending_endpoint": pending_endpoint,
        "prerequisite": install.status(),
        "download": {key: prerequisite.PIN[key] for key in ("version", "bytes", "publisher", "source")},
    }


async def proposed_changes(request, *, apply):
    changes = {"ollama_choice": request.choice, "selected_model": request.model}
    if request.model:
        validate_model_identifier(request.model)
        if ":" not in request.model or request.model.endswith(("-cloud", ":cloud")):
            raise ValueError("Select a tagged, local Ollama model.")
    if request.choice == "skip":
        if request.model_path or request.endpoint or request.executable:
            raise ValueError("Choose a configuration option to change Ollama settings.")
        return changes

    runtime = await prerequisite.discover()
    if request.choice == "reuse" and runtime["state"] not in {"operational", "installed_offline"}:
        raise ValueError("Workbench could not verify an Ollama installation to reuse. Select one, install it, or skip.")
    if request.choice == "install" and runtime["state"] not in {"operational", "installed_offline", "absent"}:
        raise ValueError("Resolve the detected Ollama state or continue with Workbench only.")
    if request.choice == "install" and apply and runtime["state"] == "absent":
        raise ValueError("Complete the Ollama installation, or go back and choose Workbench only.")
    if request.choice == "connect":
        # A typed executable is used for a future explicit Start Ollama action.
        # It must be an official, Windows-verified Ollama binary.
        if not request.executable and not request.endpoint:
            raise ValueError("Enter an Ollama executable or a running loopback API address.")
        if request.executable:
            if os.getenv("OLLAMA_EXECUTABLE"):
                raise ValueError("OLLAMA_EXECUTABLE already controls discovery in this session.")
            changes["ollama_executable"] = str(await asyncio.to_thread(prerequisite.validate_executable, request.executable))
        if request.endpoint:
            address = settings.local_endpoint(request.endpoint)
            if address != ollama.BASE and (os.getenv("OLLAMA_BASE_URL") or runtime["owned"]):
                raise ValueError("A configured environment address or an owned Ollama process is active. Resolve it before changing the endpoint.")
            if (await prerequisite.probe_api(address))["api"] != "operational":
                raise ValueError("The selected address did not respond with a compatible Ollama API and model inventory.")
            changes["ollama_endpoint"] = address
    elif request.endpoint or request.executable:
        raise ValueError("Choose Select an existing installation to change the executable or API address.")

    if request.model_path:
        if not runtime["can_configure_model_path"]:
            raise ValueError("An existing model path or an unresolved runtime controls storage. Reuse the current configuration.")
        target = settings.inspect_storage(request.model_path, probe=apply)
        if target["free_bytes"] <= 0:
            raise ValueError("The selected model drive has no free space.")
        changes["model_path"] = target["path"]
    return changes


def router():
    options = APIRouter(prefix="/api/setup")

    @options.post("/state")
    async def setup_state():
        return await state()

    @options.post("/profile")
    async def profile():
        system, runtime = await asyncio.gather(asyncio.to_thread(hardware.inventory), prerequisite.discover())
        if runtime["state"] == "operational" and not runtime["owned"]:
            from urllib.parse import urlsplit
            address = urlsplit(runtime["endpoint"])
            runtime["non_loopback_listener"] = await asyncio.to_thread(
                hardware.non_loopback_listener, address.hostname, address.port,
            )
        return {
            **system, "ollama": runtime, "destinations": {
                "application": disk_space(application_dir()),
                "workbench_data": disk_space(user_data_dir()),
                "temporary": disk_space(Path(tempfile.gettempdir())),
            },
        }

    @options.post("/storage")
    async def storage(request: LocationIn):
        try:
            return settings.inspect_storage(request.path)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from None

    @options.post("/advice")
    async def advice(request: AdviceIn):
        try:
            runtime = await prerequisite.discover()
            # The selected path is a planning input; only the owned, effective
            # path can be used to infer actual space for the current server.
            path = request.path or runtime["effective_model_path"]
            free = settings.inspect_storage(path)["free_bytes"] if path else None
            system = await asyncio.to_thread(hardware.inventory)
            return model_advisor.recommend(system, installed=runtime["models"], free_bytes=free, context=request.context,
                                           installed_details=runtime.get("model_details", []), purpose=request.purpose)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from None
        except OSError:
            raise HTTPException(503, "The offline catalogue could not be loaded.") from None

    @options.post("/review")
    async def review(request: ReviewIn):
        try:
            return await proposed_changes(request, apply=False)
        except (ValueError, OSError) as exc:
            raise HTTPException(422, str(exc) if isinstance(exc, ValueError) else "Windows could not validate the selected location.") from None

    @options.post("/complete")
    async def complete(request: ReviewIn):
        try:
            if install.stage in install.active:
                raise ValueError("Wait for Ollama setup to finish or cancel the download first.")
            changes = await proposed_changes(request, apply=True)
            settings.save_settings({**changes, "completed": True})
        except (ValueError, OSError) as exc:
            raise HTTPException(422, str(exc) if isinstance(exc, ValueError) else "Workbench could not save per-user setup settings.") from None
        return await state()

    @options.post("/install")
    async def install_prerequisite(consent: ConsentIn):
        if not consent.confirmed:
            raise HTTPException(422, "Explicitly confirm the Ollama installer download.")
        if consent.version != prerequisite.PIN["version"]:
            raise HTTPException(409, "Review the current pinned Ollama version before confirming.")
        try:
            return install.begin()
        except prerequisite.PrerequisiteError as exc:
            raise HTTPException(409, str(exc)) from None

    @options.post("/cancel")
    async def cancel_prerequisite():
        return install.cancel()

    return options
