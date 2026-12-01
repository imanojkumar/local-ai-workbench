"""Offline model suggestions with explicit capacity estimates and uncertainty."""

import json
import re
import asyncio
import shutil
from pathlib import Path

from app.runtime_paths import is_frozen, resource_root
from . import catalog_service, hardware as windows_hardware, ollama_service, setup_settings
from .inference import CONTEXTS
from .model_identifiers import model_identity, validate_model_identifier


MIB = 1024**2
GIB = 1024**3
SUPPORTED_CONTEXTS = set(CONTEXTS)


def load_catalogue():
    directory = "config" if is_frozen() else "packaging"
    data = json.loads((resource_root() / directory / "model-catalogue.v1.json").read_text(encoding="utf-8"))
    if data.get("schema") != 1 or not isinstance(data.get("models"), list) or not data.get("version"):
        raise ValueError("The offline model catalogue is unavailable. Use the Model Library.")
    return data


def available_memory(value):
    return value if type(value) is int and value >= 0 else None


def valid_model(model):
    try:
        tag = model["id"]
        validate_model_identifier(tag, allow_registry=False)
        return (
            ":" in tag and not tag.endswith(("-cloud", ":cloud"))
            and all(isinstance(model[key], str) and model[key].strip() for key in
                    ("name", "category", "parameters", "quantization", "use", "license"))
            and type(model.get("bytes")) is int and model["bytes"] > 0
            and bool(re.fullmatch(r"[0-9a-f]{12}", model.get("digest_prefix", "")))
        )
    except (TypeError, KeyError, ValueError):
        return False


def installed_identities(names):
    result = set()
    for name in names:
        try:
            result.add(model_identity(name))
        except ValueError:
            continue
    return result


def assess(hardware, *, size, free_bytes, context, installed=False):
    if context not in SUPPORTED_CONTEXTS:
        raise ValueError("Select a supported context estimate.")
    memory = available_memory(hardware["memory"]["available_bytes"])
    free_bytes = available_memory(free_bytes)
    gpus = hardware.get("gpus") or []
    dedicated = max(
        (available_memory(gpu.get("available_vram_bytes", gpu.get("dedicated_bytes"))) or 0 for gpu in gpus
         if gpu.get("kind") == "discrete" and gpu.get("direct3d12")),
        default=0,
    )
    shared = any(gpu.get("shared_limit_bytes") for gpu in gpus)
    low = size + 512 * MIB + context * 64 * 1024 if size else None
    high = (size * 125 // 100) + GIB + context * 256 * 1024 if size else None
    storage = (size * 110 // 100) + 256 * MIB if size else None
    if not installed and size and free_bytes is not None and free_bytes < size:
        suitability, reason = "storage_blocked", "Measured drive space is below the published download estimate."
    elif not high or memory is None:
        suitability, reason = "unknown", "Model size or available RAM is unknown."
    elif dedicated >= high and memory >= 2 * GIB:
        suitability = "gpu_candidate"
        reason = "One discrete GPU is a candidate at this estimate. Available VRAM is used where measured. Runtime offload compatibility is unverified."
    elif memory >= high:
        suitability, reason = "cpu_candidate", "Available RAM covers the planning estimate for a CPU run."
    else:
        suitability = "limited"
        reason = "Available RAM is close to or below the planning range. Try shorter context, close unused applications, or choose a smaller model."
    if shared:
        reason += " Shared GPU memory draws on system RAM and is excluded from dedicated capacity."
    if not installed:
        if free_bytes is None:
            reason += " Verify space on the effective model drive before download."
        elif storage and size <= free_bytes < storage:
            reason += " Drive space is below the suggested staging allowance."
    speed = ("Unknown" if not size else "Lower memory and compute demand" if size < GIB
             else "Moderate relative demand" if size < 4 * GIB else "Higher relative demand")
    return {"estimated_memory": {"lower_bytes": low, "upper_bytes": high, "context": context},
            "suggested_free_bytes": storage, "suitability": suitability, "reason": reason,
            "relative_performance": speed}


def intended_use(model):
    label = model.get("category", "").lower()
    if model.get("embedding") or "embedding" in label:
        return "embedding"
    if "coding" in label:
        return "coding"
    if "reasoning" in label:
        return "reasoning"
    return "unknown" if label == "installed model" else "chat"


def recommend(hardware, *, installed, free_bytes, context, catalogue=None, installed_details=(), purpose=None):
    catalogue = load_catalogue() if catalogue is None else catalogue
    known_models = installed_identities(installed or [])
    recommendations, seen = [], set()
    for model in catalogue["models"]:
        if not valid_model(model):
            continue
        key = model_identity(model["id"])
        seen.add(key)
        already_installed = key in known_models
        recommendations.append({
            **model, "installed": already_installed if installed is not None else None,
            **assess(hardware, size=model["bytes"], free_bytes=free_bytes, context=context, installed=already_installed),
            "model_card": f"https://ollama.com/library/{model['id']}",
        })
    for model in installed_details:
        name = model.get("name")
        if not installed_identities([name]) or model_identity(name) in seen:
            continue
        seen.add(model_identity(name))
        size = available_memory(model.get("size"))
        recommendations.append({
            "id": name, "name": name, "category": "Installed model",
            "installed": True, "installed_bytes": size, "bytes": None,
            "parameters": model.get("parameter_size") or "Unknown",
            "quantization": model.get("quantization_level") or "Unknown",
            "use": "Assess the model already on this PC before adding a download",
            "license": None, "model_card": None,
            **assess(hardware, size=size, free_bytes=None, context=context, installed=True),
        })
    priority = {"gpu_candidate": 0, "cpu_candidate": 1, "limited": 2, "unknown": 3, "storage_blocked": 4}
    recommendations.sort(key=lambda model: (not model["installed"], model["suitability"] == "storage_blocked",
                                             bool(purpose and intended_use(model) != purpose),
                                             priority[model["suitability"]], model.get("bytes") or model.get("installed_bytes") or 0))
    return {"version": catalogue["version"], "source": catalogue["source"], "models": recommendations}


def download_storage(name):
    key = model_identity(name)
    estimate = catalog_service._estimates.get(name, {}).get("download_bytes")
    if estimate is None:
        try:
            estimate = next((model["bytes"] for model in load_catalogue()["models"]
                             if valid_model(model) and model_identity(model["id"]) == key), None)
        except (ValueError, OSError):
            pass
    effective = ollama_service.owned_model_path()
    configured = setup_settings.inherited_model_path() or setup_settings.load_settings().get("model_path")
    free = None
    if effective and Path(effective).is_absolute():
        try:
            free = shutil.disk_usage(setup_settings.writable_ancestor(Path(effective))).free
        except (ValueError, OSError):
            pass
    else:
        effective = None
    return {"estimated_bytes": estimate, "effective_path": effective, "configured_path": configured,
            "free_bytes": free, "blocked": free is not None and estimate is not None and free < estimate}


async def download_review(name, context):
    key = model_identity(name)
    if context not in SUPPORTED_CONTEXTS:
        raise ValueError("Unsupported context")
    storage = download_storage(name)
    profile = await asyncio.to_thread(windows_hardware.inventory)
    suitability = assess(profile, size=storage["estimated_bytes"], free_bytes=storage["free_bytes"], context=context)
    source = f"https://ollama.com/library/{key[2]}:{key[3]}" if key[:2] == ("registry.ollama.ai", "library") else None
    return {**storage, **suitability, "name": name, "model_card": source}
