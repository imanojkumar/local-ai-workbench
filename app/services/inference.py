"""Validated Ollama options and allowlisted response telemetry."""

import json
import logging
import re
import uuid

from pydantic import BaseModel, Field, StrictInt, field_validator


CONTEXTS = (2048, 4096, 8192, 16384, 32768, 65536, 131072)
METRICS = ("total_duration", "load_duration", "prompt_eval_duration", "prompt_eval_count",
           "prompt_eval_cached_count", "eval_duration", "eval_count")
SESSION = uuid.uuid4().hex[:12]
logger = logging.getLogger("uvicorn.error")


class ChatIn(BaseModel):
    model: str
    messages: list[dict]
    system: str = ""
    temperature: float = Field(default=0.7, ge=0, le=2, allow_inf_nan=False)
    context_length: StrictInt | None = None
    max_tokens: StrictInt | None = Field(default=None, ge=1, le=32768)
    keep_alive_seconds: StrictInt | None = Field(default=None, ge=0, le=3600)
    events: bool = False

    @field_validator("context_length")
    @classmethod
    def allowed_context(cls, value):
        if value is not None and value not in CONTEXTS:
            raise ValueError("Choose a supported context length.")
        return value


def response_metrics(record):
    metrics = {key: record[key] for key in METRICS if type(record.get(key)) is int and record[key] >= 0}
    if metrics.get("eval_duration") and "eval_count" in metrics:
        metrics["tokens_per_second"] = round(metrics["eval_count"] * 1e9 / metrics["eval_duration"], 2)
    return metrics


def log_event(event, **fields):
    logger.info("%s", json.dumps({"event": event, "session": SESSION, **fields}, ensure_ascii=True))


def supports_overflow_guard(version):
    match = re.fullmatch(r"(\d{1,3})\.(\d{1,3})\.(\d{1,3})", version) if isinstance(version, str) else None
    return bool(match and tuple(map(int, match.groups())) >= (0, 40, 18))


def model_context(record):
    info = record.get("model_info")
    if not isinstance(info, dict):
        return None
    architecture = info.get("general.architecture")
    limit = info.get(f"{architecture}.context_length")
    return limit if type(limit) is int and limit > 0 else None


def chat_body(payload, *, guard=False):
    messages = payload["messages"]
    if payload.get("system"):
        messages = [{"role": "system", "content": payload["system"]}, *messages]
    options = {"temperature": payload.get("temperature", 0.7)}
    if payload.get("context_length") is not None:
        options["num_ctx"] = payload["context_length"]
    if payload.get("max_tokens") is not None:
        options["num_predict"] = payload["max_tokens"]
    body = {"model": payload["model"], "messages": messages, "stream": True, "options": options}
    if payload.get("keep_alive_seconds") is not None:
        body["keep_alive"] = payload["keep_alive_seconds"]
    if guard:
        body.update(truncate=False, shift=False)
    return body
