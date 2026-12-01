import asyncio
import hashlib
import os
import secrets
import json
import time
from dataclasses import dataclass

from anyio import CancelScope
from fastapi import FastAPI, HTTPException, Query, Request, Response
from fastapi.responses import StreamingResponse, FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictInt
from .services import ollama_service as ollama
from .services import inference, model_advisor
from .services.catalog_service import search_models, model_detail
from .services.model_identifiers import validate_model_identifier
from .runtime_paths import is_frozen, resource_root
from .version import VERSION
from .setup_api import router as setup_router
from .local_security import LocalBoundary, equal_token

ROOT=resource_root()
OLLAMA_STATUS_TIMEOUT_SECONDS = 1.0
MODEL_REVIEW_TTL = 5 * 60
MAX_RESPONSE_CHARS = 262144
CONTROLLER_TOKEN=os.getenv("LAI_CONTROLLER_TOKEN", "")
CONTROLLER_PROOF=(
    hashlib.sha256(CONTROLLER_TOKEN.encode("utf-8")).hexdigest()
    if CONTROLLER_TOKEN else None
)

app=FastAPI(title="Local AI Workbench", version=VERSION, docs_url=None, redoc_url=None)
app.add_middleware(LocalBoundary)
app.mount("/static", StaticFiles(directory=ROOT/"frontend"), name="static")
offline_guide = ROOT / ("docs/quick-start" if is_frozen() else "product-docs/quick-start")
app.mount("/guide", StaticFiles(directory=offline_guide, html=True), name="guide")

class PullPreview(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(max_length=594)
    context_length: StrictInt = 4096


class PullIn(PullPreview):
    informed: StrictBool
    confirmation: str = Field(min_length=43, max_length=43)


@dataclass(frozen=True)
class PullReview:
    identity: tuple
    context: int
    token: str
    effective_path: str | None
    estimated_bytes: int | None
    expires: float


class ManagedResponse(StreamingResponse):
    """Release ownership even if ASGI disconnects before the first body chunk."""
    def __init__(self, content, *, cleanup, **kwargs):
        super().__init__(content, **kwargs)
        self.cleanup = cleanup

    async def __call__(self, scope, receive, send):
        try:
            await super().__call__(scope, receive, send)
        finally:
            with CancelScope(shield=True):
                try:
                    await self.body_iterator.aclose()
                finally:
                    await self.cleanup()


_pulls = set()

@app.get("/")
async def home(): return FileResponse(ROOT/"frontend/index.html")

def _workbench_identity():
    return {
        "app": True,
        "service": "local-ai-workbench",
        "version": VERSION,
        "ready": True,
        "controller_proof": CONTROLLER_PROOF,
    }

@app.get("/api/ready")
async def ready():
    # No Ollama requests, process actions or dependency checks on this path.
    return _workbench_identity()

@app.get("/api/health")
async def health():
    runtime = await ollama.monitored_status(OLLAMA_STATUS_TIMEOUT_SECONDS)
    return {
        **_workbench_identity(),
        "ollama": runtime["connected"],
        "ollama_status": runtime,
    }

@app.get("/api/local-session")
async def local_session(request:Request, response:Response):
    return {"csrf_token": request.state.issue_local_session(request, response).token}

@app.post("/api/ollama/start")
async def start_ollama():
    return await ollama.start()

@app.post("/api/ollama/restart")
async def restart_ollama():
    return await ollama.restart()

@app.post("/api/internal/controller/shutdown", include_in_schema=False)
async def controller_shutdown(request:Request):
    callback = getattr(request.app.state, "controller_shutdown", None)
    if not CONTROLLER_TOKEN or callback is None:
        raise HTTPException(404, "Controller shutdown is not configured.")
    if not equal_token(CONTROLLER_TOKEN, request.headers.getlist("x-workbench-controller")):
        raise HTTPException(403, "The controller token is invalid.")
    callback()
    return {"status": "shutting_down"}

@app.get("/api/models")
async def get_models():
    try:return {"models":await ollama.models()}
    except Exception:return {"models":[],"error":"Ollama is not reachable."}
@app.get("/api/catalog/search")
async def catalog_search(q:str=Query("",max_length=100)):
    try:return {"models":await search_models(q),"source":"Ollama public model catalogue"}
    except Exception: raise HTTPException(502,"Could not search the public Ollama catalogue.")
@app.get("/api/catalog/model/{name:path}")
async def catalog_model(name:str):
    try:return await model_detail(name)
    except ValueError as e: raise HTTPException(400,str(e))
    except Exception: raise HTTPException(502,"Could not read public Ollama model details.")

async def _open_chat_stream(request:Request, payload):
    open_task = asyncio.create_task(ollama.open_chat_stream(payload))
    delivered = False
    try:
        while True:
            done, _pending = await asyncio.wait({open_task}, timeout=0.1)
            if done:
                stream = open_task.result()
                delivered = True
                return stream
            if await request.is_disconnected():
                raise HTTPException(499, {
                    "code": "request_cancelled",
                    "message": "The inference request was cancelled.",
                })
    finally:
        if not delivered:
            if not open_task.done():
                open_task.cancel()
            with CancelScope(shield=True):
                result, = await asyncio.gather(open_task, return_exceptions=True)
                if not isinstance(result, BaseException):
                    await result.aclose()

@app.post("/api/chat")
async def chat(x:inference.ChatIn, request:Request):
    try:
        validate_model_identifier(x.model, allow_registry=True)
    except ValueError:
        raise HTTPException(422, {"code": "invalid_model", "message": "Choose a valid model."}) from None
    if not x.events and not await ollama.health():
        raise HTTPException(503, {
            "code": "ollama_unavailable",
            "message": "Ollama is not reachable.",
        })

    chat_id = secrets.token_hex(6)
    started = time.monotonic()
    ollama.activity[chat_id] = "model_loading"
    inference.log_event("chat_prepare", request=chat_id, context=x.context_length,
                        max_tokens=x.max_tokens, temperature=x.temperature, keep_alive_seconds=x.keep_alive_seconds)
    try:
        stream = await _open_chat_stream(request, x.model_dump())
    except ollama.ChatServiceError as exc:
        ollama.activity.pop(chat_id, None)
        inference.log_event("chat_failed", request=chat_id, reason=exc.code)
        raise HTTPException(exc.status_code, {
            "code": exc.code,
            "message": exc.public_message,
        })
    except BaseException as exc:
        ollama.activity.pop(chat_id, None)
        reason = "chat_cancelled" if isinstance(exc, asyncio.CancelledError) or getattr(exc, "status_code", None) == 499 else "chat_failed"
        inference.log_event(reason, request=chat_id, phase="preparation")
        raise

    outcome = "chat_cancelled"
    first = None
    metrics = {}

    def event(record):
        return json.dumps(record, ensure_ascii=True) + "\n"

    async def chunks():
        nonlocal outcome, first, metrics
        characters = 0
        try:
            async for text in stream:
                characters += len(text)
                if characters > MAX_RESPONSE_CHARS:
                    raise ollama.ResponseTooLarge()
                if first is None:
                    first = round((time.monotonic() - started) * 1000)
                    ollama.activity[chat_id] = "generating"
                    inference.log_event("chat_streaming", request=chat_id, first_visible_ms=first)
                yield event({"type": "text", "text": text}) if x.events else text
            metrics = getattr(stream, "metrics", {})
            if x.events:
                runtime = await ollama.runtime_metadata(x.model, maximum=False)
                metrics = {**metrics, **runtime}
                yield event({"type": "done", "metrics": metrics})
            outcome = "chat_complete"
        except ollama.ChatServiceError as exc:
            outcome = "chat_failed"
            if not x.events and not isinstance(exc, ollama.ResponseTooLarge):
                raise
            if x.events:
                yield event({"type": "error", "code": exc.code, "message": exc.public_message})

    async def cleanup():
        ollama.activity.pop(chat_id, None)
        close = getattr(stream, "aclose", None)
        if close is not None:
            await close()
        inference.log_event(outcome, request=chat_id, elapsed_ms=round((time.monotonic() - started) * 1000),
                            first_visible_ms=first, **metrics)

    return ManagedResponse(chunks(), cleanup=cleanup,
                           media_type="application/x-ndjson" if x.events else "text/plain")


@app.get("/api/runtime/model")
async def runtime_model(name: str = Query(max_length=594)):
    try:
        return await ollama.runtime_metadata(name)
    except ValueError:
        raise HTTPException(422, "Choose a valid model.") from None


@app.post("/api/pull/preview")
async def preview_pull(x: PullPreview, request: Request):
    session = request.state.local_session
    session.review = None
    try:
        key = ollama.local_model_identity(x.name, official_registry=True)
        review = await model_advisor.download_review(x.name, x.context_length)
    except ValueError:
        raise HTTPException(422, "Choose a tagged model and supported context.") from None
    if review["blocked"]:
        return review
    token = secrets.token_urlsafe(32)
    session.review = PullReview(key, x.context_length, token, review.get("effective_path"),
                                review.get("estimated_bytes"), time.monotonic() + MODEL_REVIEW_TTL)
    return {**review, "confirmation": token}


@app.post("/api/pull")
async def pull(x:PullIn, request:Request):
    try:
        key = ollama.local_model_identity(x.name, official_registry=True)
    except ValueError:
        raise HTTPException(422, {"code": "invalid_model", "message": "Choose a local model name and tag."}) from None
    session = request.state.local_session
    review = session.review
    if (not x.informed or review is None or review.expires <= time.monotonic()
            or review.identity != key or review.context != x.context_length
            or not equal_token(review.token, [x.confirmation])):
        raise HTTPException(422, "Review and confirm this model download before starting it.")
    if key in _pulls:
        raise HTTPException(409, "A download of this model is already in progress.")
    storage = model_advisor.download_storage(x.name)
    if storage["blocked"]:
        raise HTTPException(409, "The effective model drive has less free space than the published download estimate.")
    if (storage.get("effective_path"), storage.get("estimated_bytes")) != (review.effective_path, review.estimated_bytes):
        raise HTTPException(409, "Download storage or size changed. Review the model again.")
    session.review = None
    _pulls.add(key)

    async def cleanup():
        _pulls.discard(key)

    return ManagedResponse(ollama.pull_stream(x.name), cleanup=cleanup, media_type="application/x-ndjson")


app.include_router(setup_router())
