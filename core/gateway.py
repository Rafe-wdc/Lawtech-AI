"""FastAPI gateway — thin API layer.

This replaces v1's main.py + routes/llm_answer.py.
The gateway does NOT contain business logic. It only:
1. Accepts HTTP requests
2. Validates input schema
3. Invokes the LangGraph agent graph
4. Returns the response

Supports both batch (POST /search) and streaming (POST /search/stream) modes.
Also provides PDF upload/processing/chat endpoints that work outside the
LangGraph agent flow (direct tool calls).

Ref: https://docs.langchain.com/oss/python/langchain/streaming/overview
All intelligence lives in the agents.
"""

import asyncio
from contextlib import asynccontextmanager
import io
import json
import os
import threading
import random

# asyncio.timeout() is Python 3.11+; fall back to async_timeout on 3.10
try:
    from asyncio import timeout as _async_timeout
except ImportError:
    from async_timeout import timeout as _async_timeout
import psutil
import shutil
import tempfile
import time
import uuid
from typing import Optional, List, Union

from fastapi import Depends, FastAPI, HTTPException, Request, File, Form, UploadFile
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, StreamingResponse, HTMLResponse
from pydantic import AliasChoices, BaseModel, Field, ConfigDict, field_validator
from slowapi import Limiter
from slowapi.errors import RateLimitExceeded
from werkzeug.utils import secure_filename

from .settings import HOST, PORT, RATE_LIMIT_PER_MINUTE, RATE_LIMIT_ADMIN_PER_MINUTE, CHROMA_STORE_ROOT, UPLOADS_ROOT
from .graph import compile_graph
from .checkpointer import create_checkpointer
from .logger import get_logger, set_request_id, log_time, short_err
from .chat_store import chat_store
from .metrics import METRICS
from .quality import score_response as _score_response
from .response_cache import response_cache, CacheEntry
from .auth import require_user_key, require_admin_key, get_key_identifier, _ADMIN_API_KEY
from .lawyer_directory import DirectoryUnavailable, RecommendRequest, RecommendResponse, recommend
from . import run_api as _run_api

log = get_logger("Gateway")


def _request_identity(request: Request, *, integration_token: str | None = None,
                      payload_user_id: str | None = None):
    """The caller's user (core/user_auth.py), or an HTTP 401/400."""
    from .user_auth import IdentityError, resolve_identity
    try:
        return resolve_identity(
            authorization=request.headers.get("Authorization"),
            integration_token=integration_token,
            payload_user_id=payload_user_id,
        )
    except IdentityError as e:
        raise HTTPException(status_code=e.status_code, detail=e.detail)


def _fire_and_forget(coro) -> asyncio.Task:
    """Schedule a coroutine as a background task with error logging.

    Unlike bare asyncio.create_task(), exceptions are logged instead of
    silently discarded, so audit trail failures become visible.
    """
    task = asyncio.create_task(coro)

    def _on_done(t: asyncio.Task):
        if t.cancelled():
            return
        exc = t.exception()
        if exc:
            log.error("Background task failed", error=str(exc), exc_type=type(exc).__name__)

    task.add_done_callback(_on_done)
    return task

# --- Consistent error response helpers ---

_HTTP_ERROR_CODES: dict[int, str] = {
    400: "bad_request",
    401: "unauthorized",
    403: "forbidden",
    404: "not_found",
    405: "method_not_allowed",
    422: "validation_error",
    429: "rate_limit_exceeded",
    500: "internal_server_error",
    502: "bad_gateway",
    503: "service_unavailable",
    504: "gateway_timeout",
}


def _error_response(status_code: int, error: str, message: str, request_id: str = "",
                    detail: Optional[dict] = None) -> JSONResponse:
    """Return a uniform error JSON body across all error handlers.

    Brand/model tokens are scrubbed from `message` so that wrapped
    upstream SDK errors (e.g. "google.genai.errors.PermissionDenied") do
    not leak the underlying provider to clients. `error` is a short
    machine code we control, so it does not need redaction.

    ``detail`` (optional) is a structured body we built ourselves, such as the
    case workspace's ``{"code": "mime_mismatch", ...}``; it is added beside the
    envelope as an object, never flattened into ``message``.
    """
    from core.redact import redact_brands
    content = {
        "error": error,
        "message": redact_brands(message),
        "request_id": request_id,
    }
    if detail is not None:
        content["detail"] = detail
    return JSONResponse(status_code=status_code, content=content)


# Case workspace routes: request bodies carry client data (case titles,
# filenames), which are never logged, so the 422 diagnostics skip the body.
_NO_BODY_LOG_PREFIXES = ("/pyapi/cases", "/pyapi/case-upload")


# --- Rate Limiter (key by API key or IP; admin keys get distinct bucket) ---
def _rate_limit_key(request: Request) -> str:
    """Rate limit key function. Admin keys get a distinct key prefix
    so they don't share the per-user bucket."""
    key = request.headers.get("X-API-Key", "")
    if _ADMIN_API_KEY and key == _ADMIN_API_KEY:
        return "admin__exempt"
    if key:
        return get_key_identifier(key)
    return request.client.host if request.client else "unknown"


def _get_limit_for_request() -> str:
    """Callable for @limiter.limit — slowapi calls this with no args."""
    return f"{RATE_LIMIT_PER_MINUTE}/minute"


limiter = Limiter(key_func=_rate_limit_key)

# --- Lifespan: init checkpointer + graph on startup, close pool on shutdown ---
_APP_START_TIME = time.time()
_pg_pool = None  # kept for graceful shutdown


def _clear_caches_on_startup() -> None:
    """Wipe chroma_store/ (OCR cache + all collection dirs) on every startup.

    Rationale (2026-09-06 policy):

      * OCR cache — file-hash-keyed OCR text. Earlier failed / partial
        OCR runs (e.g. Gemini 2.5-flash 504s) can persist incomplete text
        that every re-upload of the same PDF then reuses. Wiping forces
        a fresh OCR pass after every restart.
      * ChromaDB collection dirs — per-thread PDF embeddings. Wiping
        means users LOSE access to files uploaded in previous turns
        after any restart / deploy. Trade-off: deterministic clean
        state on every deploy vs multi-turn attachment persistence.
      * In-memory response_cache — naturally empty on process boot; no
        action needed.

    Opt out with `SKIP_CACHE_CLEAR_ON_STARTUP=1` when persistent
    multi-turn state is desired (e.g. prod with rare restarts).

    Race safety: under gunicorn preload_app=True, this fires per-worker.
    All workers race to wipe/recreate the same dir; rmtree(ignore_errors)
    + mkdir(exist_ok=True) tolerates the race. End state is always an
    empty chroma_store/. Chroma client is lazy-initialized after this
    (`get_chroma_client` on first request), so no in-flight file handles.
    """
    if os.environ.get("SKIP_CACHE_CLEAR_ON_STARTUP", "").strip().lower() in ("1", "true", "yes"):
        log.info("Startup: cache clear SKIPPED (SKIP_CACHE_CLEAR_ON_STARTUP set)")
        return
    from pathlib import Path
    root = Path(CHROMA_STORE_ROOT)
    if not root.exists():
        log.info("Startup: chroma_store not present, nothing to clear",
                 path=str(root))
        return
    try:
        subdirs = sum(1 for c in root.iterdir() if c.is_dir())
        files = sum(1 for c in root.iterdir() if c.is_file())
    except Exception:
        subdirs = files = -1
    try:
        shutil.rmtree(root, ignore_errors=True)
        root.mkdir(parents=True, exist_ok=True)
        log.info("Startup: chroma_store wiped",
                 subdirs_removed=subdirs, files_removed=files,
                 path=str(root))
    except Exception as e:
        log.error("Startup: chroma_store wipe failed", error=str(e)[:200])


@asynccontextmanager
async def lifespan(app: FastAPI):
    global _pg_pool
    log.info("Startup: initializing checkpointer and compiling agent graph")
    _clear_caches_on_startup()
    checkpointer, _pg_pool = await create_checkpointer()
    app.state.agent_graph = compile_graph(checkpointer=checkpointer)
    # Seed the in-flight gate gauges per worker (multiproc-safe — each
    # worker writes to its own gauge file, MultiProcessCollector sums them).
    METRICS["inflight_gate_capacity"].set(_MAX_INFLIGHT)
    METRICS["inflight_gate_available"].set(_MAX_INFLIGHT)

    # Gap #4 (2026-09-02): spawn in-app file GC loop so uploads/ and
    # chroma_store/ get swept every FILE_GC_INTERVAL_HOURS without
    # depending on the prod-daily-cleanup.yml cron. Task lives for the
    # lifetime of the app; cancelled cleanly on shutdown below.
    from .settings import FILE_GC_ENABLED
    # Load the new-codes embedding matrix off the request path, so the first
    # topic query can already use vector ranking (tools/shared/newacts_vector).
    try:
        from tools.shared.newacts_vector import warm_in_background
        warm_in_background()
    except Exception as _warm_err:
        log.warning("Newacts embedding warm-up not started", error=str(_warm_err)[:160])

    _gc_task = None
    if FILE_GC_ENABLED:
        from .file_gc import start_gc_loop
        _gc_task = asyncio.create_task(start_gc_loop(), name="file_gc_loop")
        log.info("Startup: file GC loop scheduled")
    else:
        log.info("Startup: file GC disabled (FILE_GC_ENABLED=0)")

    log.info("Startup complete")
    yield
    # Shutdown
    await _run_api.shutdown()
    if _gc_task is not None:
        _gc_task.cancel()
        try:
            await _gc_task
        except (asyncio.CancelledError, Exception):
            pass
    if _pg_pool is not None:
        log.info("Shutdown: closing PostgreSQL checkpointer pool")
        await _pg_pool.close()
    # Close sync chat-store pool if PostgreSQL backend
    from .chat_store import chat_store as _cs
    if hasattr(_cs, "_pool") and _cs._pool is not None:
        await asyncio.to_thread(_cs._pool.close)
        log.info("Shutdown: closed chat-store pool")


# --- App ---
app = FastAPI(title="Legal AI API v2", version="2.0.0", lifespan=lifespan)
app.state.limiter = limiter


@app.exception_handler(RateLimitExceeded)
async def rate_limit_handler(request: Request, exc: RateLimitExceeded):
    req_id = getattr(request.state, "request_id", "")
    return _error_response(429, "rate_limit_exceeded", "Rate limit exceeded. Please slow down.", req_id)


@app.exception_handler(HTTPException)
async def http_exception_handler(request: Request, exc: HTTPException):
    req_id = getattr(request.state, "request_id", "")
    error_code = _HTTP_ERROR_CODES.get(exc.status_code, f"http_{exc.status_code}")
    if isinstance(exc.detail, dict):
        # Structured detail (the case workspace raises {"code": ..., ...}):
        # the specific code becomes `error` and the object is kept as
        # `detail`, so clients read detail.code instead of parsing a string.
        code = exc.detail.get("code")
        if isinstance(code, str) and code:
            error_code = code
        message = str(exc.detail.get("message") or error_code)
        return _error_response(exc.status_code, error_code, message, req_id, detail=exc.detail)
    return _error_response(exc.status_code, error_code, str(exc.detail), req_id)


@app.exception_handler(RequestValidationError)
async def validation_exception_handler(request: Request, exc: RequestValidationError):
    req_id = getattr(request.state, "request_id", "")
    errors = exc.errors()
    message = errors[0]["msg"] if errors else "Request validation error"
    # Strip "input" (raw user payload — PII/large text) and "url" (Pydantic
    # docs link, noise) so the log stays tight and leak-safe.
    field_errors = [
        {"loc": e.get("loc"), "msg": e.get("msg"), "type": e.get("type")}
        for e in errors
    ]
    # Diagnostic body capture (added 2026-06-21 to chase lawttorney.ai 422s).
    # request.state.cached_body is set by _cache_request_body_for_diagnostics
    # middleware below for small POSTs (<100KB).
    cached_body = getattr(request.state, "cached_body", None)
    body_size = len(cached_body) if cached_body is not None else None
    body_preview = None
    no_body = request.url.path.startswith(_NO_BODY_LOG_PREFIXES)
    if no_body:
        body_preview = "<not logged: case workspace>"
    elif cached_body is not None:
        try:
            body_preview = cached_body.decode("utf-8", errors="replace")
        except Exception as e:
            body_preview = f"<undecodable: {e}>"
    log.warning(
        "Request validation failed",
        request_id=req_id,
        path=request.url.path,
        method=request.method,
        client=request.client.host if request.client else None,
        content_type=request.headers.get("content-type", ""),
        user_agent=request.headers.get("user-agent", ""),
        referer=request.headers.get("referer", ""),
        body_size=body_size,
        body=body_preview,
        errors=field_errors,
    )
    if no_body:
        # Same {"detail": {"code": ...}} shape as every other case-workspace error.
        fields = [{"loc": list(e.get("loc") or []), "msg": e.get("msg"), "type": e.get("type")}
                  for e in errors]
        return _error_response(422, "validation_error", message, req_id,
                               detail={"code": "validation_error", "fields": fields})
    return _error_response(422, "validation_error", message, req_id)


@app.exception_handler(Exception)
async def global_exception_handler(request: Request, exc: Exception):
    req_id = getattr(request.state, "request_id", "")
    log.error("Unhandled exception", exc_info=True, request_id=req_id, path=request.url.path)
    return _error_response(500, "internal_server_error", "An unexpected error occurred.", req_id)

# CORS: restrict to configured domain in production (set ALLOWED_ORIGINS in .env)
# Example: ALLOWED_ORIGINS=https://yourdomain.com,https://app.yourdomain.com
_raw_origins = os.getenv("ALLOWED_ORIGINS", "*")
_cors_origins = [o.strip() for o in _raw_origins.split(",") if o.strip()] or ["*"]

app.add_middleware(
    CORSMiddleware,
    allow_origins=_cors_origins,
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)

# ── ProxyHeaders: trust X-Forwarded-For ONLY from configured upstreams ───
# When the app sits behind nginx (Phase 8 cutover), every request appears to
# come from 127.0.0.1 unless we honour X-Forwarded-For. That breaks IP-based
# logging and (for any unauthenticated rate-limited route) makes every client
# share one bucket. Starlette's ProxyHeadersMiddleware rewrites
# request.client.host from the rightmost forwarded hop, but ONLY when the
# immediate TCP peer is in trusted_hosts — preventing spoofing from the
# public internet.
#
# Set TRUSTED_PROXY_IPS to a comma-separated list (e.g. "127.0.0.1") in prod.
# Leave unset in dev so request.client.host stays accurate.
_trusted_proxies = os.getenv("TRUSTED_PROXY_IPS", "").strip()
if _trusted_proxies:
    from starlette.middleware.proxy_headers import ProxyHeadersMiddleware
    app.add_middleware(
        ProxyHeadersMiddleware,
        trusted_hosts=[h.strip() for h in _trusted_proxies.split(",") if h.strip()],
    )


# ── Request ID middleware (must run before metrics so errors include request_id) ─

@app.middleware("http")
async def request_id_middleware(request: Request, call_next):
    """Assign a short request ID to every request so exception handlers can include it."""
    rid = str(uuid.uuid4())[:8]
    request.state.request_id = rid
    set_request_id(rid)
    return await call_next(request)


# ── Body cache for 422 diagnostic logging ────────────────────────────────────
# Stashes raw request body on request.state for validation_exception_handler.
# Bounded by Content-Length to avoid buffering large file uploads. Added
# 2026-06-21 to capture what lawttorney.ai clients are actually sending when
# they hit 422 — the validation handler alone tells us which field is missing,
# not what the client sent in place of it.

_BODY_CACHE_MAX_BYTES = 100 * 1024  # 100 KB cap — large enough for any
                                     # text query, small enough that even a
                                     # malicious POST flood can't blow memory.


@app.middleware("http")
async def _cache_request_body_for_diagnostics(request: Request, call_next):
    if request.method in ("POST", "PUT", "PATCH"):
        cl = request.headers.get("content-length", "")
        try:
            size = int(cl) if cl else -1
        except ValueError:
            size = -1
        ct = request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
        # Only cache JSON bodies. Multipart/form-data uploads must NOT be
        # cached here: re-priming `request._receive` with a single-shot
        # http.request returner breaks streaming responses (SSE), because
        # Starlette's BaseHTTPMiddleware later calls receive() again to
        # detect client disconnect — and our naive _receive returned the
        # same body event, triggering `RuntimeError: Unexpected message
        # received: http.request`. The 422 diagnostics we added this for
        # only need JSON capture anyway (the lawttorney.ai 422 spike was
        # all JSON POSTs missing the `query` field).
        if (
            0 < size <= _BODY_CACHE_MAX_BYTES
            and (ct.startswith("application/json") or ct.startswith("text/"))
        ):
            # Read the body once. Starlette's Request caches it on
            # `request._body` automatically, so downstream FastAPI handlers
            # that call `await request.body()` or `await request.json()`
            # will hit the cache and never touch the underlying ASGI
            # receive callable. We deliberately DO NOT replace
            # `request._receive` — replacing it broke /pyapi/search/stream
            # (and would break any future streaming JSON endpoint) because
            # Starlette's StreamingResponse runs a concurrent
            # `listen_for_disconnect` task that calls receive() to detect
            # client closure. A replaced _receive that blocks or returns a
            # duplicate http.request short-circuits the entire SSE stream
            # to one event ([thread_id]) before the response body can flow.
            body = await request.body()
            request.state.cached_body = body
    return await call_next(request)


# ── Prometheus metrics middleware ─────────────────────────────────────────────

@app.middleware("http")
async def metrics_middleware(request: Request, call_next):
    """Record HTTP request count, latency, and active request gauge."""
    # Exclude the metrics endpoint itself to avoid noise
    if request.url.path == "/pyapi/metrics":
        return await call_next(request)

    METRICS["active_requests"].inc()
    t0 = time.time()
    response = None
    status_code = 500
    try:
        response = await call_next(request)
        status_code = response.status_code
        return response
    finally:
        latency = time.time() - t0
        endpoint = request.url.path
        METRICS["active_requests"].dec()
        METRICS["requests_total"].labels(
            endpoint=endpoint,
            method=request.method,
            status_code=str(status_code),
        ).inc()
        METRICS["request_latency_seconds"].labels(endpoint=endpoint).observe(latency)


# ── In-flight gate (Phase 3 backpressure) ────────────────────────────────────
# A single drafting request spawns 10–15 parallel Gemini calls internally.
# Without a request-entry cap, one user's drafting burst eats all worker
# slots and starves everyone else. The semaphore here caps concurrent
# in-flight requests *per worker*. Excess requests fail fast with 503 +
# Retry-After instead of queueing for minutes.
#
# Sized so N_workers × MAX_INFLIGHT_PER_WORKER ≥ target concurrency × 1.2
# (e.g. 6 × 10 = 60 capacity for a 50-stream target). Tune via env.

# 10 -> 20 (2026-10-16): drafting may now hold 10 requests per worker
# (DRAFTING_MAX_CONCURRENT) for ~5 min each; at 10 that left no slots for
# every other call, thread lists and feedback included.
_MAX_INFLIGHT = int(os.getenv("MAX_INFLIGHT_PER_WORKER", "20"))
_inflight_sem = asyncio.Semaphore(_MAX_INFLIGHT)
_INFLIGHT_EXCLUDE_PATHS = {
    "/", "/pyapi/health", "/pyapi/health/detailed",
    "/pyapi/health/verifier_stats", "/pyapi/metrics", "/pyapi/health/runs",
}
_INFLIGHT_RETRY_AFTER_SEC = 5

# NOTE: Gauge seeding happens in the lifespan startup (one per worker).
# Doing it at module-load time only fires once in the gunicorn master
# under preload_app=True, which means under PROMETHEUS_MULTIPROC_DIR each
# worker would have an unset gauge — and `livesum` would return only the
# master's value (10) instead of N × 10 across all workers.


@app.middleware("http")
async def inflight_gate(request: Request, call_next):
    """Per-worker backpressure cap. Fails fast with 503 when saturated."""
    if request.url.path in _INFLIGHT_EXCLUDE_PATHS:
        return await call_next(request)

    # Non-blocking acquire: if no slot is available within 50 ms, reject.
    # 50 ms is short enough that callers don't pile up but long enough to
    # absorb micro-bursts during normal load.
    try:
        await asyncio.wait_for(_inflight_sem.acquire(), timeout=0.05)
    except asyncio.TimeoutError:
        METRICS["inflight_gate_rejections_total"].labels(
            endpoint=request.url.path,
        ).inc()
        log.warning(
            "in-flight gate rejected request",
            path=request.url.path,
            capacity=_MAX_INFLIGHT,
            request_id=getattr(request.state, "request_id", ""),
        )
        return JSONResponse(
            status_code=503,
            headers={"Retry-After": str(_INFLIGHT_RETRY_AFTER_SEC)},
            content={
                "error": "server_busy",
                "message": "Worker at in-flight capacity. Retry shortly.",
                "request_id": getattr(request.state, "request_id", ""),
            },
        )

    METRICS["inflight_gate_available"].dec()
    try:
        return await call_next(request)
    finally:
        _inflight_sem.release()
        METRICS["inflight_gate_available"].inc()


# --- Frontend UI ---
_FRONTEND_PATH = os.path.join(os.path.dirname(os.path.dirname(__file__)), "frontend.html")

@app.get("/", response_class=HTMLResponse)
async def serve_frontend():
    """Serve the frontend UI at root."""
    try:
        with open(_FRONTEND_PATH, "r", encoding="utf-8") as f:
            return HTMLResponse(content=f.read())
    except FileNotFoundError:
        return HTMLResponse(content="<h1>Frontend not found</h1>", status_code=404)

# --- Word Add-in Static Files ---
_WORD_ADDIN_DIR = os.path.join(os.path.dirname(os.path.dirname(__file__)), "word-addin")
if os.path.isdir(_WORD_ADDIN_DIR):
    from fastapi.staticfiles import StaticFiles
    app.mount("/word-addin", StaticFiles(directory=_WORD_ADDIN_DIR, html=True), name="word-addin")


# --- Request / Response Schemas ---

_VALID_LANGUAGES = {
    "en", "hi", "bn", "te", "mr", "ta", "kn", "ml", "gu", "pa", "ur", "or", "as", "sa",
}


class SearchRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True)
    # alias keeps backward-compat with existing clients sending "Promptquery"
    prompt_query: str = Field(..., alias="Promptquery", min_length=1, max_length=200000)
    globalThreadId: Optional[str] = None
    preferred_language: Optional[str] = None  # ISO 639-1 override (skips auto-detection)
    # "lawyer" | "non_lawyer": the user's own answer to the role_question
    # event, kept on their platform profile and sent with every request once
    # known. See core/user_role.py.
    user_role: Optional[str] = None
    # FSD JWT for Google Docs/Notion URL extraction. When set, the pipeline
    # detects integration URLs in prompt_query, checks user's connection,
    # extracts content, and injects it into the agent state.
    integration_token: Optional[str] = None
    # Drafting-only: include "## REFERENCES & CITATIONS" appendix (fans out
    # Scenario/Legislation/Judgment alongside Drafting). None → use
    # DRAFTING_CITE_APPENDIX_DEFAULT env default (off).
    cite_appendix: Optional[bool] = None
    # Regenerate (Sagar's bug #5, 2026-06-16): when set, this is the
    # PREVIOUS assistant response. The orchestrator short-circuits the
    # full agent pipeline and runs ONE Gemini Flash refinement call
    # that polishes the previous output without changing structure or
    # generating fresh content. Preserves user-perceived continuity:
    # "regenerate" produces a polished version of the prior answer,
    # not a completely different new answer.
    regenerate_of: Optional[str] = Field(
        None, max_length=200000,
        description="Previous assistant response to refine.",
    )
    # Who is asking (2026-11-24). The app sends its own user id so the
    # thread can be tied to its owner in threads.user_id; the first step
    # towards telling a user their answer finished without asking Node.
    # Optional while the app rolls the field out. Not used for
    # authorisation: the X-API-Key still gates access.
    user_id: Optional[str] = Field(None, max_length=128)
    # Background runs (2026-11-27): for an edited or regenerated answer, the
    # Node history id of the answer it replaces (StoreHistory's ParentId).
    # Python only passes it on when it saves the answer to Node itself;
    # unused otherwise. The mobile app sends it as `parent_history_id`.
    parent_id: Optional[Union[int, str]] = Field(
        None, validation_alias=AliasChoices("parent_id", "parent_history_id"))

    @field_validator("parent_id", mode="before")
    @classmethod
    def _clean_parent_id(cls, v):
        # Never fails a request: anything unusable becomes None.
        if v is None or isinstance(v, bool):
            return None
        v = str(v).strip()[:32]
        return v or None

    @field_validator("user_id", mode="before")
    @classmethod
    def _clean_user_id(cls, v):
        if v is None:
            return None
        v = str(v).strip()
        return v or None


class SearchResponse(BaseModel):
    globalThreadId: Optional[str]
    result: str
    # Detailed input/output/cache breakdown for the entire request, plus
    # per-agent and per-model rollups and per-LLM-call list. See
    # core/token_tracker.TokenUsage.to_dict() for the schema. The aggregate
    # total is at token_usage.total_tokens. (The legacy
    # total_tokens_consumed flat int was removed in favour of this field.)
    token_usage: Optional[dict] = None
    source: list[dict]
    agents_used: list[str]
    # Memory context metadata
    effective_query: Optional[str] = None
    query_rewritten: bool = False
    conversation_turn: int = 0
    # UX features
    followup_suggestions: list[str] = []


class FeedbackRequest(BaseModel):
    thread_id: str = Field(..., min_length=1)
    turn_number: int = Field(..., ge=1)
    rating: str = Field(..., pattern=r"^(up|down)$")
    comment: Optional[str] = None


class PdfChatRequest(BaseModel):
    uniqueString: str = Field(..., min_length=1)
    question: str = Field(..., min_length=1, max_length=200000)


# --- Helpers ---

async def _generate_followup_suggestions(
    query: str, response: str, agents_used: list[str],
) -> list[str]:
    """Generate 3 follow-up question suggestions using Gemini Flash Lite."""
    from core.clients import get_gemini_flash as get_gemini_flash_lite
    from langchain_core.prompts import ChatPromptTemplate
    from config.prompts import FOLLOWUP_SUGGESTIONS_PROMPT

    llm = get_gemini_flash_lite(temperature=0.7)
    prompt = ChatPromptTemplate.from_template(FOLLOWUP_SUGGESTIONS_PROMPT)
    chain = prompt | llm
    result = await chain.ainvoke({
        "query": query,
        "response_preview": response[:500],
        "agents_used": ", ".join(agents_used) if agents_used else "general",
    })

    # Parse JSON array from response — handle various LLM output formats
    text = result.text.strip()
    # Strip markdown code fences if present (``` or single `)
    if text.startswith("```"):
        text = text.split("\n", 1)[-1].rsplit("```", 1)[0].strip()
    elif text.startswith("`") and text.endswith("`"):
        text = text.strip("`").strip()
    # Extract JSON array from surrounding text if needed
    import re
    match = re.search(r'\[.*\]', text, re.DOTALL)
    if match:
        text = match.group(0)
    try:
        suggestions = json.loads(text)
    except (json.JSONDecodeError, ValueError):
        log.debug("Followup suggestions JSON parse failed", text=text[:100])
        return []
    # Handle dict wrapper like {"suggestions": [...]}
    if isinstance(suggestions, dict):
        for v in suggestions.values():
            if isinstance(v, list):
                suggestions = v
                break
    if isinstance(suggestions, list) and len(suggestions) >= 1:
        return [str(s)[:60] for s in suggestions[:3]]
    return []


def _build_initial_state(
    query: str, thread_id: str,
    unique_string: str | None = None,
    file_context: dict | None = None,
    preferred_language: str | None = None,
    cite_appendix: bool | None = None,
    regenerate_of: str | None = None,
) -> dict:
    """Build the initial LangGraph state with all required fields."""
    # Validate and normalise preferred_language (client override for user_language)
    lang = ""
    if preferred_language and preferred_language in _VALID_LANGUAGES:
        lang = preferred_language
    return {
        "messages": [],
        "original_query": query,
        "query": query,
        "thread_id": thread_id,
        "unique_string": unique_string,
        "user_language": lang,   # "" → memory node will auto-detect; non-empty → skip detection
        "task": None,
        "tasks_planned": [],
        "agent_queries": {},
        "response_instructions": "",
        "chat_history": [],
        "summary_text": "",
        "agent_results": {},
        "is_blocked": False,
        "block_reason": None,
        "file_context": file_context,
        "integration_context": None,
        "cite_appendix": cite_appendix,
        # Sagar bug #5: previous assistant response to refine. The orchestrator
        # short-circuits when this is set — see _refine_existing_response in
        # agents/orchestrator.py.
        "regenerate_of": regenerate_of,
        "final_response": "",
        "source_metadata": [],
        "tokens_consumed": 0,
    }


def _safe_persist_dir(unique_string: str) -> str:
    """Sanitize unique_string to prevent path traversal."""
    safe_name = secure_filename(unique_string)
    if not safe_name:
        raise HTTPException(status_code=400, detail="Invalid uniqueString")
    persist_dir = os.path.realpath(os.path.join(CHROMA_STORE_ROOT, safe_name))
    if not persist_dir.startswith(CHROMA_STORE_ROOT):
        raise HTTPException(status_code=400, detail="Invalid uniqueString")
    return persist_dir


# ============================================================
# Legal Q&A Routes (LangGraph agent flow)
# ============================================================

@app.post("/pyapi/search", response_model=SearchResponse, dependencies=[Depends(require_user_key)])
@limiter.limit(_get_limit_for_request)
async def search(data: SearchRequest, request: Request):
    """Main legal Q&A endpoint (batch mode).

    Invokes the full multi-agent graph and returns the complete response:
    guardrail → memory → orchestrator → [domain agents] → synthesize → guardrail
    """
    agent_graph = request.app.state.agent_graph
    thread_id = data.globalThreadId or str(uuid.uuid4())
    req_id = set_request_id(thread_id[:8])
    _req_start = time.perf_counter()

    log.info("Search request received",
             query=data.prompt_query[:100], thread_id=thread_id,
             query_len=len(data.prompt_query),
             has_user_id=bool(data.user_id))

    _ident = _request_identity(request, integration_token=data.integration_token,
                               payload_user_id=data.user_id)
    data.user_id = _ident.user_id or None
    # One answer at a time per thread: a background run in progress owns it.
    # Only while a runner is serving: with none alive, a stuck run would
    # otherwise lock the thread until the runner returns (its sweeper is
    # what clears stuck runs).
    if (_run_api.background_runs_enabled() and data.globalThreadId
            and await _run_api.runner_available()):
        _busy = await _run_api.conflict_response(thread_id, endpoint="/pyapi/search")
        if _busy is not None:
            return _busy

    # --- Cache check: skip graph for repeated first-turn queries ---
    _is_first_turn = not data.globalThreadId  # no thread = first turn
    if _is_first_turn:
        cached = response_cache.get(
            data.prompt_query,
            language=(data.preferred_language or ""),
            cite_appendix=data.cite_appendix,
        )
        if cached:
            _latency_ms = int((time.perf_counter() - _req_start) * 1000)
            log.info("Cache hit, returning cached response",
                     latency_ms=_latency_ms, agents=cached.agents_used)
            # `repair_zero_total` covers the case where the stored dict is
            # populated but all-zero (live ContextVar tracker was lost on
            # the request that filled the cache). Falls back to the
            # per-agent AgentResult sum so the emitted total is honest.
            from core.token_tracker import repair_zero_total
            cached_token_usage = repair_zero_total(
                cached.token_usage or {
                    "input_tokens": 0, "output_tokens": 0,
                    "total_tokens": cached.tokens_consumed or 0,
                    "cache_read_tokens": 0, "cache_creation_tokens": 0,
                    "reasoning_tokens": 0, "cost_usd": 0.0,
                    "by_agent": {}, "calls": [],
                },
                cached.tokens_consumed or 0,
            )

            # Persist the turn even on a cache hit — otherwise Turn 2 loads
            # empty history from Postgres and the assistant "forgets" Turn 1.
            _cached_turn = 0
            try:
                _cached_turn = await chat_store.save_turn(
                    thread_id, data.prompt_query, cached.response,
                    user_intent_json="",
                    task="",
                    tasks_planned_json=json.dumps(cached.agents_used or []),
                    primary_artifact_kind="",
                    user_id=data.user_id or "",
                )
            except Exception as e:
                log.error("Failed to save cached turn to chat history",
                          thread_id=thread_id[:12], error=str(e))

            # Observability: same log row shape as the live path so
            # dashboards keep working. fallback_used=False (only
            # non-fallback responses reach the cache in the first place).
            _fire_and_forget(chat_store.log_request(
                thread_id=thread_id,
                endpoint="/pyapi/search",
                query_preview=data.prompt_query[:300],
                user_language=(data.preferred_language or "en"),
                tasks_planned=[],
                agents_used=cached.agents_used or [],
                total_latency_ms=_latency_ms,
                total_tokens=cached.tokens_consumed or 0,
                fallback_used=False,
                is_blocked=False,
            ))

            # Regenerate followup suggestions on demand — cheap relative to
            # the pipeline we just skipped, and the schema expects them.
            _cached_followups: list[str] = []
            try:
                _cached_followups = await _generate_followup_suggestions(
                    data.prompt_query, cached.response, cached.agents_used or [],
                )
            except Exception as e:
                log.warning("Cached followup suggestions failed",
                            error=str(e))

            from core.url_filter import sanitize_source_records as _sanitize_srcs
            return SearchResponse(
                globalThreadId=thread_id,
                result=cached.response,
                token_usage=cached_token_usage,
                source=_sanitize_srcs(cached.source_metadata),
                agents_used=cached.agents_used,
                conversation_turn=_cached_turn,
                followup_suggestions=_cached_followups,
            )

    initial_state = _build_initial_state(
        data.prompt_query, thread_id,
        preferred_language=data.preferred_language,
        cite_appendix=data.cite_appendix,
        regenerate_of=data.regenerate_of,
    )
    config = {"configurable": {"thread_id": thread_id}}

    # Langfuse tracing (optional, fail-safe) — same wiring as the streaming
    # path in core/chat_runner.py. No-op when tracing is unavailable.
    from core.tracing import get_langfuse_callback, trace_metadata
    _lf_handler = get_langfuse_callback()
    if _lf_handler is not None:
        config["callbacks"] = [_lf_handler]
        config["metadata"] = trace_metadata(thread_id=thread_id, endpoint="search")

    # Initialise the per-request token tracker. Every LLM call made by
    # any agent / orchestrator step on this asyncio task accumulates here.
    from core.token_tracker import start_request as _start_token_tracking
    _token_tracker = _start_token_tracking()

    _graph_error: str | None = None
    try:
        # Seed the request-scoped deadline (285s = 300s outer minus 15s
        # slack for finalisation) so deeply nested `bounded_wait_for`
        # calls clamp their local timeouts to the remaining budget instead
        # of blindly using 45s + 60s + ... and blowing the outer envelope.
        from core.deadline import deadline_scope
        from core.settings import CHAT_REQUEST_DEADLINE_S, CHAT_REQUEST_TIMEOUT_S
        with log_time(log, "Full graph execution"), deadline_scope(seconds=CHAT_REQUEST_DEADLINE_S):
            final_state = await asyncio.wait_for(
                agent_graph.ainvoke(initial_state, config=config),
                timeout=CHAT_REQUEST_TIMEOUT_S,
            )
    except asyncio.TimeoutError:
        _graph_error = "timeout"
        log.error("Agent graph execution timed out",
                  timeout_s=CHAT_REQUEST_TIMEOUT_S, query=data.prompt_query[:100])
        raise HTTPException(status_code=504, detail="Request timed out. Please try a simpler query.")
    except Exception as e:
        _graph_error = short_err(e)
        log.error("Agent graph execution failed", exc_info=True, error=short_err(e))
        raise HTTPException(status_code=500, detail="Internal server error")

    # Handle blocked queries
    if final_state.get("is_blocked"):
        log.warning("Query blocked by safety filter",
                    reason=final_state.get("block_reason", "unknown"))
        from core.token_tracker import repair_zero_total
        _blocked_usage = repair_zero_total(
            _token_tracker.to_dict(include_calls=True),
            final_state.get("tokens_consumed", 0) or 0,
        )
        return SearchResponse(
            globalThreadId=thread_id,
            result=final_state.get("block_reason", "Query blocked by safety filter."),
            token_usage=_blocked_usage,
            source=[{"source_type": "blocked", "title": "Blocked", "content": ["Query blocked by safety filter"]}],
            agents_used=[],
        )

    # Build response
    agent_results = final_state.get("agent_results", {})
    agents_used = list(agent_results.keys())
    total_tokens = final_state.get("tokens_consumed", 0)
    response_len = len(final_state.get("final_response", ""))

    log.info("Search request completed",
             agents_used=agents_used, total_tokens=total_tokens,
             response_len=response_len, thread_id=thread_id)

    # --- Record metrics ---
    _latency_ms = int((time.perf_counter() - _req_start) * 1000)
    for agent in agents_used:
        METRICS["agent_invocations_total"].labels(agent=agent).inc()
    for task in final_state.get("tasks_planned", []):
        METRICS["tasks_planned_total"].labels(task_type=task).inc()
    if final_state.get("is_blocked"):
        METRICS["guardrail_blocks_total"].labels(stage="input").inc()
    if total_tokens > 0:
        METRICS["llm_tokens_total"].labels(model="total", token_type="output").inc(total_tokens)

    # --- Log request to SQLite (fire-and-forget) ---
    # Handle both dataclass AgentResult (the norm) and dict shapes. The
    # earlier `isinstance(r, dict)` filter silently dropped every real
    # AgentResult, so _fallback_used was permanently False.
    def _agent_fallback_used(r) -> bool:
        if isinstance(r, dict):
            return bool(r.get("fallback_used"))
        return bool(getattr(r, "fallback_used", False))

    _fallback_used = any(
        _agent_fallback_used(r)
        for r in final_state.get("agent_results", {}).values()
    )
    # Audit 2026-09-15: an answer assembled while a planned agent errored
    # (timeout, ReAct overrun) is degraded; do not replay it for an hour.
    _degraded = any(
        (r.get("error") if isinstance(r, dict) else getattr(r, "error", None))
        for r in final_state.get("agent_results", {}).values()
    )
    _fire_and_forget(chat_store.log_request(
        thread_id=thread_id,
        endpoint="/pyapi/search",
        query_preview=data.prompt_query[:300],
        user_language=final_state.get("user_language", "en"),
        tasks_planned=final_state.get("tasks_planned", []),
        agents_used=agents_used,
        total_latency_ms=_latency_ms,
        total_tokens=total_tokens,
        fallback_used=_fallback_used,
        is_blocked=bool(final_state.get("is_blocked")),
        error=_graph_error,
    ))

    # --- L4: Quality scoring — per-agent sample rate handled by
    # should_score() (retrieval 10%, Drafting 5%). Fire-and-forget.
    _final_response = final_state.get("final_response", "")
    if _final_response and not final_state.get("is_blocked"):
        from .quality import should_score as _should_score
        if _should_score(agents_used):
            _fire_and_forget(_score_response(
                query=data.prompt_query,
                response=_final_response,
                agents_used=agents_used,
                thread_id=thread_id,
            ))

    # Memory context metadata
    effective_query = final_state.get("query", data.prompt_query)
    query_rewritten = effective_query != data.prompt_query
    conversation_turn = 0

    # Save chat history to SQLite (non-blocking, don't fail the response).
    # Also persists per-turn typed state (user_intent, task, tasks_planned,
    # primary_artifact_kind) so Turn N+1 can inherit instead of re-derive
    # — see docs/followup_pipeline_simplification_plan.md Level 1.
    final_response = final_state.get("final_response", "")
    if not final_state.get("is_blocked") and final_response:
        _turn_intent_obj = final_state.get("user_intent")
        _turn_intent_json = ""
        if _turn_intent_obj is not None:
            try:
                _turn_intent_json = _turn_intent_obj.model_dump_json()
            except Exception as e:
                log.warning("Failed to serialise user_intent; storing empty",
                            error=str(e)[:200])
        _turn_task = final_state.get("task") or ""
        _turn_tasks_planned = final_state.get("tasks_planned") or []
        # Drafting-produced artefact detection: mirrors the streaming path
        # in chat_runner.py so both endpoints tag the turn identically.
        _drafting_result = (
            final_state.get("agent_results", {}).get("Drafting")
        )
        _turn_artifact_kind = ""
        if _drafting_result is not None:
            _content = getattr(_drafting_result, "content", "") or (
                _drafting_result.get("content", "")
                if isinstance(_drafting_result, dict) else ""
            )
            _error = getattr(_drafting_result, "error", None) or (
                _drafting_result.get("error")
                if isinstance(_drafting_result, dict) else None
            )
            if _content and not _error:
                _turn_artifact_kind = "draft"
        try:
            conversation_turn = await chat_store.save_turn(
                thread_id, effective_query, final_response,
                user_intent_json=_turn_intent_json,
                task=_turn_task,
                tasks_planned_json=json.dumps(_turn_tasks_planned),
                primary_artifact_kind=_turn_artifact_kind,
                user_id=data.user_id or "",
            )
            log.debug("Chat history saved",
                      thread_id=thread_id[:12], turn=conversation_turn)
        except Exception as e:
            log.error("Failed to save chat history",
                      thread_id=thread_id[:12], error=str(e))

    # Generate follow-up suggestions (non-blocking)
    followup_suggestions = []
    if final_response and not final_state.get("is_blocked"):
        try:
            followup_suggestions = await _generate_followup_suggestions(
                data.prompt_query, final_response, agents_used
            )
        except Exception as e:
            log.warning("Followup suggestions failed", error=str(e))

    # --- Cache store: save first-turn responses for future hits ---
    # Skip caching when any agent fell back to web-grounded search: those
    # responses reflect a non-deterministic branch (ES-hits vs web-fallback
    # flips on repeat calls when the relevance gate is borderline), so
    # replaying them for the TTL would pin the wrong branch for future
    # users. See the RESPONSE_CACHE_ENABLED comment in core/settings.py.
    from core.url_filter import sanitize_source_records as _sanitize_srcs
    from core.web_sources import resolve_web_source_records as _resolve_web
    _clean_sources = _sanitize_srcs(
        await _resolve_web(final_state.get("source_metadata", [])))

    # Repair the emitted token_usage in one place so both the cache write
    # and the response body share the same honest total. Fallback is the
    # per-agent AgentResult sum (state["tokens_consumed"]) — non-zero even
    # when the ContextVar tracker was lost mid-request. "token_usage should
    # never be 0" invariant.
    from core.token_tracker import repair_zero_total
    _emitted_token_usage = repair_zero_total(
        _token_tracker.to_dict(include_calls=True), total_tokens,
    )
    _emitted_total = (_emitted_token_usage.get("total_tokens") or 0)

    if (
        _is_first_turn
        and final_response
        and not final_state.get("is_blocked")
        and not _fallback_used
        and not _degraded
        and _emitted_total > 0
    ):
        response_cache.set(
            data.prompt_query,
            CacheEntry(
                response=final_response,
                source_metadata=_clean_sources,
                agents_used=agents_used,
                tokens_consumed=total_tokens,
                token_usage=_emitted_token_usage,
            ),
            language=(data.preferred_language or ""),
            cite_appendix=data.cite_appendix,
        )

    return SearchResponse(
        globalThreadId=thread_id,
        result=final_response,
        token_usage=_emitted_token_usage,
        source=_clean_sources,
        agents_used=agents_used,
        effective_query=effective_query if query_rewritten else None,
        query_rewritten=query_rewritten,
        conversation_turn=conversation_turn,
        followup_suggestions=followup_suggestions,
    )


# --- Node → User-Friendly Status Messages ---

_NODE_STATUS = {
    "guardrail_input": "Validating query...",
    "memory": "Loading context...",
    "orchestrator_plan": "Planning search strategy...",
    "legislation": "Searching legislation...",
    "judgment": "Searching court judgments...",
    "newacts": "Searching legal provisions...",
    "drafting": "Generating legal draft...",
    "scenario": "Analyzing legal scenario...",
    "constitution": "Searching constitutional provisions...",
    "maxim": "Searching legal maxims...",
    "legal_concepts": "Explaining legal concepts...",
    "document": "Searching uploaded documents...",
    "sci_judgment": "Searching Supreme Court judgments...",
    "gst_judgment": "Searching GST AAAR orders...",
    "tribunal_judgment": "Searching tribunal orders...",
    "orchestrator_synthesize": "Injecting citations into draft...",
    "guardrail_output": "Finalizing...",
    "blocked_response": "Query blocked.",
}


async def _search_stream_events(
    agent_graph,
    *,
    query: str,
    thread_id: str,
    is_first_turn: bool,
    preferred_language,
    integration_token,
    cite_appendix,
    regenerate_of,
    user_id,
    user_role: str | None = None,
    run_id: str | None = None,
    emit_thread_id: bool = True,
):
    """/pyapi/search/stream's pipeline call, as SSE strings. The endpoint runs
    it inline; the runner (core/run_executor.py) runs it for background runs."""
    from core.chat_runner import ChatRunnerInputs, run_chat_pipeline
    pipeline_inputs = ChatRunnerInputs(
        agent_graph=agent_graph,
        query=query,
        thread_id=thread_id,
        is_first_turn=is_first_turn,
        endpoint_name="/pyapi/search/stream",
        preferred_language=preferred_language,
        file_context=None,
        integration_token=integration_token,
        cite_appendix=cite_appendix,
        regenerate_of=regenerate_of,
        user_id=user_id,
        user_role=user_role,
        run_id=run_id,
        enable_cache=True,
        enable_quality_scoring=True,
        skip_thread_id_event=not emit_thread_id,
    )
    async for sse_chunk in run_chat_pipeline(
        pipeline_inputs,
        build_initial_state=_build_initial_state,
        followup_suggestions_fn=_generate_followup_suggestions,
        async_timeout_cm=_async_timeout,
        node_status_map=_NODE_STATUS,
    ):
        yield sse_chunk


@app.post("/pyapi/search/stream", dependencies=[Depends(require_user_key)])
@limiter.limit(_get_limit_for_request)
async def search_stream(data: SearchRequest, request: Request):
    """Streaming legal Q&A endpoint (SSE).

    Accepts JSON body (`SearchRequest`). Now also supports the
    `integration_token` field to enable Google Docs/Notion URL extraction
    without changing the request shape (just add one field).

    All streaming/persistence/caching logic is delegated to
    `core.chat_runner.run_chat_pipeline` which is shared with /pyapi/chat.
    """
    agent_graph = request.app.state.agent_graph
    thread_id = data.globalThreadId or str(uuid.uuid4())
    set_request_id(thread_id[:8])

    log.info("Stream request received",
             query=data.prompt_query[:100], thread_id=thread_id,
             has_integration_token=bool(getattr(data, "integration_token", None)),
             has_user_id=bool(data.user_id))

    _ident = _request_identity(request, integration_token=getattr(data, "integration_token", None),
                               payload_user_id=data.user_id)
    _user_id = _ident.user_id or None

    # Background run: generated by the runner, streamed from the run store.
    if _run_api.background_runs_enabled() and await _run_api.runner_available_counted():
        return await _run_api.start_run(
            endpoint="/pyapi/search/stream",
            thread_id=thread_id,
            is_first_turn=not data.globalThreadId,
            ident=_ident,
            request_fields={
                "query": data.prompt_query,
                "preferred_language": data.preferred_language,
                "cite_appendix": getattr(data, "cite_appendix", None),
                "regenerate_of": getattr(data, "regenerate_of", None),
                "parent_id": data.parent_id,
                "user_role": data.user_role,
            },
            integration_token=getattr(data, "integration_token", None),
        )

    async def event_generator():
        try:
            async for sse_chunk in _search_stream_events(
                agent_graph,
                query=data.prompt_query,
                thread_id=thread_id,
                is_first_turn=not data.globalThreadId,
                preferred_language=data.preferred_language,
                integration_token=getattr(data, "integration_token", None),
                cite_appendix=getattr(data, "cite_appendix", None),
                regenerate_of=getattr(data, "regenerate_of", None),
                user_id=_user_id,
                user_role=data.user_role,
            ):
                yield sse_chunk
        except (asyncio.CancelledError, GeneratorExit):
            # Client closed the SSE connection mid-stream. Log so prod incidents
            # are debuggable (high disconnect rates may indicate proxy timeouts
            # or UX bugs). Re-raise so Starlette completes the cancellation
            # cleanly — suppressing CancelledError breaks structured concurrency.
            log.info("SSE client disconnected mid-stream",
                     endpoint="/pyapi/search/stream",
                     thread_id=(thread_id or "")[:12])
            raise

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


# ============================================================
# Chat with Files (inline file attachments)
# ============================================================

def _match_plan(plan: str) -> str | None:
    """The configured plan a submitted plan name refers to, or None.

    Exact match first (case-insensitive), then a configured name contained
    in the submitted one, longest first: "First Justice Plan Yearly" and
    "Basic - Annual" get the monthly plan's per-chat limits.
    """
    from .settings import PLAN_UPLOAD_LIMITS
    key = " ".join(plan.casefold().split())
    for name in PLAN_UPLOAD_LIMITS:
        if name.casefold() == key:
            return name
    for name in sorted(PLAN_UPLOAD_LIMITS, key=len, reverse=True):
        if name.casefold() in key:
            return name
    return None


def _fmt_mb(n_bytes: int) -> str:
    """Bytes as MB for a user-facing message: "40 MB", "12.5 MB"."""
    mb = n_bytes / (1024 * 1024)
    return f"{mb:.0f} MB" if abs(mb - round(mb)) < 0.05 else f"{mb:.1f} MB"


def _plan_counts_upload(filename: str) -> bool:
    """Whether a file will be accepted at all, so it uses the plan's size
    budget. A file rejected for its type (.exe, legacy .doc) uses none."""
    from .file_processor import ALLOWED_EXTENSIONS
    ext = os.path.splitext(filename)[1].lower()
    return ext in ALLOWED_EXTENSIONS and ext != ".doc"


def _plan_size_detail(plan: str, uploads: list[tuple[str, int]],
                      max_bytes: int, existing_bytes: int) -> str:
    """Message for an upload that overruns the plan's size budget per chat."""
    total = sum(size for _, size in uploads)
    what = (f"{uploads[0][0]} is {_fmt_mb(total)}" if len(uploads) == 1
            else f"These documents are {_fmt_mb(total)} in total")
    return (f"{what}. Your plan ({plan}) allows up to {_fmt_mb(max_bytes)} of "
            f"documents per chat{_left_clause(_fmt_mb(max(0, max_bytes - existing_bytes)), existing_bytes)}.")


def _left_clause(left: str, already_used: int) -> str:
    """", and this chat has <left> left" — only when the chat has already used
    part of the budget. On a chat that has used nothing the remainder equals
    the limit just stated, and repeating it reads as noise (lawyer feedback,
    2026-10-09: "60 pages per chat, and this chat has 60 pages left")."""
    return f", and this chat has {left} left" if already_used > 0 else ""


def _pdf_page_count(path: str) -> int:
    """Page count for the per-plan limit. An unreadable PDF counts as 0 and is
    left to process_files, which reports the extraction error."""
    import fitz
    try:
        with fitz.open(path) as doc:
            return doc.page_count
    except Exception:
        return 0


# LibreOffice binary for DOCX -> PDF page counting. Installed on the servers
# by the deploy workflows (libreoffice-writer + Word-metric fonts).
_SOFFICE_CANDIDATES = (
    "soffice", "libreoffice",
    r"C:\Program Files\LibreOffice\program\soffice.exe",
)
_DOCX_CONVERT_TIMEOUT_S = 60
# A LibreOffice profile serves one conversion at a time. Starting on a fresh
# profile costs ~5 s, a warm one ~2 s, so each worker process keeps a small
# pool of warm profiles; a conversion waits for a free one.
_SOFFICE_PROFILE_POOL_SIZE = 2
_soffice_profiles = None
_soffice_profiles_lock = threading.Lock()


def _soffice_profile_pool():
    global _soffice_profiles
    with _soffice_profiles_lock:
        if _soffice_profiles is None:
            import queue
            import tempfile
            from pathlib import Path
            root = Path(tempfile.gettempdir(), "lawtech_lo_profiles")
            _soffice_profiles = queue.Queue()
            for i in range(_SOFFICE_PROFILE_POOL_SIZE):
                _soffice_profiles.put(root / f"{os.getpid()}_{i}")
        return _soffice_profiles


def _find_soffice() -> str | None:
    import shutil
    configured = os.getenv("LIBREOFFICE_PATH")
    for cand in ((configured,) if configured else ()) + _SOFFICE_CANDIDATES:
        found = shutil.which(cand) or (cand if os.path.isfile(cand) else None)
        if found:
            return found
    return None


def _docx_saved_page_count(path: str) -> int | None:
    """The page count Word stores in docProps/app.xml when it saves a file.
    Exact for files Word saved; missing in files written by other programs. Files made
    by python-docx carry its template's stale "1 page, 0 words" values, so a
    count saved next to <Words>0</Words> is ignored."""
    import re
    import zipfile
    try:
        with zipfile.ZipFile(path) as z:
            app = z.read("docProps/app.xml").decode("utf-8", "replace")
    except (KeyError, OSError, zipfile.BadZipFile):
        return None
    if re.search(r"<Words>0</Words>", app):
        return None
    m = re.search(r"<Pages>(\d+)</Pages>", app)
    return int(m.group(1)) if m and int(m.group(1)) > 0 else None


def _docx_page_count(path: str) -> int | None:
    """Pages of a .docx for the per-plan limit.

    A .docx stores no pages; they exist only once a word processor lays the
    text out. When Word saved the file it recorded its own page count, which
    is used as-is (exact, and no conversion). Otherwise the file is converted
    to PDF with LibreOffice (headless) and the PDF pages are counted: measured
    against Word on 11 documents, 10 matched exactly and one long petition
    with tables came out 27 against 25. Conversions borrow a warm profile from
    a per-process pool so concurrent uploads do not collide.

    Returns None when neither is available (the caller lets the file through
    and logs it), so a missing or broken converter never blocks Word uploads.
    """
    import subprocess
    import tempfile
    from pathlib import Path

    saved = _docx_saved_page_count(path)
    if saved is not None:
        return saved

    soffice = _find_soffice()
    if soffice:
        pool = _soffice_profile_pool()
        profile_dir = pool.get()
        with tempfile.TemporaryDirectory(prefix="docx_pages_") as out_dir:
            profile = profile_dir.as_uri()
            try:
                subprocess.run(
                    [soffice, "--headless", "--norestore",
                     f"-env:UserInstallation={profile}",
                     "--convert-to", "pdf", "--outdir", out_dir, path],
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                    timeout=_DOCX_CONVERT_TIMEOUT_S, check=False,
                )
                pdf = Path(out_dir, Path(path).stem + ".pdf")
                if pdf.is_file():
                    pages = _pdf_page_count(str(pdf))
                    if pages > 0:
                        return pages
                log.warning("DOCX page count: conversion produced no PDF",
                            file=os.path.basename(path))
            except (subprocess.TimeoutExpired, OSError) as e:
                log.warning("DOCX page count: conversion failed",
                            file=os.path.basename(path), error=str(e)[:120])
            finally:
                pool.put(profile_dir)
    else:
        log.warning("DOCX page count: LibreOffice not installed")
    return None


# fontconfig answers per Unicode block of 128 code points (one Indian script
# each); cached for the life of the worker.
_script_font_cache: dict[int, bool] = {}


def _fonts_cover(text: str) -> bool:
    """Whether the server's fonts have glyphs for every non-Latin script in
    `text`, so a LibreOffice PDF will not print empty boxes. The dev box had
    no font for any Indian script (2026-11-13). A host without fontconfig
    (Windows) is taken to have them."""
    import shutil
    import subprocess
    import unicodedata

    fc_list = shutil.which("fc-list")
    if not fc_list:
        return True
    samples: dict[int, str] = {}
    for ch in text:
        if ord(ch) >= 0x0590 and unicodedata.category(ch)[0] in "LM":
            samples.setdefault(ord(ch) >> 7, ch)
    for block, ch in samples.items():
        if block not in _script_font_cache:
            try:
                out = subprocess.run([fc_list, f":charset={ord(ch):04x}", "family"],
                                     capture_output=True, text=True, timeout=10).stdout
                _script_font_cache[block] = bool(out.strip())
            except (subprocess.TimeoutExpired, OSError):
                _script_font_cache[block] = False
        if not _script_font_cache[block]:
            return False
    return True


def _docx_to_pdf(data: bytes) -> bytes | None:
    """A .docx as PDF, converted by LibreOffice (headless) on a warm profile
    from the same pool as the page count, so the PDF lays out exactly as the
    Word file. None when LibreOffice is missing or the conversion fails; the
    caller then falls back."""
    import subprocess
    import tempfile
    from pathlib import Path

    soffice = _find_soffice()
    if not soffice:
        log.warning("DOCX to PDF: LibreOffice not installed")
        return None
    pool = _soffice_profile_pool()
    profile_dir = pool.get()
    try:
        with tempfile.TemporaryDirectory(prefix="docx_pdf_") as work:
            src = Path(work, "draft.docx")
            src.write_bytes(data)
            subprocess.run(
                [soffice, "--headless", "--norestore",
                 f"-env:UserInstallation={profile_dir.as_uri()}",
                 "--convert-to", "pdf", "--outdir", work, str(src)],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                timeout=_DOCX_CONVERT_TIMEOUT_S, check=False,
            )
            pdf = Path(work, "draft.pdf")
            if pdf.is_file() and pdf.stat().st_size > 0:
                return pdf.read_bytes()
            log.warning("DOCX to PDF: conversion produced no PDF")
    except (subprocess.TimeoutExpired, OSError) as e:
        log.warning("DOCX to PDF: conversion failed", error=str(e)[:120])
    finally:
        pool.put(profile_dir)
    return None


def _document_page_count(path: str, ext: str) -> int | None:
    """Pages for the per-plan page budget. PDF and Word count their pages
    (None when a Word count is unavailable); any other file counts as 1."""
    if ext == ".pdf":
        return _pdf_page_count(path)
    if ext == ".docx":
        return _docx_page_count(path)
    return 1


def safe_upload_name(original: str) -> str:
    """Sanitize an uploaded filename without dropping non-ASCII-named files.

    Werkzeug's ``secure_filename()`` strips ALL non-ASCII characters, so a file
    named entirely in Kannada / Hindi / Tamil / etc. collapses to ``''`` (then
    silently skipped) or to just ``'pdf'`` (extension lost -> "unsupported file
    type"). This keeps the real (ASCII) extension and falls back to a UUID stem
    when the name has no usable ASCII left, so the file is still processed.
    A non-ASCII / oversized extension is dropped so ``validate_upload`` can
    reject the file with a clear message rather than mis-routing it.
    """
    root, ext = os.path.splitext(original or "")
    ext = ext.lower()
    if not (ext and ext.isascii() and len(ext) <= 10):
        ext = ""
    stem = secure_filename(root) or f"document_{uuid.uuid4().hex[:8]}"
    return f"{stem}{ext}"


UPLOAD_FAILED_MESSAGE = (
    "We could not read the file(s) you attached, so we have not answered yet: "
    "an answer without your document would not be about your case. "
    "Please upload the file again and resend your question."
)


def _attachment_failure_message(
    rejected_files: list[dict] | None,
    processed_errors: list[dict] | None,
) -> str:
    """User-facing message for when every attachment this turn was unusable.

    ``rejected_files`` are gate-level rejections (bad type, oversized);
    ``processed_errors`` are files that reached ``process_files`` but failed
    (e.g. an unreadable .doc LibreOffice could not convert). Each entry is a
    ``{"name", "reason"}`` dict. De-duplicates so a file rejected twice is
    listed once. Kept pure so it is unit-testable without the SSE plumbing.
    """
    lines: list[str] = []
    seen: set[tuple[str, str]] = set()
    for item in list(rejected_files or []) + list(processed_errors or []):
        name = (item.get("name") or "attachment").strip()
        reason = (item.get("reason") or "could not be read").strip()
        key = (name, reason)
        if key in seen:
            continue
        seen.add(key)
        lines.append(f"• {name} — {reason}")
    body = "\n".join(lines)
    return (
        "I couldn't read the file(s) you attached, so I haven't drafted or "
        "answered anything from them:\n" + body +
        "\n\nPlease upload the file(s) in a supported format "
        "(PDF, DOCX, JPG, PNG, TXT, CSV, XLSX) and send your request again."
    )


async def _batch_has_saved_files(thread_id: str, batch_id: str) -> bool:
    """True when at least one file of this upload batch reached thread_files.

    A failed lookup counts as none saved: answering without the user's
    document is the outcome this guard exists to prevent.
    """
    try:
        records = await chat_store.load_thread_files(thread_id)
    except Exception as e:
        log.warning("Saved-file check failed after upload error", error=short_err(e))
        return False
    return any((r.get("batch_id") or "") == batch_id for r in records or [])


async def _chat_request_events(
    agent_graph,
    *,
    query: str,
    thread_id: str,
    is_first_turn: bool,
    file_tuples: list,
    page_counts: dict,
    rejected_files: list,
    force_ocr,
    preferred_language,
    integration_token,
    cite_appendix,
    regenerate_of,
    user_id,
    user_role: str | None = None,
    run_id: str | None = None,
    emit_thread_id: bool = True,
):
    """/pyapi/chat after its uploads were validated: file processing, then the
    shared pipeline, as SSE strings. The endpoint runs it inline; for
    background runs the runner (core/run_executor.py) runs it with the staged
    uploads, emit_thread_id=False (the front door already sent thread_id).
    Moved here verbatim from the endpoint's event generator on 2026-11-26.
    """
    from .file_processor import process_files
    # Process files before invoking the pipeline (they need to be staged
    # into ChromaDB + Gemini Files API, which is /chat-specific).
    file_context_dict = None
    _upload_failed = False
    # Did any attachment this turn yield usable content? Stays False when
    # every file was rejected at the gate or failed to process — the signal
    # the stop-and-warn guard below reads so a draft is never fabricated from
    # nothing.
    _any_usable_file = False
    _processed_file_errors: list[dict] = []
    # Start the per-request token tracker BEFORE process_files runs so
    # the Vision OCR calls inside file_processor.py accumulate under a
    # "FileProcessor" bucket. chat_runner.run_chat_pipeline reuses this
    # tracker via get_tracker() instead of overwriting it.
    from core.token_tracker import start_request as _start_token_tracking
    _start_token_tracking()
    # First, emit thread_id and file_processing events directly.
    if emit_thread_id:
        yield f"data: {json.dumps({'type': 'thread_id', 'data': thread_id})}\n\n"

    if rejected_files:
        _names = ", ".join(r["name"] for r in rejected_files)
        yield f"data: {json.dumps({'type': 'file_processing', 'message': f'{len(rejected_files)} file(s) could not be accepted: {_names}', 'rejected': rejected_files, 'files': []})}\n\n"

    if file_tuples:
        yield f"data: {json.dumps({'type': 'file_processing', 'message': 'Processing uploaded files...'})}\n\n"
        # Drain in-flight progress events from process_files while it runs.
        # Before 2026-06-23 the gateway awaited process_files directly,
        # so when a sub-task (Gemini upload / PDF extract / Chroma write)
        # stalled, the SSE channel went silent for the duration of the
        # stall — the user-visible symptom of the V2 file-processing
        # regression. The queue-drained pattern surfaces per-stage
        # events to the user as they happen.
        _fp_events: asyncio.Queue = asyncio.Queue()
        _FP_SENTINEL = object()

        # Gap #8: one UUID per multipart upload request. All files
        # in this request share the same batch_id, so memory node's
        # _restore_file_context can group them deterministically
        # (instead of the fragile ±10s created_at window that
        # merged double-clicks and split slow saves).
        _batch_id = uuid.uuid4().hex

        def _fp_writer(evt: dict) -> None:
            # Called from process_files; runs on the same event loop.
            # put_nowait is safe because the queue is unbounded.
            _fp_events.put_nowait(evt)

        async def _run_fp():
            try:
                return await process_files(
                    file_tuples, thread_id, writer=_fp_writer,
                    force_ocr=bool(force_ocr),
                    batch_id=_batch_id,
                    page_counts=page_counts,
                    # So page-by-page OCR stops inside the envelope below
                    # and reports what it could not read, instead of the
                    # whole upload being dropped at the timeout.
                    time_budget_s=_FILE_PROC_TOTAL_TIMEOUT,
                )
            finally:
                _fp_events.put_nowait(_FP_SENTINEL)

        # Wall-clock envelope on the whole file-processing phase.
        # Per-file inner timeouts (60–180s each) don't bound the
        # aggregate; 30 files hitting their ceiling serially can
        # blow past the outer 300s SSE envelope with no user
        # signal. 240s here leaves 60s for the graph phase.
        _FILE_PROC_TOTAL_TIMEOUT = 240.0
        _fp_task = asyncio.create_task(_run_fp())
        _fp_start = time.time()
        try:
            while True:
                elapsed = time.time() - _fp_start
                remaining_budget = _FILE_PROC_TOTAL_TIMEOUT - elapsed
                if remaining_budget <= 0:
                    raise asyncio.TimeoutError(
                        "File processing exceeded 240s envelope"
                    )
                evt = await asyncio.wait_for(
                    _fp_events.get(),
                    timeout=remaining_budget,
                )
                if evt is _FP_SENTINEL:
                    break
                yield f"data: {json.dumps(evt)}\n\n"
            fc = await _fp_task
            file_context_dict = fc.to_dict()
            _any_usable_file = any(pf.error is None for pf in fc.files)
            _processed_file_errors = [
                {"name": pf.original_name, "reason": pf.error}
                for pf in fc.files if pf.error
            ]
            # Final summary event (kept for frontend back-compat — the
            # 'all_files_done' stage event above carries the same data
            # but with stage='all_files_done').
            yield f"data: {json.dumps({'type': 'file_processing', 'message': fc.summary, 'files': fc.file_names})}\n\n"
            log.info("Files processed for chat",
                     summary=fc.summary, thread_id=thread_id[:12],
                     new_file_count=len(fc.file_names),
                     elapsed_s=round(time.time() - _fp_start, 1))
        except asyncio.TimeoutError:
            _upload_failed = True
            log.error("File processing exceeded total budget",
                      budget_s=_FILE_PROC_TOTAL_TIMEOUT,
                      elapsed_s=round(time.time() - _fp_start, 1),
                      file_count=len(file_tuples))
            yield f"data: {json.dumps({'type': 'file_processing', 'message': 'File processing took too long — proceeding with any files that finished; please retry with fewer/smaller files if the response is thin.', 'files': []})}\n\n"
            if not _fp_task.done():
                _fp_task.cancel()
                try:
                    await _fp_task
                except (asyncio.CancelledError, Exception):
                    pass
        except Exception as e:
            _upload_failed = True
            log.error("File processing failed", error=short_err(e))
            from core.redact import redact_brands
            _fp_msg = redact_brands(f"File processing failed: {short_err(e)}")
            yield f"data: {json.dumps({'type': 'file_processing', 'message': _fp_msg, 'files': []})}\n\n"
            # Make sure the background task is cleaned up.
            if not _fp_task.done():
                _fp_task.cancel()
                try:
                    await _fp_task
                except (asyncio.CancelledError, Exception):
                    pass

        # The memory node restores files of this upload that were
        # saved before the failure. With none saved, the pipeline
        # would answer as if nothing was attached (prod 2026-11-02,
        # thread 9e29f471: "case laws based on the attached FIR"
        # answered with no file on record; dev the same day: upload
        # failed on "the connection is closed"). Stop and say so.
        if _upload_failed and not await _batch_has_saved_files(thread_id, _batch_id):
            log.error("Upload failed with no file saved; not answering without it",
                      thread_id=thread_id[:12], file_count=len(file_tuples))
            from core.token_tracker import get_tracker as _get_tracker
            _tracker = _get_tracker()
            _done = {
                "type": "done",
                "agents_used": [],
                "token_usage": _tracker.to_dict() if _tracker else {},
                "thread_id": thread_id,
                "conversation_turn": 0,
                "query_rewritten": False,
                "effective_query": None,
                "upload_failed": True,
            }
            yield f"data: {json.dumps({'type': 'error', 'data': UPLOAD_FAILED_MESSAGE})}\n\n"
            yield f"data: {json.dumps(_done)}\n\n"
            return

    elif force_ocr:
        # "Use it anyway" with no new attachment — the common shape,
        # since the user is confirming an image they already sent.
        # process_files is never reached in this branch (it is gated
        # on `file_tuples`), so the deferred OCR is driven here.
        from core.file_processor import ocr_retry_unreadable_files
        yield f"data: {json.dumps({'type': 'file_processing', 'message': 'Reading the image you confirmed...'})}\n\n"
        _reocr_events: asyncio.Queue = asyncio.Queue()

        def _reocr_writer(evt: dict) -> None:
            _reocr_events.put_nowait(evt)

        try:
            _reocr_task = asyncio.create_task(
                ocr_retry_unreadable_files(thread_id, writer=_reocr_writer)
            )
            while not _reocr_task.done() or not _reocr_events.empty():
                try:
                    evt = await asyncio.wait_for(_reocr_events.get(), timeout=0.5)
                    yield f"data: {json.dumps(evt)}\n\n"
                except asyncio.TimeoutError:
                    continue
            collections = await _reocr_task
            if collections:
                # Surface the newly-readable text to THIS turn rather
                # than making the user ask again.
                file_context_dict = {
                    "chromadb_collections": collections,
                    "file_names": [],
                    "extracted_texts": [],
                    "summary": f"Read {len(collections)} previously-skipped image(s)",
                }
                _any_usable_file = True
        except Exception as e:
            log.error("OCR retry failed", error=short_err(e))

    # Attachments were sent this turn but nothing usable came through — every
    # file was rejected at the gate or failed to process. Do NOT run the
    # graph: a drafting request would otherwise fabricate a blank placeholder
    # (prod run 73ae700e, 2026-12-02 — a .doc was rejected and a boilerplate
    # complaint was drafted anyway). Mirror the upload-failed guard above:
    # name the files that failed and stop. A processing failure that still
    # saved some files sets _upload_failed (handled above) and leaves
    # _any_usable_file reflecting the saved file, so partial successes and
    # follow-up turns that reuse earlier files are unaffected.
    if ((rejected_files or file_tuples)
            and not _any_usable_file
            and not force_ocr
            and not _upload_failed):
        _msg = _attachment_failure_message(rejected_files, _processed_file_errors)
        log.info("All attachments unusable; not running graph",
                 thread_id=thread_id[:12],
                 rejected=len(rejected_files or []),
                 processed_errors=len(_processed_file_errors))
        from core.token_tracker import get_tracker as _get_tracker
        _tracker = _get_tracker()
        yield f"data: {json.dumps({'type': 'error', 'data': _msg})}\n\n"
        yield f"data: {json.dumps({'type': 'done', 'agents_used': [], 'token_usage': _tracker.to_dict() if _tracker else {}, 'thread_id': thread_id, 'conversation_turn': 0, 'query_rewritten': False, 'effective_query': None, 'upload_failed': True})}\n\n"
        return

    # Translate branch: when the turn asks to translate AND a document with
    # text came through this turn, run the map-reduce translator instead of the
    # agent graph (core/translate_runner.py). Deterministic detection, no model
    # call. Runs inline or as a background run (the runner calls this same
    # generator), and persists via chat_store so export/delivery are unchanged.
    # Falls through to the normal pipeline when no attached document has text.
    from core.translate_runner import (
        detect_translate_request, pick_document, translate_events,
    )
    _target_lang = detect_translate_request(query)
    if _target_lang and file_context_dict:
        _doc = pick_document(file_context_dict)
        if _doc is not None:
            log.info("Routing turn to document translation",
                     thread_id=thread_id[:12], target=_target_lang,
                     doc=_doc[0][:60])
            async for _tev in translate_events(
                query=query,
                thread_id=thread_id,
                doc_name=_doc[0],
                source_text=_doc[1],
                target_language=_target_lang,
                user_id=(user_id or "").strip() or None,
                run_id=run_id,
                preferred_language=preferred_language,
            ):
                yield _tev
            return

    # Delegate the rest (integration + agent graph + persistence) to the
    # shared pipeline. Note that the pipeline emits its own thread_id event,
    # which is deduplicated by the frontend (same thread_id value).
    from core.chat_runner import ChatRunnerInputs, run_chat_pipeline
    pipeline_inputs = ChatRunnerInputs(
        agent_graph=agent_graph,
        query=query,
        thread_id=thread_id,
        is_first_turn=is_first_turn,
        endpoint_name="/pyapi/chat",
        preferred_language=preferred_language,
        file_context=file_context_dict,
        integration_token=integration_token,
        cite_appendix=cite_appendix,
        regenerate_of=regenerate_of,
        user_id=(user_id or "").strip() or None,
        user_role=user_role,
        run_id=run_id,
        enable_cache=False,   # uploads / integration context make caching unsafe
        enable_quality_scoring=True,
        skip_thread_id_event=True,  # /chat already emitted before file processing
    )
    async for sse_chunk in run_chat_pipeline(
        pipeline_inputs,
        build_initial_state=_build_initial_state,
        followup_suggestions_fn=_generate_followup_suggestions,
        async_timeout_cm=_async_timeout,
        node_status_map=_NODE_STATUS,
    ):
        yield sse_chunk


@app.post("/pyapi/chat", dependencies=[Depends(require_user_key)])
@limiter.limit(_get_limit_for_request)
async def chat_with_files(
    request: Request,
    query: str = Form(...),
    globalThreadId: Optional[str] = Form(None),
    preferred_language: Optional[str] = Form(None),
    integration_token: Optional[str] = Form(None),
    cite_appendix: Optional[bool] = Form(None),
    regenerate_of: Optional[str] = Form(None),  # Sagar bug #5
    # The app's user id (2026-11-24): stored on the thread as its owner.
    user_id: Optional[str] = Form(None, max_length=128),
    user_role: Optional[str] = Form(None),  # see SearchRequest.user_role
    # "Use it anyway" — the user's override for the blur gate. When true,
    # newly-uploaded images skip the sharpness check, AND any image this
    # thread whose OCR output was withheld as unreadable is retried and
    # accepted as-is. See OCR_STATUS_UNREADABLE in core/file_processor.py.
    force_ocr: Optional[bool] = Form(None),
    # Subscription plan name, e.g. "First Justice Plan" or "Basic". When set,
    # every uploaded PDF must fit that plan's page limit (PLAN_UPLOAD_LIMITS).
    plan: Optional[str] = Form(None),
    # Background runs: Node history id of the answer a regenerate replaces
    # (see SearchRequest.parent_id). The mobile app sends `parent_history_id`.
    parent_id: Optional[str] = Form(None),
    parent_history_id: Optional[str] = Form(None),
    files: List[UploadFile] = File(default=[]),
):
    """Chat endpoint with inline file attachments (SSE streaming).

    Accepts multipart/form-data with query text and optional files.
    Processes files (PDF, images, DOCX, TXT, CSV, XLSX), then runs
    the full agent graph with file context injected into state.

    The optional ``plan`` field applies that plan's limits per chat thread
    from PLAN_UPLOAD_LIMITS: documents and pages (already uploaded + attached
    now). PDF and Word files count their pages, other files 1 page each.
    """
    from .file_processor import process_files, validate_upload
    from .settings import MAX_FILES_PER_REQUEST as MAX_FILES
    from .settings import PLAN_UPLOAD_LIMITS

    plan = (plan or "").strip()
    plan_limits = None
    if plan:
        _plan_name = _match_plan(plan)
        if _plan_name is None:
            # Every plan is accepted. Only the configured ones carry upload
            # limits; an unconfigured plan (yearly tiers, trials, ...) used to
            # get a 400 here and could not upload at all (report 2026-09-23).
            log.info("Plan has no upload limits configured; accepted without plan limits",
                     plan=plan[:60])
        else:
            plan = _plan_name
            plan_limits = PLAN_UPLOAD_LIMITS[plan]

    agent_graph = request.app.state.agent_graph
    thread_id = globalThreadId or str(uuid.uuid4())
    req_id = set_request_id(thread_id[:8])

    log.info("Chat with files request",
             query=query[:100], thread_id=thread_id,
             file_count=len(files) if files else 0)

    # Who is asking (core/user_auth.py; USER_AUTH_MODE=off keeps the payload
    # user_id as sent). A thread already generating answers 409 before any
    # upload is read.
    _ident = _request_identity(request, integration_token=integration_token,
                               payload_user_id=user_id)
    user_id = _ident.user_id or None
    # Decided once, before any upload is read. With no runner alive the
    # request is answered inline and the busy check is skipped (see
    # /pyapi/search).
    _background = (_run_api.background_runs_enabled()
                   and await _run_api.runner_available_counted())
    if _background and globalThreadId:
        _busy = await _run_api.conflict_response(thread_id, endpoint="/pyapi/chat")
        if _busy is not None:
            return _busy

    # Validate query
    if not query or len(query) > 200000:
        raise HTTPException(status_code=400, detail="Query must be 1-200000 characters")

    # Validate and save files to temp dir
    file_tuples: list[tuple[str, str, int]] = []
    page_counts: dict[str, int] = {}                 # temp path -> pages (plan budget)
    upload_pages: list[tuple[str, int]] = []         # (original name, pages) this request
    temp_paths: list[str] = []
    rejected_files: list[dict] = []   # surfaced to the client as a file_processing event

    if files:
        if len(files) > MAX_FILES:
            raise HTTPException(
                status_code=400,
                detail=f"Maximum {MAX_FILES} files allowed",
            )

        # Documents and pages per chat thread for the plan: those already
        # uploaded to this thread plus the ones attached now. The document
        # count, and a page budget that is already used up, are checked
        # before any body is read; the pages of the new files are added
        # after they are read (below). A new thread (no globalThreadId) has
        # used nothing yet.
        _existing_pages = 0
        if plan_limits is not None:
            _new_docs = sum(1 for f in files if f.filename)
            _existing_docs = 0
            if _new_docs and globalThreadId:
                _existing_docs, _existing_pages = await chat_store.get_thread_upload_usage(thread_id)
            _max_docs = plan_limits["max_docs_per_session"]
            if _existing_docs + _new_docs > _max_docs:
                if _existing_docs >= _max_docs:
                    _detail = (f"Your plan ({plan}) allows up to {_max_docs} documents "
                               f"per chat, and this chat already has {_existing_docs}. "
                               "Start a new chat to upload more documents.")
                else:
                    _detail = (f"Your plan ({plan}) allows up to {_max_docs} documents "
                               f"per chat. This chat has {_existing_docs}, so you can "
                               f"attach up to {_max_docs - _existing_docs} more.")
                raise HTTPException(status_code=403, detail=_detail)
            _max_pages = plan_limits["max_pages_per_session"]
            if _new_docs and _existing_pages >= _max_pages:
                raise HTTPException(
                    status_code=403,
                    detail=f"Your plan ({plan}) allows up to {_max_pages} pages per "
                           f"chat, and this chat has already used {_existing_pages}. "
                           "Start a new chat to upload more documents.",
                )

        # Size budget per chat thread for the plan, the same shape as the
        # page budget: the bytes already uploaded to this thread plus the
        # files attached now must fit `max_mb_per_session`, and one document
        # may use all of it. A budget that is already used up, and one the
        # declared sizes overrun, are rejected before any body is read; the
        # read loop below enforces it again on the bytes actually received.
        _plan_max_bytes = None
        _existing_bytes = 0
        if plan_limits is not None and plan_limits.get("max_mb_per_session") and _new_docs:
            _plan_max_bytes = int(plan_limits["max_mb_per_session"]) * 1024 * 1024
            if globalThreadId:
                _existing_bytes = await chat_store.get_thread_upload_bytes(thread_id)
            if _existing_bytes >= _plan_max_bytes:
                raise HTTPException(
                    status_code=403,
                    detail=f"Your plan ({plan}) allows up to {_fmt_mb(_plan_max_bytes)} "
                           f"of documents per chat, and this chat has already used "
                           f"{_fmt_mb(_existing_bytes)}. Start a new chat to upload "
                           "more documents.",
                )
            _declared = [(f.filename, getattr(f, "size", None)) for f in files
                         if f.filename and _plan_counts_upload(f.filename)]
            if _declared and all(sz is not None for _, sz in _declared):
                if _existing_bytes + sum(sz for _, sz in _declared) > _plan_max_bytes:
                    raise HTTPException(
                        status_code=403,
                        detail=_plan_size_detail(plan, _declared, _plan_max_bytes,
                                                 _existing_bytes),
                    )
        _plan_new_bytes = 0   # bytes accepted from this request so far

        # Per-file size cap (in bytes) used by the pre-read + chunked-read
        # checks below. Duplicated from validate_upload so we reject BEFORE
        # any body allocation. validate_upload still runs after as a
        # belt-and-suspenders re-check.
        from core.settings import MAX_FILE_SIZE_MB as _MAX_FILE_SIZE_MB
        from core.file_processor import ALLOWED_EXTENSIONS as _ALLOWED_EXTENSIONS
        _size_cap_bytes = _MAX_FILE_SIZE_MB * 1024 * 1024
        _read_chunk = 4 * 1024 * 1024   # 4 MB chunks bound peak allocation

        for f in files:
            if not f.filename or f.filename == "":
                continue

            original_name = f.filename
            filename = safe_upload_name(original_name)

            # Gap #2 defence 1 — cheap extension check BEFORE any body read.
            # Rejects .exe / .zip / other non-whitelisted uploads without
            # allocating a single byte of Python memory.
            _ext = os.path.splitext(filename)[1].lower()
            if _ext not in _ALLOWED_EXTENSIONS:
                log.warning("File rejected pre-read (extension)",
                            file=original_name, sanitized=filename, ext=_ext)
                rejected_files.append({
                    "name": original_name,
                    "reason": f"Unsupported file type: {_ext}. Allowed: "
                              f"{', '.join(sorted(_ALLOWED_EXTENSIONS))}",
                })
                continue

            # Gap #2 defence 2 — Content-Length pre-check when the client
            # supplied one (FastAPI populates UploadFile.size from the
            # multipart Content-Length header). Rejects declared-oversized
            # uploads without reading a single byte.
            _declared_size = getattr(f, "size", None)
            if _declared_size is not None and _declared_size > _size_cap_bytes:
                _declared_mb = _declared_size / (1024 * 1024)
                log.warning("File rejected pre-read (Content-Length)",
                            file=original_name, sanitized=filename,
                            declared_mb=round(_declared_mb, 1),
                            cap_mb=_MAX_FILE_SIZE_MB)
                rejected_files.append({
                    "name": original_name,
                    "reason": f"File too large ({_declared_mb:.1f} MB). "
                              f"Max: {_MAX_FILE_SIZE_MB} MB",
                })
                continue

            # Gap #2 defence 3 — chunked read with early-terminate cap.
            # Bounds peak memory to `_read_chunk` (4 MB) + already-written
            # bytes up to `_size_cap_bytes`. Catches clients that omit or
            # lie about Content-Length. Previous code did
            # `content = await f.read()` (no size arg) which loaded the
            # entire body into a single bytes object — 30 × 1 GB uploads
            # would OOM the worker before any validation could run.
            suffix = os.path.splitext(filename)[1]
            tmp = tempfile.NamedTemporaryFile(delete=False, suffix=suffix)
            tmp_path = tmp.name
            total_bytes = 0
            exceeded_cap = False
            exceeded_plan = False
            try:
                try:
                    f.file.seek(0)
                except (AttributeError, ValueError):
                    pass  # some UploadFile impls don't support pre-read seek
                while True:
                    chunk = await f.read(_read_chunk)
                    if not chunk:
                        break
                    total_bytes += len(chunk)
                    if total_bytes > _size_cap_bytes:
                        exceeded_cap = True
                        break
                    if (_plan_max_bytes is not None and
                            _existing_bytes + _plan_new_bytes + total_bytes > _plan_max_bytes):
                        exceeded_plan = True
                        break
                    tmp.write(chunk)
            finally:
                tmp.close()

            if exceeded_plan:
                # The declared sizes were missing or understated. Nothing from
                # this request is kept: the plan budget covers the request as
                # a whole, the same as the page budget.
                for _p in temp_paths + [tmp_path]:
                    try:
                        os.unlink(_p)
                    except OSError:
                        pass
                log.warning("Upload rejected mid-read (plan size budget)",
                            file=original_name, plan=plan,
                            existing_mb=round(_existing_bytes / (1024 * 1024), 1),
                            cap_mb=plan_limits["max_mb_per_session"])
                _left = _fmt_mb(max(0, _plan_max_bytes - _existing_bytes))
                raise HTTPException(
                    status_code=403,
                    detail=f"These documents are larger than your plan allows. Your plan "
                           f"({plan}) allows up to {_fmt_mb(_plan_max_bytes)} of documents "
                           f"per chat{_left_clause(_left, _existing_bytes)}.",
                )

            if exceeded_cap:
                # Clean up the partial temp file, do NOT append to file_tuples.
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass
                log.warning("File rejected mid-read (cap exceeded)",
                            file=original_name, sanitized=filename,
                            partial_mb=round(total_bytes / (1024 * 1024), 1),
                            cap_mb=_MAX_FILE_SIZE_MB)
                rejected_files.append({
                    "name": original_name,
                    "reason": f"File exceeded {_MAX_FILE_SIZE_MB} MB cap "
                              "during upload (Content-Length may have been "
                              "missing or inaccurate)",
                })
                continue

            temp_paths.append(tmp_path)

            # Belt-and-suspenders: validate_upload re-checks extension + size.
            # Should always pass at this point since the pre-read checks
            # above are strictly stronger, but keep for defence-in-depth
            # in case validate_upload gains new checks (magic-byte sniff,
            # per-format min-size, etc.) that don't have a pre-read
            # equivalent yet.
            err = validate_upload(filename, total_bytes)
            if err:
                log.warning("File rejected in chat (post-read validator)",
                            file=original_name, sanitized=filename, reason=err)
                rejected_files.append({"name": original_name, "reason": err})
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass
                temp_paths.remove(tmp_path)
                continue

            if plan_limits is not None:
                _pages = await asyncio.to_thread(_document_page_count, tmp_path, _ext)
                if _pages is None:
                    if _ext == ".docx":
                        log.warning("Page count unknown for Word file; counted as 1 page",
                                    file=original_name, plan=plan)
                    _pages = 1
                page_counts[tmp_path] = _pages
                upload_pages.append((original_name, _pages))

            _plan_new_bytes += total_bytes
            file_tuples.append((tmp_path, filename, total_bytes))

        # Page budget: pages already used in this chat plus the new files.
        if plan_limits is not None and upload_pages:
            _new_pages = sum(p for _, p in upload_pages)
            _max_pages = plan_limits["max_pages_per_session"]
            if _existing_pages + _new_pages > _max_pages:
                for _p in temp_paths:
                    try:
                        os.unlink(_p)
                    except OSError:
                        pass
                _left = _max_pages - _existing_pages
                _what = (f"{upload_pages[0][0]} has {_new_pages} pages"
                         if len(upload_pages) == 1
                         else f"These documents have {_new_pages} pages in total")
                raise HTTPException(
                    status_code=403,
                    detail=f"{_what}. Your plan ({plan}) allows up to {_max_pages} "
                           f"pages per chat{_left_clause(f'{_left} pages', _existing_pages)}.",
                )

    # Background run: the runner does the work below; this request only
    # streams it, so closing the app no longer stops the answer.
    if _background:
        return await _run_api.start_run(
            endpoint="/pyapi/chat",
            thread_id=thread_id,
            is_first_turn=not globalThreadId,
            ident=_ident,
            request_fields={
                "query": query,
                "preferred_language": preferred_language,
                "cite_appendix": cite_appendix,
                "regenerate_of": regenerate_of,
                "force_ocr": bool(force_ocr),
                "rejected_files": rejected_files,
                "parent_id": ((parent_id or "").strip() or (parent_history_id or "").strip())[:32]
                             or None,
                "user_role": user_role,
            },
            integration_token=integration_token,
            uploads=(file_tuples, page_counts, temp_paths),
        )

    async def event_generator():
        try:
            async for _chunk in _chat_request_events(
                agent_graph,
                query=query,
                thread_id=thread_id,
                is_first_turn=not globalThreadId,
                file_tuples=file_tuples,
                page_counts=page_counts,
                rejected_files=rejected_files,
                force_ocr=force_ocr,
                preferred_language=preferred_language,
                integration_token=integration_token,
                cite_appendix=cite_appendix,
                regenerate_of=regenerate_of,
                user_id=user_id,
                user_role=user_role,
            ):
                yield _chunk
        except (asyncio.CancelledError, GeneratorExit):
            # Client closed the SSE connection mid-stream. Log so prod incidents
            # are debuggable; re-raise so Starlette completes the cancellation.
            log.info("SSE client disconnected mid-stream",
                     endpoint="/pyapi/chat",
                     thread_id=(thread_id or "")[:12])
            raise
        finally:
            # Cleanup temp files unconditionally — runs even on disconnect so
            # we don't leak upload temp files when the user closes the tab.
            for tp in temp_paths:
                try:
                    if os.path.exists(tp):
                        os.remove(tp)
                except Exception as e:
                    log.warning("Temp file cleanup failed",
                                path=tp, error=str(e)[:200])

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


# ============================================================
# Integration Polling (post-OAuth confirmation + extraction)
# ============================================================


@app.get("/pyapi/integration/poll", dependencies=[Depends(require_user_key)])
async def integration_poll(
    provider: str,
    url: str,
    token: str,
):
    """Called by frontend after OAuth popup closes.

    Checks if the user is now connected, and if so, extracts content.
    Returns JSON (not SSE).
    """
    from core.integration_service import IntegrationClient

    if provider not in ("google", "notion"):
        raise HTTPException(status_code=400, detail="Unsupported provider")

    client = IntegrationClient()
    status = await client.check_provider_status(provider, token)
    connected = client.is_connected(provider, status)

    if not connected:
        return {
            "connected": False,
            "provider": provider,
            "message": f"{provider.title()} is not connected. Please try again.",
        }

    user_display = client.get_user_display(provider, status)
    result = await client.extract_content(provider, url, token)
    if not result:
        return {
            "connected": True,
            "extracted": False,
            "provider": provider,
            "user": user_display,
            "message": f"Connected as {user_display}, but failed to extract content.",
        }

    return {
        "connected": True,
        "extracted": True,
        "provider": provider,
        "user": user_display,
        "title": result.title,
        "content": result.content,
        "word_count": len(result.content.split()),
        "metadata": result.metadata,
    }


# /pyapi/continue_draft was removed 2026-06-28 as part of the Drafting
# Simplification (see docs/drafting_simplification_plan.md). The route was
# unused in production and the simplified single-pass drafting pipeline
# does not produce per-section failures that need retrying.

# Legacy /pyapi/mainqa removed — use /pyapi/chat (SSE streaming with file attachments)


# ============================================================
# Delete VectorDB Route
# ============================================================

# Legacy endpoints removed 2026-08-02 (P2 dead-code sweep):
#   - /pyapi/upload_async + /pyapi/job_status (file uploads handled inline by /pyapi/chat)
#   - /pyapi/delete_vectordb/{unique_string} (superseded by DELETE /pyapi/thread/{tid}/files)


# ============================================================
# Thread File Management
# ============================================================

@app.get("/pyapi/thread/{thread_id}/files", dependencies=[Depends(require_user_key)])
@limiter.limit(_get_limit_for_request)
async def list_thread_files(thread_id: str, request: Request):
    """List all files for a thread with their current status (including OCR status).

    Clients can poll this endpoint to check background OCR completion.
    """
    safe_tid = secure_filename(thread_id)
    if not safe_tid:
        raise HTTPException(status_code=400, detail="Invalid thread_id")
    records = await chat_store.load_thread_files(safe_tid)
    return {"thread_id": safe_tid, "file_count": len(records), "files": records}


@app.delete("/pyapi/thread/{thread_id}/files", dependencies=[Depends(require_user_key)])
@limiter.limit(_get_limit_for_request)
async def delete_thread_files(thread_id: str, request: Request):
    """Delete all files for a thread: local storage, Gemini URIs, ChromaDB, SQLite records."""
    from core.gemini_files import delete_gemini_file

    safe_tid = secure_filename(thread_id)
    if not safe_tid:
        raise HTTPException(status_code=400, detail="Invalid thread_id")

    records = await chat_store.delete_thread_files(safe_tid)
    if not records:
        raise HTTPException(status_code=404, detail=f"No files found for thread {safe_tid}")

    deleted = {"gemini_files": 0, "chromadb_collections": 0, "local_dir_removed": False, "db_records": len(records)}

    # Delete Gemini files
    for rec in records:
        gname = rec.get("gemini_name", "")
        if gname:
            try:
                await asyncio.to_thread(delete_gemini_file, gname)
                deleted["gemini_files"] += 1
            except Exception as e:
                log.warning("Gemini file deletion failed", name=gname, error=str(e))

    # Delete ChromaDB collections (server-mode + legacy disk cleanup)
    from .clients import get_chroma_client
    _chroma_client = get_chroma_client()
    for rec in records:
        coll = rec.get("chromadb_collection", "")
        if not coll:
            continue
        deleted_any = False
        try:
            _chroma_client.delete_collection(name=coll)
            deleted_any = True
        except Exception as e:
            log.debug("Chroma server has no collection",
                      collection=coll, error=str(e))
        # Legacy persist dir (pre-server-mode collections)
        persist_dir = os.path.join(CHROMA_STORE_ROOT, coll)
        if os.path.exists(persist_dir):
            try:
                shutil.rmtree(persist_dir)
                deleted_any = True
            except Exception as e:
                log.warning("ChromaDB persist dir deletion failed",
                            collection=coll, error=str(e))
        if deleted_any:
            deleted["chromadb_collections"] += 1

    # Delete local upload directory
    upload_dir = os.path.join(UPLOADS_ROOT, safe_tid)
    if os.path.exists(upload_dir):
        try:
            shutil.rmtree(upload_dir)
            deleted["local_dir_removed"] = True
        except Exception as e:
            log.warning("Upload dir deletion failed", dir=upload_dir, error=str(e))

    log.info("Thread files deleted", thread_id=safe_tid[:12], **deleted)
    return {"message": f"Deleted files for thread {safe_tid}", "details": deleted}


# ============================================================
# Health Check
# ============================================================

@app.api_route("/pyapi/health", methods=["GET", "HEAD"])
async def health(request: Request):
    """Deep health check — verifies ES, API keys, memory, disk, SQLite.

    Returns HTTP 200 for healthy/degraded, HTTP 503 for unhealthy.
    Designed to work with UptimeRobot: a 503 triggers an alert.
    """
    from datetime import datetime, timezone
    from .settings import ELASTICSEARCH_URL, CHAT_HISTORY_DB_PATH
    from .clients import get_es_client

    checks: dict[str, dict] = {}
    overall = "healthy"  # healthy | degraded | unhealthy

    # Probes share one budget. Event-loop scheduling delays under load can
    # starve a sub-second timeout even when the upstream is healthy, so the
    # probe must outlast plausible event-loop hiccups, not just upstream RTT.
    probe_timeout_s = float(os.getenv("HEALTH_PROBE_TIMEOUT_S", "10.0"))

    # --- 1. Elasticsearch ---
    try:
        t0 = time.time()
        es = get_es_client(max_retries=1, timeout=int(probe_timeout_s))
        reachable = await asyncio.wait_for(
            asyncio.to_thread(es.ping), timeout=probe_timeout_s
        )
        latency_ms = round((time.time() - t0) * 1000)
        if reachable:
            checks["elasticsearch"] = {"status": "ok", "latency_ms": latency_ms}
        else:
            checks["elasticsearch"] = {"status": "error", "detail": "ping returned False"}
            overall = "unhealthy"
    except Exception as e:
        # Include type name — asyncio.TimeoutError stringifies to "", which
        # would otherwise leave `detail` empty and undiagnosable.
        checks["elasticsearch"] = {"status": "error", "detail": f"{type(e).__name__}: {e}"[:200]}
        overall = "unhealthy"

    # --- 2. OpenAI API key ---
    from .settings import OPENAI_API_KEY
    if OPENAI_API_KEY:
        checks["openai_key"] = {"status": "ok"}
    else:
        checks["openai_key"] = {"status": "error", "detail": "OPENAI_API_KEY not set"}
        overall = "unhealthy"

    # --- 3. Google API key ---
    from .settings import GOOGLE_API_KEY
    if GOOGLE_API_KEY:
        checks["google_key"] = {"status": "ok"}
    else:
        checks["google_key"] = {"status": "error", "detail": "GOOGLE_API_KEY not set"}
        overall = "unhealthy"

    # --- 4. Memory (RAM) ---
    try:
        vm = psutil.virtual_memory()
        used_pct = vm.percent
        available_gb = round(vm.available / (1024 ** 3), 1)
        if used_pct >= 95:
            mem_status = "critical"
            if overall == "healthy":
                overall = "degraded"
        elif used_pct >= 85:
            mem_status = "warn"
            if overall == "healthy":
                overall = "degraded"
        else:
            mem_status = "ok"
        checks["memory"] = {
            "status": mem_status,
            "used_pct": round(used_pct, 1),
            "available_gb": available_gb,
        }
    except Exception as e:
        checks["memory"] = {"status": "unknown", "detail": str(e)[:80]}

    # --- 5. Disk space ---
    try:
        disk = shutil.disk_usage("/")
        used_pct = round(disk.used / disk.total * 100, 1)
        free_gb = round(disk.free / (1024 ** 3), 1)
        if used_pct >= 95:
            disk_status = "critical"
            if overall == "healthy":
                overall = "degraded"
        elif used_pct >= 80:
            disk_status = "warn"
            if overall == "healthy":
                overall = "degraded"
        else:
            disk_status = "ok"
        checks["disk"] = {
            "status": disk_status,
            "used_pct": used_pct,
            "free_gb": free_gb,
        }
    except Exception as e:
        checks["disk"] = {"status": "unknown", "detail": str(e)[:80]}

    # --- 6. Chat store (PostgreSQL or SQLite) ---
    try:
        from .settings import POSTGRES_URL as _pg_url
        t0 = time.time()
        if _pg_url:
            # Probe via the same sync pool used by _PostgresChatHistoryStore
            def _pg_probe():
                from .chat_store import chat_store as _cs
                pool = _cs._get_pool()
                with pool.connection() as conn:
                    conn.execute("SELECT 1")
            await asyncio.wait_for(asyncio.to_thread(_pg_probe), timeout=probe_timeout_s)
            latency_ms = round((time.time() - t0) * 1000)
            checks["chat_store"] = {"status": "ok", "backend": "postgresql", "latency_ms": latency_ms}
        else:
            import sqlite3
            db_path = CHAT_HISTORY_DB_PATH
            def _sqlite_probe():
                conn = sqlite3.connect(db_path, timeout=2.0)
                conn.execute("SELECT 1")
                conn.close()
            await asyncio.wait_for(asyncio.to_thread(_sqlite_probe), timeout=probe_timeout_s)
            latency_ms = round((time.time() - t0) * 1000)
            checks["chat_store"] = {"status": "ok", "backend": "sqlite", "latency_ms": latency_ms}
    except Exception as e:
        checks["chat_store"] = {"status": "error", "detail": f"{type(e).__name__}: {e}"[:200]}
        if overall == "healthy":
            overall = "degraded"

    # --- 7. Checkpointer (PostgreSQL or in-memory) ---
    try:
        graph = request.app.state.agent_graph
        cp = graph.checkpointer
        cp_type = type(cp).__name__
        if "Postgres" in cp_type:
            # Quick pool probe
            t0 = time.time()
            async with _pg_pool.connection() as conn:
                await conn.execute("SELECT 1")
            latency_ms = round((time.time() - t0) * 1000)
            checks["checkpointer"] = {"status": "ok", "type": "postgresql", "latency_ms": latency_ms}
        else:
            checks["checkpointer"] = {"status": "warn", "type": "in_memory",
                                       "detail": "state lost on restart — set POSTGRES_URL"}
            if overall == "healthy":
                overall = "degraded"
    except Exception as e:
        checks["checkpointer"] = {"status": "unknown", "detail": str(e)[:80]}

    # --- 8. Response cache ---
    checks["response_cache"] = response_cache.stats

    # --- 9. Case workspace (feature-flagged; "off" when CASE_WORKSPACE_ENABLED is unset) ---
    from .case_health import case_workspace_check
    checks["case_workspace"] = await case_workspace_check(probe_timeout_s)
    if checks["case_workspace"]["status"] in ("error", "warn") and overall == "healthy":
        overall = "degraded"

    uptime_seconds = int(time.time() - _APP_START_TIME)
    body = {
        "status": overall,
        "version": "2.0.0",
        "uptime_seconds": uptime_seconds,
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "checks": checks,
    }

    status_code = 503 if overall == "unhealthy" else 200
    from fastapi.responses import JSONResponse
    return JSONResponse(content=body, status_code=status_code)


# /pyapi/health/detailed removed 2026-08-02 (P2 dead-code sweep) —
# had no callers in frontend / tests / workflows, and its two Bug #1
# tripwires (str(e).splitlines()[0]) were the last residual crash sites
# in this file. Live-ping health checks now happen inline via a
# post-deploy smoke workflow instead of a persistent admin endpoint.


@app.get("/pyapi/health/verifier_stats")
async def health_verifier_stats():
    """Live snapshot of verifier-unavailability counters.

    Added 2026-09-09 alongside the self_refine fail-closed cutover. The
    process-local counter in ``core.self_refine._verifier_failure_counters``
    increments every time the critic (or any future verifier layer) had
    to ship a response behind ``x_audit_status="unverified"`` because it
    could not run — transport error, parse failure, timeout, rate limit,
    circuit-open.

    Payload shape::

        {
          "total": 3,
          "by_agent_reason": [
             {"agent": "self_refine", "reason": "timeout",         "count": 2},
             {"agent": "self_refine", "reason": "flash_circuit_open","count": 1}
          ]
        }

    Empty when everything is healthy. Ops greps for ``total > 0``.
    Resets on process restart (in-memory counter, no persistence — the
    goal is trend visibility, not durable metrics).
    """
    from .self_refine import get_verifier_stats
    return get_verifier_stats()


# ============================================================
# Prometheus Metrics Endpoint
# ============================================================

@app.get("/pyapi/metrics", dependencies=[Depends(require_admin_key)])
async def prometheus_metrics():
    """Expose Prometheus metrics in text format.

    When PROMETHEUS_MULTIPROC_DIR is set (gunicorn multi-worker prod), this
    aggregates counters and gauges across every live worker process by
    reading the shared multiproc files. Otherwise it returns the in-process
    REGISTRY (dev / single-worker).

    Scraped by Prometheus every 15 seconds.
    """
    from prometheus_client import generate_latest, CONTENT_TYPE_LATEST, CollectorRegistry
    from fastapi.responses import Response

    multiproc_dir = os.environ.get("PROMETHEUS_MULTIPROC_DIR", "").strip()
    if multiproc_dir:
        from prometheus_client import multiprocess
        registry = CollectorRegistry()
        multiprocess.MultiProcessCollector(registry)
        content = generate_latest(registry)
    else:
        content = generate_latest()

    # Background-run queue sizes live in the database, not in any one process.
    if _run_api.background_runs_enabled():
        content += (await _run_api.prometheus_lines()).encode()

    return Response(content=content, media_type=CONTENT_TYPE_LATEST)


# Admin endpoints /pyapi/admin/fallback_logs, /pyapi/admin/fallback_stats,
# /pyapi/admin/quality_stats removed 2026-08-02 (P2 dead-code sweep) —
# had no callers in frontend / tests / workflows for months. Fallback
# telemetry now surfaces via the `lawtech_fallback_total{agent, tier}`
# Prometheus metric; quality stats via `lawtech_quality_*` gauges.
#
# `/pyapi/admin/usage_stats` is retained (referenced by tests).


@app.post("/pyapi/admin/expire-threads", dependencies=[Depends(require_admin_key)])
async def admin_expire_threads(days: int = 30):
    """Prune threads (and their messages) unused for `days` days.

    Protects chat_history from unbounded growth on long-running
    deployments. Idempotent — a same-day retry is a no-op if the first
    run cleaned everything.

    Args:
        days: Retention window (default 30, capped [7, 365]).
    """
    try:
        days = max(7, min(int(days), 365))
        result = await chat_store.expire_old_threads(days=days)
        log.info("Threads expired", **result)
        return result
    except Exception as e:
        log.error("Failed to expire old threads", error=short_err(e))
        raise HTTPException(status_code=500, detail="Failed to expire old threads")


@app.get("/pyapi/admin/usage_stats", dependencies=[Depends(require_admin_key)])
async def admin_usage_stats(days: int = 7):
    """Per-request usage stats: tokens, cost, latency, agent distribution.

    Args:
        days: Number of days to look back (default: 7, capped at 365
              to avoid unbounded history loads).
    """
    try:
        # Cap at 365 days — the audit flagged an unbounded `days` param
        # as a latent DoS risk against chat_store.get_usage_stats which
        # otherwise loads the entire history into memory.
        days = max(1, min(days, 365))
        return await chat_store.get_usage_stats(days=days)
    except Exception as e:
        log.error("Failed to fetch usage stats", error=short_err(e))
        raise HTTPException(status_code=500, detail="Failed to fetch usage stats")


# ============================================================
# Background runs: status, reattach, active run (core/run_api.py)
# ============================================================

def _run_access_identity(request: Request):
    """Identity for the run endpoints (no body): Bearer token, else the
    `user_id` query parameter while USER_AUTH_MODE is not 'required'."""
    return _request_identity(request, payload_user_id=request.query_params.get("user_id"))


def _is_admin(request: Request) -> bool:
    key = request.headers.get("X-API-Key") or ""
    return bool(_ADMIN_API_KEY) and key == _ADMIN_API_KEY


@app.get("/pyapi/runs/{run_id}", dependencies=[Depends(require_user_key)])
@limiter.limit(_get_limit_for_request)
async def get_run_status(run_id: str, request: Request):
    """Status of a background run: queued, running, done, failed, cancelled."""
    run = await _run_api.owned_run(run_id, _run_access_identity(request), admin=_is_admin(request))
    return run.public()


@app.get("/pyapi/runs/{run_id}/stream", dependencies=[Depends(require_user_key)])
@limiter.limit(_get_limit_for_request)
async def stream_run(run_id: str, request: Request, after: int = 0):
    """Reattach to a run: replays its stored events with seq > `after`, then
    streams new ones live until it finishes. Each event carries its `seq`;
    reconnect with the last one seen and nothing is sent twice."""
    run = await _run_api.owned_run(run_id, _run_access_identity(request), admin=_is_admin(request))
    return _run_api.sse_response(_run_api.tail_run(run, after=max(0, after)))


@app.get("/pyapi/threads/{thread_id}/active-run", dependencies=[Depends(require_user_key)])
@limiter.limit(_get_limit_for_request)
async def thread_active_run(thread_id: str, request: Request):
    """The thread's run in progress, else its latest run; 404 when it has none."""
    run = await _run_api.thread_run(thread_id, _run_access_identity(request),
                                    admin=_is_admin(request))
    return {"run_id": run.run_id, "status": run.status, "last_seq": run.last_seq,
            "thread_id": run.thread_id}


@app.post("/pyapi/runs/{run_id}/cancel", dependencies=[Depends(require_user_key)])
@limiter.limit(_get_limit_for_request)
async def cancel_run(run_id: str, request: Request):
    """Stop a run now. The thread is free for the next question at once; the
    partial text is kept on the run, no turn is saved. 409 if it had finished."""
    return await _run_api.cancel_run(run_id, _run_access_identity(request),
                                     admin=_is_admin(request))


@app.get("/pyapi/health/runs")
async def health_runs():
    """Runner liveness and queue sizes (no user data)."""
    return await _run_api.health()


@app.post("/pyapi/admin/runs/outbox/{outbox_id}/retry", dependencies=[Depends(require_admin_key)])
async def admin_outbox_retry(outbox_id: int):
    """Put an undeliverable run-complete message back in the queue now."""
    from .run_store import get_run_store
    if not await get_run_store().aio.retry_outbox(outbox_id):
        raise HTTPException(status_code=404, detail="Outbox message not found")
    return {"outbox_id": outbox_id, "status": "pending"}


@app.get("/pyapi/threads", dependencies=[Depends(require_user_key)])
async def list_threads(limit: int = 50, offset: int = 0):
    """List recent chat sessions for the sidebar history."""
    try:
        threads = await chat_store.list_threads(limit=min(limit, 100), offset=offset)
        return {"status": "ok", "threads": threads}
    except Exception as e:
        log.error("Failed to list threads", error=str(e))
        raise HTTPException(status_code=500, detail="Failed to list threads")


@app.get("/pyapi/threads/{thread_id}/messages", dependencies=[Depends(require_user_key)])
async def get_thread_messages(thread_id: str, limit: int = 50):
    """Load all messages for a specific thread (for session restore)."""
    try:
        messages = await chat_store.load_thread_messages(thread_id, limit=min(limit, 100))
        if not messages:
            raise HTTPException(status_code=404, detail="Thread not found or empty")
        return {"status": "ok", "thread_id": thread_id, "messages": messages}
    except HTTPException:
        raise
    except Exception as e:
        log.error("Failed to load thread messages", error=str(e), thread_id=thread_id[:12])
        raise HTTPException(status_code=500, detail="Failed to load thread messages")


# --- Export Endpoint ---

class ExportRequest(BaseModel):
    thread_id: Optional[str] = None
    turn_number: Optional[int] = None
    raw_text: Optional[str] = None
    # A draft in block format (core/draft_blocks.Artifact, see
    # docs/draft_panel_frontend_contract.md). Takes precedence over the
    # other sources; docx keeps the real layout, and pdf is that Word file
    # converted by LibreOffice (Markdown renderer if it is missing).
    artifact: Optional[dict] = None
    # A stored draft by id (latest version unless `version` is given).
    artifact_id: Optional[str] = None
    version: Optional[int] = None
    title: Optional[str] = None
    format: str = Field(default="docx", pattern=r"^(docx|pdf)$")


def _export_artifact(raw: dict, fmt: str, title: Optional[str]):
    """Download for a block-format draft. Word is built from the blocks so
    centring, right-aligned party labels and hanging numbers survive. PDF is
    that same Word file converted by LibreOffice, so the two downloads look
    alike. Without LibreOffice, or without a server font for the draft's
    script, it falls back to the Markdown renderer (PyMuPDF's own Noto fonts
    cover the Indian scripts).

    Blocking (the conversion takes a few seconds): call it in a thread."""
    from pydantic import ValidationError
    from .artifact_edit import renumber
    from .draft_blocks import Artifact, to_markdown
    from .draft_fields import RESPONSE_ONLY_KEYS
    try:
        raw = {k: v for k, v in raw.items() if k not in RESPONSE_ONLY_KEYS}
        artifact = renumber(Artifact.model_validate(raw))
    except ValidationError as e:
        return _error_response(400, "validation_error",
                               f"Invalid artifact: {e.error_count()} error(s), first: "
                               f"{e.errors()[0].get('msg', '')[:120]}")
    # The panel keeps the lawyer's notes on screen; the filed copy has none.
    from .lawyer_notes import strip_from_artifact
    artifact = strip_from_artifact(artifact)
    from .draft_docx import artifact_to_docx, docx_filename
    pdf = None
    if fmt == "docx":
        buf, filename = artifact_to_docx(artifact), docx_filename(artifact)
        media_type = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
    elif _fonts_cover(to_markdown(artifact)):
        pdf = _docx_to_pdf(artifact_to_docx(artifact).getvalue())
    else:
        log.info("Draft PDF: no server font for this script; Markdown renderer used",
                 language=artifact.language)
    if pdf is not None:
        buf, media_type = io.BytesIO(pdf), "application/pdf"
        filename = docx_filename(artifact).removesuffix(".docx") + ".pdf"
    elif fmt != "docx":
        from .export import export_document
        buf, filename, media_type = export_document(
            title=title or artifact.title, md_text=to_markdown(artifact), fmt=fmt)
    return StreamingResponse(
        buf, media_type=media_type,
        headers={"Content-Disposition": f'attachment; filename="{filename}"'})


@app.post("/pyapi/export", dependencies=[Depends(require_user_key)])
@limiter.limit(_get_limit_for_request)
async def export_document_endpoint(data: ExportRequest, request: Request):
    """Export an AI response as a downloadable Word (.docx) or PDF file.

    Provide either:
    - thread_id + turn_number: loads saved response from chat history
    - raw_text: exports the provided markdown text directly
    """
    from .export import export_document
    from .chat_store import chat_store

    try:
        md_text = None
        title = data.title
        sources = None
        created_at = None
        is_draft = False

        if data.artifact is not None:
            return await asyncio.to_thread(_export_artifact, data.artifact, data.format, data.title)
        if data.artifact_id:
            from .artifact_store import artifact_store
            stored = await artifact_store.get(data.artifact_id, data.version)
            if stored is None:
                return _error_response(404, "not_found", "Draft not found")
            return await asyncio.to_thread(_export_artifact, stored.model_dump(),
                                           data.format, data.title)

        if data.raw_text:
            md_text = data.raw_text
            title = title or "Lawttorney Export"
        elif data.thread_id and data.turn_number:
            msg = await chat_store.load_single_turn(data.thread_id, data.turn_number)
            if not msg:
                return _error_response(404, "not_found", "Message not found")
            md_text = msg["ai_response"]
            title = title or msg.get("user_query", "Lawttorney Export")[:100]
            created_at = msg.get("created_at")
            is_draft = msg.get("primary_artifact_kind") == "draft"
        else:
            return _error_response(
                400,
                "validation_error",
                "Provide either raw_text or thread_id + turn_number",
            )

        if not md_text or not md_text.strip():
            return _error_response(400, "validation_error", "No content to export")

        # Notes for the lawyer (what was taken out, what to check) stay on
        # screen and are left out of the file. See core/lawyer_notes.py.
        from .lawyer_notes import has_draft_note, strip_from_markdown
        md_text = strip_from_markdown(md_text, is_draft=is_draft or has_draft_note(md_text))
        if not md_text.strip():
            return _error_response(400, "validation_error", "No content to export")

        buf, filename, media_type = export_document(
            title=title,
            md_text=md_text,
            fmt=data.format,
            sources=sources,
            created_at=created_at,
        )

        return StreamingResponse(
            buf,
            media_type=media_type,
            headers={"Content-Disposition": f'attachment; filename="{filename}"'},
        )

    except Exception as e:
        log.error("Export failed", error=short_err(e), exc_info=True)
        return _error_response(500, "export_error", f"Export failed: {short_err(e)}")


# --- Draft artifact endpoints (the draft side panel) ---------------------------
# Contract: docs/draft_panel_frontend_contract.md. A draft is stored as
# versions of a block artifact (core/artifact_store.py); nothing here changes
# a version in place.

class ArtifactSaveRequest(BaseModel):
    base_version: int = Field(..., ge=1)
    sections: list[dict] = Field(..., min_length=1, max_length=60)


class ArtifactRestoreRequest(BaseModel):
    version: int = Field(..., ge=1)


class ArtifactFillRequest(BaseModel):
    base_version: int = Field(..., ge=1)
    # Blanks filled from the form: field key (or label) -> value.
    values: dict[str, Union[str, int, float]] = Field(..., min_length=1, max_length=300)


class ArtifactEditTarget(BaseModel):
    section_id: Optional[str] = None
    selected_text: Optional[str] = Field(None, max_length=8000)


class ArtifactEditRequest(BaseModel):
    artifact_id: str = Field(..., min_length=4, max_length=64)
    base_version: int = Field(..., ge=1)
    instruction: str = Field(..., min_length=1, max_length=4000)
    target: Optional[ArtifactEditTarget] = None


def _stale(latest: int) -> JSONResponse:
    return JSONResponse(status_code=409, content={
        "error": "stale_version", "latest_version": latest,
        "message": "The draft changed since this version. Load the latest and try again."})


@app.get("/pyapi/artifact/{artifact_id}", dependencies=[Depends(require_user_key)])
async def get_artifact(artifact_id: str, version: Optional[int] = None):
    """The latest version of a draft artifact, or a specific one, with the
    blanks as form fields (`fields`, `blanks`; core/draft_fields.py) next to
    the draft's own keys."""
    from .artifact_store import artifact_store
    try:
        art = await artifact_store.get(artifact_id, version)
    except Exception as e:
        log.error("Artifact load failed", error=short_err(e))
        return _error_response(500, "artifact_error", "Failed to load the draft")
    if art is None:
        return _error_response(404, "not_found", "Draft not found")
    from .draft_fields import fields_payload
    return JSONResponse({**art.model_dump(), **fields_payload(art)})


@app.get("/pyapi/artifact/{artifact_id}/versions", dependencies=[Depends(require_user_key)])
async def list_artifact_versions(artifact_id: str):
    """Version history: [{version, source, change_summary, created_at}]."""
    from .artifact_store import artifact_store
    try:
        versions = await artifact_store.versions(artifact_id)
    except Exception as e:
        log.error("Artifact versions failed", error=short_err(e))
        return _error_response(500, "artifact_error", "Failed to load versions")
    if not versions:
        return _error_response(404, "not_found", "Draft not found")
    return JSONResponse({"artifact_id": artifact_id, "versions": versions})


@app.put("/pyapi/artifact/{artifact_id}", dependencies=[Depends(require_user_key)])
@limiter.limit(_get_limit_for_request)
async def save_artifact(artifact_id: str, data: ArtifactSaveRequest, request: Request):
    """Save what the advocate typed in the panel as a new version.

    Send the changed sections, complete. The response carries the sections as
    saved (paragraph numbers are re-assigned), which the panel should render,
    and the blanks still to fill (`fields`, `blanks`).
    """
    from .artifact_edit import EditError, apply_user_sections, changed_sections
    from .artifact_store import SOURCE_USER, StaleVersion, artifact_store
    from .draft_fields import fields_payload
    try:
        current = await artifact_store.get(artifact_id)
        if current is None:
            return _error_response(404, "not_found", "Draft not found")
        if data.base_version != current.version:
            return _stale(current.version)
        new = apply_user_sections(current, data.sections)
        changed = changed_sections(current, new)
        if not changed:
            return JSONResponse({"artifact_id": artifact_id, "version": current.version,
                                 "sections": [], "unchanged": True})
        thread_id = await artifact_store.thread_of(artifact_id) or ""
        new = await artifact_store.save(
            new, thread_id=thread_id, source=SOURCE_USER,
            change_summary="Edited by hand: " + ", ".join(s.heading for s in changed[:3]),
            base_version=data.base_version)
        return JSONResponse({"artifact_id": artifact_id, "version": new.version,
                             "sections": [s.model_dump() for s in changed],
                             **fields_payload(new)})
    except StaleVersion as e:
        return _stale(e.latest)
    except EditError as e:
        return _error_response(400, "validation_error", str(e))
    except Exception as e:
        log.error("Artifact save failed", error=short_err(e), exc_info=True)
        return _error_response(500, "artifact_error", "Failed to save the draft")


@app.post("/pyapi/artifact/{artifact_id}/fill", dependencies=[Depends(require_user_key)])
@limiter.limit(_get_limit_for_request)
async def fill_artifact_blanks(artifact_id: str, data: ArtifactFillRequest, request: Request):
    """Fill blanks from the form as a new version (core/draft_fields.py).

    Each value fills every blank with that key. The response is the whole
    draft as saved, as GET returns it, plus `filled` and `unknown` (keys that
    match no blank in this draft).
    """
    from .artifact_store import SOURCE_USER, StaleVersion, artifact_store
    from .draft_fields import fields, fields_payload, fill
    try:
        current = await artifact_store.get(artifact_id)
        if current is None:
            return _error_response(404, "not_found", "Draft not found")
        if data.base_version != current.version:
            return _stale(current.version)
        new, filled, unknown = fill(current, data.values)
        if not filled:
            return JSONResponse({**current.model_dump(), **fields_payload(current),
                                 "filled": [], "unknown": unknown, "unchanged": True})
        labels = {f["key"]: f["label"] for f in fields(current)}
        names = [labels.get(k, k) for k in filled]
        thread_id = await artifact_store.thread_of(artifact_id) or ""
        new = await artifact_store.save(
            new, thread_id=thread_id, source=SOURCE_USER,
            change_summary="Filled blanks: " + ", ".join(names[:3]) + ("…" if len(names) > 3 else ""),
            base_version=data.base_version)
        return JSONResponse({**new.model_dump(), **fields_payload(new),
                             "filled": filled, "unknown": unknown})
    except StaleVersion as e:
        return _stale(e.latest)
    except Exception as e:
        log.error("Artifact fill failed", error=short_err(e), exc_info=True)
        return _error_response(500, "artifact_error", "Failed to fill the blanks")


@app.post("/pyapi/artifact/{artifact_id}/restore", dependencies=[Depends(require_user_key)])
@limiter.limit(_get_limit_for_request)
async def restore_artifact(artifact_id: str, data: ArtifactRestoreRequest, request: Request):
    """Bring an earlier version back as a NEW version, so history is kept."""
    from .artifact_store import SOURCE_RESTORE, artifact_store
    try:
        old = await artifact_store.get(artifact_id, data.version)
        if old is None:
            return _error_response(404, "not_found", "Version not found")
        thread_id = await artifact_store.thread_of(artifact_id) or ""
        new = await artifact_store.save(old, thread_id=thread_id, source=SOURCE_RESTORE,
                                        change_summary=f"Restored version {data.version}")
        from .draft_fields import fields_payload
        return JSONResponse({**new.model_dump(), **fields_payload(new)})
    except Exception as e:
        log.error("Artifact restore failed", error=short_err(e), exc_info=True)
        return _error_response(500, "artifact_error", "Failed to restore the version")


@app.post("/pyapi/artifact/edit", dependencies=[Depends(require_user_key)])
@limiter.limit(_get_limit_for_request)
async def edit_artifact(data: ArtifactEditRequest, request: Request):
    """Ask the assistant to change part of a draft (SSE).

    With `target.section_id` only that section is rewritten. Without it the
    instruction is routed to the sections it touches. Events: `status`, then
    `artifact_patch` (changed sections, complete) and `done`; or
    `artifact_edit_declined` when the instruction needs the whole draft
    redone (send it as a normal chat message instead) or is not an edit.
    """
    from .artifact_edit import EditError, apply_instruction, route_instruction
    from .artifact_store import SOURCE_ASSISTANT, StaleVersion, artifact_store
    from .chat_runner import _sse
    from .draft_fields import fields_payload

    try:
        current = await artifact_store.get(data.artifact_id)
    except Exception as e:
        log.error("Artifact load failed", error=short_err(e))
        return _error_response(500, "artifact_error", "Failed to load the draft")
    if current is None:
        return _error_response(404, "not_found", "Draft not found")
    if data.base_version != current.version:
        return _stale(current.version)
    target = data.target or ArtifactEditTarget()
    if target.section_id and target.section_id not in [s.id for s in current.sections]:
        return _error_response(400, "validation_error", f"Unknown section id: {target.section_id}")

    async def events():
        try:
            if target.section_id:
                section_ids = [target.section_id]
            else:
                yield _sse({"type": "status", "agent": "drafting",
                            "message": "Finding the part to change..."})
                route = await route_instruction(current, data.instruction)
                if route["scope"] != "sections":
                    yield _sse({"type": "artifact_edit_declined", "scope": route["scope"],
                                "reason": route["reason"]})
                    yield _sse({"type": "done"})
                    return
                section_ids = route["section_ids"]
            yield _sse({"type": "status", "agent": "drafting",
                        "message": "Updating the draft...", "section_ids": section_ids})
            new, changed = await apply_instruction(
                current, section_ids, data.instruction,
                selected_text=target.selected_text or "")
            edited = [s for s in changed if s.id in section_ids]
            summary = "Updated " + ", ".join(s.heading for s in edited[:3])
            thread_id = await artifact_store.thread_of(data.artifact_id) or ""
            new = await artifact_store.save(
                new, thread_id=thread_id, source=SOURCE_ASSISTANT,
                change_summary=f"{summary}: {data.instruction.strip()[:160]}",
                base_version=data.base_version)
            yield _sse({"type": "artifact_patch", "artifact_id": new.artifact_id,
                        "base_version": data.base_version, "version": new.version,
                        "summary": summary, "edited_section_ids": [s.id for s in edited],
                        "sections": [s.model_dump() for s in changed],
                        **fields_payload(new)})
            yield _sse({"type": "done", "version": new.version})
        except StaleVersion as e:
            yield _sse({"type": "error", "error": "stale_version", "latest_version": e.latest,
                        "data": "The draft changed while it was being edited. Load the latest and try again."})
        except EditError as e:
            yield _sse({"type": "error", "error": "edit_failed", "data": str(e)})
        except Exception as e:
            log.error("Artifact edit failed", error=short_err(e), exc_info=True)
            from core.redact import redact_brands
            yield _sse({"type": "error", "error": "edit_failed", "data": redact_brands(short_err(e))})

    return StreamingResponse(events(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


# --- Save Turn Endpoint (for persisting compliance reports, revised drafts) ---

class SaveTurnRequest(BaseModel):
    thread_id: str
    user_query: str
    ai_response: str
    user_id: Optional[str] = Field(None, max_length=128)


@app.post("/pyapi/save-turn", dependencies=[Depends(require_user_key)])
@limiter.limit(_get_limit_for_request)
async def save_turn_endpoint(data: SaveTurnRequest, request: Request):
    """Save a special turn to chat history (compliance reports, revised drafts)."""
    from .chat_store import chat_store

    try:
        turn = await chat_store.save_turn(
            data.thread_id, data.user_query, data.ai_response,
            user_id=(data.user_id or "").strip(),
        )
        return JSONResponse({"turn_number": turn})
    except Exception as e:
        log.error("Save turn failed", error=short_err(e), exc_info=True)
        return _error_response(500, "save_error", f"Failed to save: {short_err(e)}")


# --- Fix Draft Endpoint ---

class FixDraftRequest(BaseModel):
    original_draft: str
    compliance_report: str
    format: str = Field(default="md", pattern=r"^(docx|pdf|md)$")


@app.post("/pyapi/fix-draft", dependencies=[Depends(require_user_key)])
@limiter.limit(_get_limit_for_request)
async def fix_draft_endpoint(data: FixDraftRequest, request: Request):
    """Revise a legal draft based on compliance report findings.

    Takes the original draft + compliance report, fixes all critical issues,
    addresses warnings, and returns a revised draft with [REVISED] markers
    and a revision summary table.
    """
    from .fix_draft import fix_draft
    from .export import export_document

    try:
        if not data.original_draft.strip():
            return _error_response(400, "validation_error", "No original draft provided")
        if not data.compliance_report.strip():
            return _error_response(400, "validation_error", "No compliance report provided")

        revised = await fix_draft(data.original_draft, data.compliance_report)

        if data.format == "md":
            buf = io.BytesIO(revised.encode("utf-8"))
            return StreamingResponse(
                buf,
                media_type="text/markdown; charset=utf-8",
                headers={"Content-Disposition": 'attachment; filename="revised_draft.md"'},
            )

        buf, filename, media_type = export_document(
            title="Revised Draft (Compliance Issues Fixed)",
            md_text=revised,
            fmt=data.format,
        )

        return StreamingResponse(
            buf,
            media_type=media_type,
            headers={"Content-Disposition": f'attachment; filename="{filename}"'},
        )

    except Exception as e:
        log.error("Fix draft failed", error=short_err(e), exc_info=True)
        return _error_response(500, "fix_draft_error", f"Draft revision failed: {short_err(e)}")


# --- Compliance Check Endpoint ---

class ComplianceRequest(BaseModel):
    thread_id: Optional[str] = None
    turn_number: Optional[int] = None
    text: Optional[str] = None
    doc_type: Optional[str] = None
    format: str = Field(default="md", pattern=r"^(docx|pdf|md)$")


@app.post("/pyapi/compliance-check", dependencies=[Depends(require_user_key)])
@limiter.limit(_get_limit_for_request)
async def compliance_check_endpoint(data: ComplianceRequest, request: Request):
    """Run compliance check on a legal document.

    Flags missing clauses, procedural errors, incorrect statutes,
    jurisdictional issues, and format deficiencies.
    Returns a structured compliance report.
    """
    from .compliance import check_compliance
    from .export import export_document
    from .chat_store import chat_store

    try:
        text = data.text or ""

        if data.thread_id and data.turn_number and not text:
            msg = await chat_store.load_single_turn(data.thread_id, data.turn_number)
            if not msg:
                return _error_response(404, "not_found", "Message not found")
            text = msg["ai_response"]

        if not text.strip():
            return _error_response(400, "validation_error", "No text to check")

        report = await check_compliance(text, data.doc_type or "")

        if data.format == "md":
            buf = io.BytesIO(report.encode("utf-8"))
            return StreamingResponse(
                buf,
                media_type="text/markdown; charset=utf-8",
                headers={"Content-Disposition": 'attachment; filename="compliance_report.md"'},
            )

        buf, filename, media_type = export_document(
            title="Compliance Check Report",
            md_text=report,
            fmt=data.format,
        )

        return StreamingResponse(
            buf,
            media_type=media_type,
            headers={"Content-Disposition": f'attachment; filename="{filename}"'},
        )

    except Exception as e:
        log.error("Compliance check failed", error=short_err(e), exc_info=True)
        return _error_response(500, "compliance_error", f"Compliance check failed: {short_err(e)}")


# --- Statute Referencing Endpoint ---

class StatuteRefRequest(BaseModel):
    thread_id: Optional[str] = None
    turn_number: Optional[int] = None
    text: Optional[str] = None
    format: str = Field(default="md", pattern=r"^(docx|pdf|md)$")


@app.post("/pyapi/statute-refs", dependencies=[Depends(require_user_key)])
@limiter.limit(_get_limit_for_request)
async def add_statute_refs_endpoint(data: StatuteRefRequest, request: Request):
    """Add automatic Indian statute references to legal text.

    Scans each clause and inserts applicable Act name + Section number.
    Returns enhanced text as .md, .docx, or .pdf.
    """
    from .statute_refs import add_statute_references
    from .export import export_document
    from .chat_store import chat_store

    try:
        text = data.text or ""

        if data.thread_id and data.turn_number and not text:
            msg = await chat_store.load_single_turn(data.thread_id, data.turn_number)
            if not msg:
                return _error_response(404, "not_found", "Message not found")
            text = msg["ai_response"]

        if not text.strip():
            return _error_response(400, "validation_error", "No text to enhance")

        enhanced = await add_statute_references(text)

        if data.format == "md":
            buf = io.BytesIO(enhanced.encode("utf-8"))
            return StreamingResponse(
                buf,
                media_type="text/markdown; charset=utf-8",
                headers={"Content-Disposition": 'attachment; filename="enhanced_with_statutes.md"'},
            )

        buf, filename, media_type = export_document(
            title="Legal Document (Statute References Added)",
            md_text=enhanced,
            fmt=data.format,
        )

        return StreamingResponse(
            buf,
            media_type=media_type,
            headers={"Content-Disposition": f'attachment; filename="{filename}"'},
        )

    except Exception as e:
        log.error("Statute referencing failed", error=short_err(e), exc_info=True)
        return _error_response(500, "statute_ref_error", f"Statute referencing failed: {short_err(e)}")


# --- Table of Authorities Endpoint ---

class TOARequest(BaseModel):
    thread_id: Optional[str] = None
    turn_number: Optional[int] = None
    query: Optional[str] = None
    response_text: Optional[str] = None
    sources: Optional[list[dict]] = None
    format: str = Field(default="docx", pattern=r"^(docx|pdf|md)$")


@app.post("/pyapi/toa", dependencies=[Depends(require_user_key)])
@limiter.limit(_get_limit_for_request)
async def generate_toa_endpoint(data: TOARequest, request: Request):
    """Generate a Table of Authorities from an AI response.

    Extracts all legal citations (cases, statutes, constitutional provisions)
    and returns a formatted document.
    """
    from .toa import generate_toa
    from .export import export_document
    from .chat_store import chat_store

    try:
        query = data.query or ""
        response_text = data.response_text or ""
        sources = data.sources or []

        if data.thread_id and data.turn_number and not response_text:
            msg = await chat_store.load_single_turn(data.thread_id, data.turn_number)
            if not msg:
                return _error_response(404, "not_found", "Message not found")
            response_text = msg["ai_response"]
            query = query or msg.get("user_query", "")

        if not response_text.strip():
            return _error_response(400, "validation_error", "No content for TOA extraction")

        toa_md = await generate_toa(
            query=query,
            response_text=response_text,
            sources=sources,
        )

        if data.format == "md":
            buf = io.BytesIO(toa_md.encode("utf-8"))
            return StreamingResponse(
                buf,
                media_type="text/markdown; charset=utf-8",
                headers={"Content-Disposition": 'attachment; filename="table_of_authorities.md"'},
            )

        buf, filename, media_type = export_document(
            title="Table of Authorities",
            md_text=toa_md,
            fmt=data.format,
            sources=sources,
        )

        return StreamingResponse(
            buf,
            media_type=media_type,
            headers={"Content-Disposition": f'attachment; filename="{filename}"'},
        )

    except Exception as e:
        log.error("TOA generation failed", error=short_err(e), exc_info=True)
        return _error_response(500, "toa_error", f"TOA generation failed: {short_err(e)}")


# --- Research Memo Endpoint ---

class MemoRequest(BaseModel):
    thread_id: Optional[str] = None
    turn_number: Optional[int] = None
    query: Optional[str] = None
    response_text: Optional[str] = None
    sources: Optional[list[dict]] = None
    agents_used: Optional[list[str]] = None
    format: str = Field(default="docx", pattern=r"^(docx|pdf|md)$")


@app.post("/pyapi/memo", dependencies=[Depends(require_user_key)])
@limiter.limit(_get_limit_for_request)
async def generate_research_memo(data: MemoRequest, request: Request):
    """Generate a structured legal research memorandum from an AI response.

    Restructures the AI response into a formal legal memo with:
    Issue, Brief Answer, Discussion, Sources, Conclusion.

    Accepts either thread_id+turn_number (load from history) or direct text.
    Returns downloadable .docx, .pdf, or .md file.
    """
    from .memo import generate_memo
    from .export import export_document
    from .chat_store import chat_store

    try:
        query = data.query or ""
        response_text = data.response_text or ""
        sources = data.sources or []
        agents_used = data.agents_used or []

        # Load from history if thread_id provided
        if data.thread_id and data.turn_number and not response_text:
            msg = await chat_store.load_single_turn(data.thread_id, data.turn_number)
            if not msg:
                return _error_response(404, "not_found", "Message not found")
            response_text = msg["ai_response"]
            query = query or msg.get("user_query", "")

        if not response_text.strip():
            return _error_response(400, "validation_error", "No response content for memo")

        # Generate the memo markdown using LLM
        memo_md = await generate_memo(
            query=query,
            response_text=response_text,
            sources=sources,
            agents_used=agents_used,
        )

        if data.format == "md":
            # Return raw markdown
            buf = io.BytesIO(memo_md.encode("utf-8"))
            return StreamingResponse(
                buf,
                media_type="text/markdown; charset=utf-8",
                headers={"Content-Disposition": 'attachment; filename="research_memo.md"'},
            )

        # Export as docx/pdf
        buf, filename, media_type = export_document(
            title="Legal Research Memorandum",
            md_text=memo_md,
            fmt=data.format,
            sources=sources,
        )

        return StreamingResponse(
            buf,
            media_type=media_type,
            headers={"Content-Disposition": f'attachment; filename="{filename}"'},
        )

    except Exception as e:
        log.error("Memo generation failed", error=short_err(e), exc_info=True)
        return _error_response(500, "memo_error", f"Memo generation failed: {short_err(e)}")


@app.post("/pyapi/feedback", dependencies=[Depends(require_user_key)])
async def submit_feedback(data: FeedbackRequest, request: Request):
    """Submit thumbs-up/down feedback for a specific response."""
    try:
        await chat_store.save_feedback(
            data.thread_id,
            data.turn_number,
            data.rating,
            data.comment or "",
        )
        return {"status": "ok", "message": "Feedback recorded"}
    except Exception as e:
        log.error("Failed to save feedback", error=str(e))
        raise HTTPException(status_code=500, detail="Failed to save feedback")


@app.post("/pyapi/lawyers/recommend", response_model=RecommendResponse,
          dependencies=[Depends(require_user_key)])
@limiter.limit(_get_limit_for_request)
async def recommend_lawyers(data: RecommendRequest, request: Request):
    """Lawyers for a case type and the pin code of the case, nearest first."""
    try:
        return recommend(data)
    except DirectoryUnavailable:
        raise HTTPException(status_code=503, detail="The lawyer list is not connected yet.")


# --- Entrypoint ---

if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host=HOST, port=PORT)

# --- Case workspace (feature-flagged; docs/case_workspace_foundation.md) ---
# Mounted only when CASE_WORKSPACE_ENABLED=1 so that, with the flag off, every
# /pyapi/cases path is a plain 404. The router takes the gateway's limiter so
# case routes share the same per-key rate limit as the rest of the API.
from .settings import CASE_WORKSPACE_ENABLED as _CASE_WORKSPACE_ENABLED  # noqa: E402

if _CASE_WORKSPACE_ENABLED:
    from .case_routes import build_case_router  # noqa: E402
    app.include_router(build_case_router(limiter=limiter, limit_value=_get_limit_for_request))
    log.info("Case workspace router mounted", prefix="/pyapi/cases")
    # The client's side of an upload link: public, so it has its own switch and
    # its own limits (per address and per link, never per X-API-Key).
    from .settings import CASE_CLIENT_UPLOAD_ENABLED as _CASE_CLIENT_UPLOAD_ENABLED  # noqa: E402
    if _CASE_CLIENT_UPLOAD_ENABLED:
        from .case_client_upload import build_client_upload_router  # noqa: E402
        app.include_router(build_client_upload_router(limiter=limiter))
        log.info("Client upload router mounted", prefix="/pyapi/case-upload")

