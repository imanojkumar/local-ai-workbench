"""Controlled local benchmark for an already-installed GPT-OSS model."""

import argparse
import json
from pathlib import Path
import sys
import threading
import time

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.services import hardware, inference
from app.services.model_identifiers import model_identity


ENDPOINT = "http://127.0.0.1:11434"
MODEL = "gpt-oss:latest"
PROMPT = "In exactly three short bullets, explain why the seasons change on Earth."
CONTEXTS = (None, 4096, 8192)
KEEP_ALIVE = 60


def payload(context):
    request = inference.chat_body(
        {"model": MODEL, "messages": [{"role": "user", "content": PROMPT}], "temperature": 0,
         "max_tokens": 256, "context_length": context, "keep_alive_seconds": KEEP_ALIVE}, guard=True,
    )
    request["options"]["seed"] = 42
    return request


def sample(profile):
    memory = profile.get("memory", {})
    gpus = profile.get("gpus") or []
    total, available = memory.get("installed_bytes"), memory.get("available_bytes")
    return {
        "available_ram_bytes": available,
        "installed_ram_bytes": total,
        "gpu_memory": [{
            "name": gpu["name"], "total_bytes": gpu.get("vendor_total_vram_bytes"),
            "available_bytes": gpu.get("available_vram_bytes"),
        } for gpu in gpus if gpu.get("available_vram_bytes") is not None],
    }


def loaded_models(client):
    response = client.get(ENDPOINT + "/api/ps")
    response.raise_for_status()
    return response.json()["models"]


def run_trial(client, context, phase, clock=time.monotonic, sampler=None):
    samples = []
    stop = threading.Event()

    def collect():
        while not stop.is_set():
            samples.append(sampler())
            stop.wait(2)

    worker = threading.Thread(target=collect, daemon=True) if sampler else None
    began = clock()
    first = None
    terminal = None
    if worker:
        worker.start()
    try:
        with client.stream("POST", ENDPOINT + "/api/chat", json=payload(context)) as response:
            response.raise_for_status()
            for line in response.iter_lines():
                if not line.strip():
                    continue
                record = json.loads(line)
                if record.get("error"):
                    raise RuntimeError("Ollama returned an inference error.")
                if first is None and str(record.get("message", {}).get("content") or "").strip():
                    first = clock() - began
                if record.get("done") is True:
                    terminal = inference.response_metrics(record)
        elapsed = clock() - began
    finally:
        stop.set()
        if worker:
            worker.join(timeout=6)
    if terminal is None:
        raise RuntimeError("Ollama stream ended before a terminal event.")
    running = next((item for item in loaded_models(client) if item.get("name") == MODEL or item.get("model") == MODEL), {})
    size, vram = running.get("size"), running.get("size_vram")
    result = {
        "requested_context": context, "phase": phase, "elapsed_seconds": elapsed,
        "first_visible_token_seconds": first, "ollama_metrics": terminal,
        "effective_context": running.get("context_length"), "loaded_model_bytes": size,
        "model_vram_bytes": vram,
        "model_vram_fraction": round(vram / size, 3) if type(vram) is int and type(size) is int and size > 0 else None,
        "host_min_available_ram_bytes": min((item["available_ram_bytes"] for item in samples
                                             if item["available_ram_bytes"] is not None), default=None),
        "host_sampled_peak_used_vram_bytes_by_adapter": {},
    }
    for observation in samples:
        for gpu in observation["gpu_memory"]:
            if type(gpu["total_bytes"]) is int:
                peaks = result["host_sampled_peak_used_vram_bytes_by_adapter"]
                peaks[gpu["name"]] = max(peaks.get(gpu["name"], 0), gpu["total_bytes"] - gpu["available_bytes"])
    return result


def require_idle(client, *, wait_seconds=0):
    deadline = time.monotonic() + wait_seconds
    while loaded_models(client):
        if time.monotonic() >= deadline:
            raise RuntimeError("Ollama still has loaded models. Wait for natural expiration and reserve an exclusive test window.")
        time.sleep(2)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--exclusive-window", action="store_true", help="You have reserved this Ollama service for the duration of the benchmark")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if not args.exclusive_window:
        parser.error("Reserve an exclusive Ollama window before running live inference.")
    report = {"model": MODEL, "reasoning": "model default held constant", "seed": 42,
              "max_generated_tokens": 256, "keep_alive_seconds": KEEP_ALIVE, "trials": []}
    with httpx.Client(trust_env=False, timeout=httpx.Timeout(600, connect=3)) as client:
        version = client.get(ENDPOINT + "/api/version")
        version.raise_for_status()
        report["ollama_version"] = version.json().get("version")
        if not inference.supports_overflow_guard(report["ollama_version"]):
            raise RuntimeError("A release with verified non-truncating chat options is required.")
        inventory = client.get(ENDPOINT + "/api/tags")
        inventory.raise_for_status()
        if not any(model_identity(item["name"]) == model_identity(MODEL) for item in inventory.json().get("models", [])):
            raise RuntimeError("Installations without GPT-OSS must skip this benchmark.")
        require_idle(client)
        for index, context in enumerate(CONTEXTS):
            if index:
                require_idle(client, wait_seconds=KEEP_ALIVE + 20)
            for phase in ("cold", "warm"):
                if phase == "warm" and not any(item.get("name") == MODEL or item.get("model") == MODEL for item in loaded_models(client)):
                    raise RuntimeError("The model was no longer loaded before the warm trial.")
                report["trials"].append(run_trial(client, context, phase, sampler=lambda: sample(hardware.inventory())))
    with args.output.open("x", encoding="utf-8") as output:
        json.dump(report, output, indent=2)


if __name__ == "__main__":
    main()
