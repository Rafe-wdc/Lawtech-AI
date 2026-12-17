"""Centralized configuration for the multi-agent system."""

import os
from pathlib import Path
from dotenv import load_dotenv

load_dotenv()

# Project root (Lawtech-AI/)
_PROJECT_ROOT = Path(__file__).resolve().parent.parent


class _MaskedStr(str):
    """String subclass that masks its value in repr/str to prevent key leakage in tracebacks."""
    def __repr__(self):
        if len(self) <= 8:
            return "'***'"
        return f"'{self[:4]}...{self[-4:]}'"

    def __str__(self):
        # Return actual value when used as a string (API calls need the real key)
        return super().__str__()


# --- API Keys ---
_openai_key = os.getenv("OPENAI_API_KEY")
_google_key = os.getenv("GOOGLE_API_KEY")

_missing = [k for k, v in {
    "OPENAI_API_KEY": _openai_key,
    "GOOGLE_API_KEY": _google_key,
}.items() if not v]
if _missing:
    raise ValueError(f"Missing required env vars: {', '.join(_missing)}")

OPENAI_API_KEY = _MaskedStr(_openai_key)
GOOGLE_API_KEY = _MaskedStr(_google_key)

# --- Agent Timeouts (seconds) ---
TIMEOUT_WEB_SEARCH_SEC: float = 60.0       # Gemini + Google Search grounding (was 120)
TIMEOUT_METADATA_SEC: float = 20.0         # GPT-4o metadata extraction
TIMEOUT_ES_PARALLEL_SEC: float = 22.0      # Parallel ES search (per-agent)
TIMEOUT_CHROMADB_SEC: float = 90.0         # ChromaDB retrieval + PDF Q&A
TIMEOUT_NEARBY_SECTIONS_SEC: float = 5.0   # Newacts nearby-section lookup

# --- Gemini model tiers (2026-09-04 upgrade: 2.5 series -> 3.x) ---
#
# Single source of truth for which Gemini model backs each tier. Every
# factory in core/clients.py reads these, so a model swap or rollback is an
# env change, not a code change. Previously each factory hardcoded its own
# model string and the MODELS dict below had drifted out of sync with them.
#
# Tier -> model rationale (measured 2026-09-04, see MODEL_UPGRADE_PLAN.md §3):
#   flash_lite  gemini-3.5-flash-lite  routing/classification. 14/15 vs 12/15
#                                      for 2.5-flash-lite at identical latency.
#   flash       gemini-3.8-flash       intent extraction, fan-out planner,
#                                      and other flash-tier tasks that are NOT
#                                      user-facing answer generation. Note
#                                      3.8 is both NEWER and CHEAPER than
#                                      3.5-flash ($0.75/$3.75 vs $1.50/$9.00).
#   generation  anthropic:claude-sonnet-5  User-facing response generation
#                                      AND drafting. Claude Sonnet 5 at
#                                      $2/$10 per 1M tokens. Override with
#                                      GENERATION_MODEL env var. Falls back
#                                      to flash tier if unset.
#
# NO PRO TIER (removed 2026-09-07). Every stage that used it has been measured
# onto Flash and none regressed:
#   drafting   CLAUDE.md invariant #2 — 2.5 Pro broke the "USE THE EXACT
#              HEADING TEXT GIVEN" rule MORE often than Flash Lite
#   OCR        equal accuracy, faster (5.4s vs 8.1s), production incident data
#   pdf_chat   73k-char doc: Flash 14.2s/$0.0666 vs Pro 16.3s/$0.0693, same
#              needle found and same hallucination refused
# The published numbers agree: gemini-3.8-flash beats gemini-3.1-pro-preview on
# aggregate (51.0 vs 43.4) and reasoning (46.9 vs 45.1), costs 3.3-4x less, and
# its training data is 14 months newer (Mar 2026 vs Jan 2025) — which matters
# for Indian legal work. There is no GA gemini-3.x-pro to pin to; the old
# `gemini-pro-latest` alias resolved to a PREVIEW model. If a Pro tier is ever
# needed again, add it back with an eval, not on the assumption that Pro wins.
#   vision      gemini-3.6-flash       Vision OCR ONLY. Pinned separately
#                                      from the flash tier because the model
#                                      choice here rests on production
#                                      evidence, not benchmarks: on the
#                                      2026-09-06 WhatsApp-screenshot
#                                      incident gemini-2.5-flash returned 504
#                                      DEADLINE_EXCEEDED on 2 of 3 pages,
#                                      while 3.6-flash OCR'd all 3 in 36s vs
#                                      273s. Pro was measured at equal
#                                      accuracy on clean documents but has no
#                                      production track record here and costs
#                                      ~5x. Note gemini-3.8-flash is the same
#                                      price as 3.6 and benchmarks higher
#                                      (Artificial Analysis 59 vs 50), but
#                                      that has NOT been validated on scanned
#                                      Indic/handwritten legal pages — A/B it
#                                      via GEMINI_VISION_MODEL before moving.
GEMINI_MODELS = {
    "flash_lite": os.getenv("GEMINI_FLASH_LITE_MODEL", "gemini-3.5-flash-lite"),
    "flash":      os.getenv("GEMINI_FLASH_MODEL",      "gemini-3.8-flash"),
    "vision":     os.getenv("GEMINI_VISION_MODEL",     "gemini-3.6-flash"),
    # Generation tier — user-facing answer synthesis and drafting.
    # Defaults to Claude Sonnet 5 (provider-qualified).  Override with
    # GENERATION_MODEL env var, e.g. GENERATION_MODEL=gemini-3.8-flash to
    # fall back to Gemini Flash.
    "generation": os.getenv("GENERATION_MODEL",        "anthropic:claude-sonnet-5"),
}

# Default thinking level for Gemini 3.x when a caller does not specify one.
# Valid: minimal | low | medium | high. NEVER use "minimal" — measured
# regression (3/5 vs 5/5 for "low" on drafting format detection). Gemini 3's
# own default is "high", which would be a large latency/cost jump over the
# 2.5-era `thinking_budget=0` this codebase used, so we pin "low".
GEMINI_THINKING_DEFAULT = os.getenv("GEMINI_THINKING_LEVEL", "low")

# --- Bench Research (judge persona: the bail form extractor) ---
# Its own model, separate from the tiers above: the chat's tiers change for
# the chat's reasons, and every judgment facts row must say exactly which
# model read the judgment. This is the ONLY place it is set.
#   BENCH_RESEARCH_MODEL           gemini-3.5-flash-lite (default) or
#                                  gemini-3.8-flash; the two are compared on
#                                  the lawyers' 100 labelled orders.
#   BENCH_RESEARCH_THINKING_LEVEL  low (default): the lowest level BOTH models
#                                  take (3.8 Flash rejects "minimal"), so the
#                                  comparison runs at the same level.
# core/bench_research_llm.py checks both before any call. There is no
# fallback: a model it does not know, a model Google does not serve, or a
# response from any other model is an error.
BENCH_RESEARCH_MODEL = os.getenv("BENCH_RESEARCH_MODEL", "gemini-3.5-flash-lite").strip()
BENCH_RESEARCH_THINKING_LEVEL = os.getenv("BENCH_RESEARCH_THINKING_LEVEL", "low").strip()

# --- Model IDs (per-stage; resolved from the tiers above) ---
# OpenAI entries are retained for the stages that may move to GPT later.
# NOTE: nothing in the runtime currently calls an OpenAI model — get_gpt4o /
# get_gpt4o_mini in core/clients.py have zero callers.
MODELS = {
    "orchestrator": GEMINI_MODELS["flash_lite"],
    "task_classifier": GEMINI_MODELS["flash_lite"],
    # Generation tier — Claude Sonnet 5 for user-facing answer generation.
    # Override with GENERATION_MODEL env var.
    "drafting": GEMINI_MODELS["generation"],
    "judgment_metadata": GEMINI_MODELS["flash_lite"],
    "newacts_metadata": GEMINI_MODELS["flash_lite"],
    "draft_selector": GEMINI_MODELS["flash_lite"],
    "legislation_match": GEMINI_MODELS["flash_lite"],
    # GOOGLE-CLIENT-ONLY STAGES — these MUST stay on a Gemini id.
    #
    # Both values are passed straight to google.genai's
    # `client.models.generate_content(model=...)` for Google Search grounding
    # (agents/scenario.py, core/agent_fallback.py), NOT through LangChain. A
    # non-Gemini id here is a hard 404 from Google with no fallback:
    #   404 models/anthropic:claude-sonnet-5 is not found for API version
    #   v1beta, or is not supported for generateContent
    # That breaks the Scenario agent AND `web_search_fallback`, which is
    # tier-3 resilience for EVERY domain agent (see CLAUDE.md "Agent
    # Resilience"). Legal_Concepts is web-grounded too
    # (agents/constitution_maxim.py) and routes through the same path.
    # Enforced below by _assert_google_model.
    "scenario_web_grounded": GEMINI_MODELS["flash"],
    "legal_concepts": GEMINI_MODELS["flash"],
    "query_rewrite": GEMINI_MODELS["flash_lite"],
    "guardrail_injection": GEMINI_MODELS["flash_lite"],
    "pdf_chat": os.getenv("PDF_CHAT_MODEL", GEMINI_MODELS["flash"]),
    "pdf_vision_ocr": GEMINI_MODELS["vision"],
}


# --- Guard: stages that bypass LangChain must carry a Gemini model id ---
# These are dispatched via google.genai directly (Google Search grounding).
# Catching a bad value at import beats a 404 in production traffic.
_GOOGLE_CLIENT_ONLY_STAGES = ("scenario_web_grounded", "legal_concepts")


def _assert_google_model(stage: str, model_id: str) -> None:
    if ":" in model_id and not model_id.startswith("google_genai:"):
        raise ValueError(
            f"MODELS[{stage!r}] = {model_id!r} is not a Gemini model. This "
            "stage is dispatched through google.genai directly for Google "
            "Search grounding, so a non-Gemini id returns 404 from Google "
            "with no fallback — breaking the Scenario agent and "
            "web_search_fallback (tier-3 resilience for every domain agent). "
            "Point it at a GEMINI_MODELS tier instead."
        )


for _stage in _GOOGLE_CLIENT_ONLY_STAGES:
    _assert_google_model(_stage, MODELS[_stage])

# The flash TIER is also dispatched directly through google.genai — by the
# four scenario tools in tools/shared/scenario_tools.py, which moved onto it
# when the Pro tier was removed. Same 404 exposure, same guard.
_assert_google_model("GEMINI_MODELS['flash']", GEMINI_MODELS["flash"])
_assert_google_model("GEMINI_MODELS['vision']", GEMINI_MODELS["vision"])

# --- Elasticsearch / OpenSearch ---
# ES_URL is the preferred env var; fall back to ELASTICSEARCH_URL for backward compat.
# Dev default points at localhost so a missing env var fails visibly instead of silently
# routing traffic to a hardcoded production IP.
_ES_DEFAULT = "http://localhost:9200"
ELASTICSEARCH_URL = (
    os.getenv("ES_URL")
    or os.getenv("ELASTICSEARCH_URL")
    or _ES_DEFAULT
)
if ELASTICSEARCH_URL == _ES_DEFAULT and not os.getenv("ES_URL") and not os.getenv("ELASTICSEARCH_URL"):
    import logging as _logging
    _logging.getLogger("Settings").warning(
        "ES_URL / ELASTICSEARCH_URL not set — falling back to %s. "
        "Set ES_URL env var for production.", _ES_DEFAULT
    )

# Auth credentials (required for AWS OpenSearch, optional for self-hosted)
ES_USER = os.getenv("ES_USER", "")
ES_PASSWORD = os.getenv("ES_PASSWORD", "")

# Auto-detect whether SSL is needed based on URL scheme
ES_USE_SSL = ELASTICSEARCH_URL.startswith("https://")

ES_INDICES = {
    "legislation": "legislation",
    # High Court judgments. v2 holds the 2025-26 Bombay loads and correct
    # dates; JUDGMENTS_INDEX=judgements switches back (core/judgment_index.py).
    "judgments": os.getenv("JUDGMENTS_INDEX", "judgements_v2"),
    "drafting": "drafting",
    "newacts": "newacts_v1",
    "sci_judgments": "supreme_court_judgement",
    "gst_judgments": "gst_judgements",
    # Alias over tribunal_judgements_v1 (scripts/tribunal/tribunal_index.py)
    "tribunal_judgments": "tribunal_judgements",
    "constitution": "constitution",
    "maxims": "legal_maxims",
}

# --- Embedding Models (absolute paths from project root) ---
EMBEDDING_MODELS = {
    "retriever": str(_PROJECT_ROOT / "models" / "bge-large-en-v1.5"),
    "pdf_qa": str(_PROJECT_ROOT / "models" / "all-MiniLM-L6-v2"),
}

# --- Embedding Service (set to enable remote embeddings, e.g. http://localhost:5100) ---
EMBEDDING_SERVICE_URL = os.getenv("EMBEDDING_SERVICE_URL", "")

# --- ChromaDB (PDF uploads only) ---
CHROMA_STORE_ROOT = str(_PROJECT_ROOT / "chroma_store")

# --- Request time budget ---
# Outer timeout for one chat request (SSE stream and the batch endpoint), and
# the deadline every nested call is clamped to (15 s kept for the final
# response / sources / done events). Raised from 300 s on 2026-10-16: drafting
# runs on Claude Sonnet 5 (~80 output tokens/s), and a long section pair alone
# needs 55-90 s, so a 7-section writ petition did not fit in 300 s - sections
# were cut off, handed to Gemini with too little time, or lost. nginx allows
# 600 s; the frontend / Node proxy must allow at least this much.
CHAT_REQUEST_TIMEOUT_S = int(os.getenv("CHAT_REQUEST_TIMEOUT_S", "480"))
CHAT_REQUEST_DEADLINE_S = CHAT_REQUEST_TIMEOUT_S - 15

# --- File Upload Storage ---
UPLOADS_ROOT = str(_PROJECT_ROOT / "uploads")
MAX_FILES_PER_REQUEST = 30          # max files per single message
MAX_FILES_PER_THREAD = 30           # max accumulated files per conversation thread
MAX_FILE_SIZE_MB = 1024             # per-file size limit (1 GB)
MAX_THREAD_STORAGE_MB = 1024        # 1 GB total per thread
GEMINI_URI_EXPIRY_BUFFER_HOURS = 2  # re-upload if Gemini URI expires within this window

# Per-plan upload limits per chat thread, keyed by the plan name sent in the
# `plan` form field of POST /pyapi/chat (matched case-insensitively). Both
# count files already uploaded to the thread plus the ones in this request:
#   max_docs_per_session   documents per chat
#   max_pages_per_session  pages per chat; one document may use all of it.
#                          PDF and Word count their pages, other files 1 each.
#   max_mb_per_session     total upload size per chat, in MB (1 MB = 1024*1024
#                          bytes); one document may use all of it. Every file
#                          type counts, at the size it was uploaded.
# A plan name that contains a configured name ("First Justice Plan Yearly")
# gets that plan's limits. Any other plan, and a request without a plan, is
# accepted with no plan limits (the global MAX_FILES_* caps still apply).
PLAN_UPLOAD_LIMITS = {
    # 499: 2 documents, 60 pages and 40 MB per chat (i.e. 30 pages / 20 MB each,
    # or one document using the whole of either budget).
    "First Justice Plan": {"max_docs_per_session": 2, "max_pages_per_session": 60,
                           "max_mb_per_session": 40},
    # 999: 5 documents, 150 pages and 100 MB per chat.
    "Basic": {"max_docs_per_session": 5, "max_pages_per_session": 150,
              "max_mb_per_session": 100},
}

# --- In-app file GC (Gap #4, 2026-09-02) ---
# Removes reliance on the .github/workflows/prod-daily-cleanup.yml cron
# so any deployment (dev / local / new prod box / one-off VM) cleans
# itself up without external orchestration. Defaults match the cron's
# thresholds so behaviour is identical -- cron can be retired safely
# once this ships to prod.
FILE_GC_ENABLED = os.getenv("FILE_GC_ENABLED", "1") != "0"
FILE_GC_INTERVAL_HOURS = int(os.getenv("FILE_GC_INTERVAL_HOURS", "6"))
UPLOAD_TTL_DAYS = int(os.getenv("UPLOAD_TTL_DAYS", "7"))
CHROMA_TTL_DAYS = int(os.getenv("CHROMA_TTL_DAYS", "30"))
TMP_PDF_TTL_HOURS = int(os.getenv("TMP_PDF_TTL_HOURS", "24"))

# --- Spreadsheet row cap (Gap #6, 2026-09-02) ---
# Cap on XLSX / CSV rows read into the extracted-text blob PER SHEET.
# Historical hard-coded value was 100 which silently dropped rows past
# that -- a critical data-integrity bug for legal spreadsheets
# (evidence lists, cheque ledgers, GST invoices routinely 200-2000
# rows). 5000 is realistic for legal use cases while still bounded by
# Gemini's 1M-token context (5000 rows * ~10 columns * ~10 chars ~=
# 500K chars, well under the limit even with agent overhead).
# Truncation still emits a loud marker in the extracted text +
# WARN log line, so we never silently drop data past the cap.
XLSX_CSV_MAX_ROWS = int(os.getenv("XLSX_CSV_MAX_ROWS", "5000"))

# --- Chat History (SQLite) ---
CHAT_HISTORY_DB_PATH = os.getenv(
    "CHAT_HISTORY_DB_PATH",
    str(_PROJECT_ROOT / "data" / "chat_history.db"),
)
# --- Judgment facts table (judge persona), when POSTGRES_URL is not set ---
JUDGMENT_FACTS_DB_PATH = os.getenv(
    "JUDGMENT_FACTS_DB_PATH",
    str(_PROJECT_ROOT / "data" / "judgment_facts.db"),
)
# --- AWS S3 ---
S3_BUCKET = os.getenv("S3_BUCKET", "lawttorney")
S3_REGION = os.getenv("S3_REGION", "ap-south-1")

# --- Chat Service (FSD integration backend) ---
# Used for Google/Notion OAuth + content extraction.
CHAT_SERVICE_URL = os.getenv("CHAT_SERVICE_URL", "https://test.lawttorney.com/v2/api/chats")
INTEGRATION_POLL_INTERVAL_SEC: float = 3.0
INTEGRATION_POLL_TIMEOUT_SEC: float = 60.0

# --- Drafting ---
# When True, fan out Scenario/Legislation/Judgment alongside Drafting and append
# a "## REFERENCES & CITATIONS" block to the response. Off by default to keep
# drafts focused and reduce token spend. Per-request `cite_appendix` field
# (in SearchRequest / /pyapi/chat form) overrides this default.
DRAFTING_CITE_APPENDIX_DEFAULT = os.getenv(
    "DRAFTING_CITE_APPENDIX_DEFAULT", "false",
).strip().lower() in ("1", "true", "yes", "on")

# NOTE: INTENT_EXTRACTOR_V2 env flag was retired in Phase 4 of the intent layer
# rollout (2026-06-13). The structured user-intent extractor is now always on.
# Setting INTENT_EXTRACTOR_V2 in .env is a no-op; the variable can be removed
# safely. See docs/intent_layer_implementation_plan.md.

# --- Response Cache ---
# ON by default as of 2026-08-13, after the fixes that made caching safe:
#   1. Cache key includes preferred_language + cite_appendix so two users
#      with the same query but different response-shaping headers no longer
#      collide (core/response_cache.py::_make_key).
#   2. Cache-hit path persists the turn to chat_store so multi-turn context
#      is preserved (core/chat_runner.py + core/gateway.py cache-hit blocks).
#   3. Cache-set skips guardrail-blocked responses.
#   4. Cache-set skips ANY response where a domain agent fell back to
#      web-grounded search (Tier 3). This closes the historic Judgment
#      non-determinism hole: the cached entry can no longer be the
#      "ES-hits" branch on one run and the "web-fallback" branch on
#      another — only clean ES-hits responses reach the cache.
#   5. Cache-hit path emits chat_store.log_request for observability.
# Set RESPONSE_CACHE_ENABLED=false to opt out (e.g. debugging).
RESPONSE_CACHE_ENABLED = os.getenv(
    "RESPONSE_CACHE_ENABLED", "true",
).strip().lower() in ("1", "true", "yes", "on")

# --- Redis ---
REDIS_URL = os.getenv("REDIS_URL", "redis://localhost:6379")

# --- PostgreSQL (LangGraph checkpointer) ---
# Format: postgresql://user:password@host:port/dbname
# Leave empty to use in-memory MemorySaver (state lost on restart).
POSTGRES_URL = os.getenv("POSTGRES_URL", "")

# --- Auth ---
# Comma-separated user API keys. Leave empty for open dev mode.
API_KEYS = os.getenv("API_KEYS", "")
# Single admin key for /pyapi/admin/* and /pyapi/metrics
ADMIN_API_KEY = os.getenv("ADMIN_API_KEY", "")

# --- User identity (background runs, 2026-11-26) ---
# The app's user, proven by the Node login JWT (HS256 today) sent as
# `Authorization: Bearer` or, as before, `integration_token`.
#   off       the token is not checked; the payload user_id is stored as sent
#   optional  a valid token sets the user; a bad token is 401; no token falls
#             back to the payload user_id (rollout mode)
#   required  no valid token is 401
USER_AUTH_MODE = os.getenv("USER_AUTH_MODE", "off").strip().lower()
USER_JWT_SECRET = os.getenv("USER_JWT_SECRET", "")
USER_JWT_PUBLIC_KEY = os.getenv("USER_JWT_PUBLIC_KEY", "")
USER_JWT_ALGORITHMS = [a.strip() for a in os.getenv("USER_JWT_ALGORITHMS", "HS256").split(",") if a.strip()]
USER_JWT_ISSUER = os.getenv("USER_JWT_ISSUER", "").strip()
USER_JWT_AUDIENCE = os.getenv("USER_JWT_AUDIENCE", "").strip()
# First claim present wins. `userId` first: the app reads the user from that
# claim (then `sub`, `id`), so a `sub` meaning something else must not win.
# Pin this once a real Node token has been seen. Dotted names reach nested
# claims ("user._id").
USER_JWT_USER_CLAIM = [c.strip() for c in os.getenv(
    "USER_JWT_USER_CLAIM", "userId,sub,id,_id,user._id,user.id").split(",") if c.strip()]
USER_JWT_LEEWAY_S = int(os.getenv("USER_JWT_LEEWAY_S", "30"))
# Reject tokens without an expiry. Turn off only if Node issues tokens without exp.
USER_JWT_REQUIRE_EXP = os.getenv("USER_JWT_REQUIRE_EXP", "on").strip().lower() in ("1", "true", "yes", "on")

# --- Background runs (Background_Runs_Implementation_Plan.md) ---
# off: /pyapi/chat and /pyapi/search/stream generate inside the request, as
# before. on: they queue a run that the separate runner process
# (workers/run_worker.py) executes, and stream it from Postgres, so closing
# the app no longer stops the answer.
BACKGROUND_RUNS = os.getenv("BACKGROUND_RUNS", "off").strip().lower() in ("1", "true", "yes", "on")
# Runs one runner process works on at once. Sized from prod (admin
# usage_stats, 12-26 Nov 2026): 1,100-1,850 answers/day at 73-90 s each, i.e.
# 1.0-1.6 in flight on a 24 h average, ~4 in business hours, peaks ~8-10.
# Runs are I/O-bound (model and search calls), so one process carries 8; add
# a second runner instance (lawttorney-runner@2) when
# lawtech_background_runs_queued stays above 0. Memory, not CPU, is the limit:
# the models load once per runner process.
RUNNER_CONCURRENCY = max(1, int(os.getenv("RUNNER_CONCURRENCY", "8")))
# Open search and model connections when the runner starts (as gunicorn's
# post_worker_init does for web workers). Off only for tests and local runs.
RUNNER_WARMUP = os.getenv("RUNNER_WARMUP", "on").strip().lower() in ("1", "true", "yes", "on")
RUN_LEASE_S = max(10, int(os.getenv("RUN_LEASE_S", "60")))           # heartbeat every quarter
RUN_WORKER_STALE_S = int(os.getenv("RUN_WORKER_STALE_S", "45"))      # no runner seen -> inline
RUN_QUEUE_MAX_WAIT_S = int(os.getenv("RUN_QUEUE_MAX_WAIT_S", "900"))  # queued longer -> failed
# With no runner alive, the web ends a watched run nobody will finish (lease
# expired -> "interrupted", queued longer than this -> "could not be started")
# instead of leaving the page on "Thinking..." (prod 4-5 Dec 2026).
RUN_STRANDED_QUEUED_S = int(os.getenv("RUN_STRANDED_QUEUED_S", "180"))
RUN_STRANDED_CHECK_S = float(os.getenv("RUN_STRANDED_CHECK_S", "30"))
# The runner's memory grows with every answer and it never restarts on its
# own (gunicorn recycles web workers every 300 requests). On prod, 4 Dec 2026,
# it went from 0.7 GB to 5.4 GB in ~8 h / ~640 answers; past the unit's
# MemoryHigh the kernel throttled it (97% of its time stalled, never killed)
# and it froze for 17 h. Above this much private (anonymous) memory it stops
# claiming, finishes its runs and replaces itself with a fresh process.
# 0 turns it off. Not before RUNNER_RECYCLE_MIN_UPTIME_S, so a too-low
# setting cannot make it restart in a loop.
RUNNER_RECYCLE_MB = int(os.getenv("RUNNER_RECYCLE_MB", "3072"))
RUNNER_RECYCLE_MIN_UPTIME_S = int(os.getenv("RUNNER_RECYCLE_MIN_UPTIME_S", "600"))
RUN_MAX_ATTEMPTS = max(1, int(os.getenv("RUN_MAX_ATTEMPTS", "2")))   # retry only before output
# Background reading of scanned pages (core/file_ocr_jobs.py). A scanned
# bundle too large to read inside the upload's time is answered from the
# pages read so far; the rest are queued and the runner reads them after the
# answer, page by page, saving each slice, so a restart never reads a page
# twice. The file's text is then replaced by the full text and the next
# question uses every page. "auto": on when BACKGROUND_RUNS is on (the
# runner does the reading).
_FILE_OCR_JOBS_RAW = os.getenv("FILE_OCR_JOBS", "auto").strip().lower()
FILE_OCR_JOBS = (BACKGROUND_RUNS if _FILE_OCR_JOBS_RAW == "auto"
                 else _FILE_OCR_JOBS_RAW in ("1", "true", "yes", "on"))
# Pages read at once by the background reader (one job at a time per
# runner). Below the upload reader's 12 so answers being read in the
# foreground keep most of the model's throughput.
FILE_OCR_JOB_CONCURRENCY = max(1, int(os.getenv("FILE_OCR_JOB_CONCURRENCY", "8")))
# Pages read between two saves of the job's progress.
FILE_OCR_JOB_SLICE_PAGES = max(1, int(os.getenv("FILE_OCR_JOB_SLICE_PAGES", "48")))
# Tries per page (a failed call or a stall) before it is reported as
# could-not-be-read.
FILE_OCR_JOB_PAGE_ATTEMPTS = max(1, int(os.getenv("FILE_OCR_JOB_PAGE_ATTEMPTS", "3")))
# Claims per job (each runner crash or lost lease is one) before it is
# finished with whatever was read.
FILE_OCR_JOB_MAX_CLAIMS = max(1, int(os.getenv("FILE_OCR_JOB_MAX_CLAIMS", "6")))
FILE_OCR_JOB_LEASE_S = max(30, int(os.getenv("FILE_OCR_JOB_LEASE_S", "180")))
FILE_OCR_JOB_POLL_S = float(os.getenv("FILE_OCR_JOB_POLL_S", "5"))
RUN_TOKEN_FLUSH_MS = int(os.getenv("RUN_TOKEN_FLUSH_MS", "250"))
RUN_TOKEN_FLUSH_BYTES = int(os.getenv("RUN_TOKEN_FLUSH_BYTES", "2048"))
RUN_WATCHER_TTL_S = int(os.getenv("RUN_WATCHER_TTL_S", "15"))
RUN_EVENT_RETENTION_DAYS = int(os.getenv("RUN_EVENT_RETENTION_DAYS", "7"))
RUN_ROW_RETENTION_DAYS = int(os.getenv("RUN_ROW_RETENTION_DAYS", "90"))
RUN_STAGING_ROOT = os.getenv("RUN_STAGING_ROOT", str(_PROJECT_ROOT / "data" / "run_staging"))
# Node run-complete callback. Empty URL: outbox rows are written as
# 'skipped' and nothing is sent.
RUN_CALLBACK_URL = os.getenv("RUN_CALLBACK_URL", "").strip()
RUN_CALLBACK_SECRET = os.getenv("RUN_CALLBACK_SECRET", "").strip()
RUN_CALLBACK_SEND_CANCELLED = os.getenv("RUN_CALLBACK_SEND_CANCELLED", "off").strip().lower() in ("1", "true", "yes", "on")
RUN_CALLBACK_TIMEOUT_S = float(os.getenv("RUN_CALLBACK_TIMEOUT_S", "10"))
# Body sent to RUN_CALLBACK_URL. "store_history" (default): Node's
# POST /v2/api/chats/cases/ai/store-history, the same fields the app sends to
# StoreHistory (UserId, SearchTitle, SearchResult, ThreadId, ParentId, Token,
# source, summary) plus notify. Node stores every call as a new record and
# deducts tokens each time, so only answers NO app was showing when they
# finished are sent (the app saves the ones it showed, as before), and only
# finished answers of a user with a numeric id. The `done` event says which:
# `history_saved_by_server`. "run_complete": the generic run payload.
RUN_CALLBACK_FORMAT = ("run_complete" if os.getenv("RUN_CALLBACK_FORMAT", "").strip().lower()
                       == "run_complete" else "store_history")
# CORS allowed origins. "*" = open (dev). Set to domain(s) in production.
ALLOWED_ORIGINS = os.getenv("ALLOWED_ORIGINS", "*")

# --- Server ---
HOST = os.getenv("HOST", "0.0.0.0")
PORT = int(os.getenv("PORT", "5000"))

# --- Rate Limits ---
RATE_LIMIT_PER_MINUTE = int(os.getenv("RATE_LIMIT_PER_MINUTE", "200"))
RATE_LIMIT_ADMIN_PER_MINUTE = int(os.getenv("RATE_LIMIT_ADMIN_PER_MINUTE", "200"))

# --- Logging ---
LOG_DIR = str(_PROJECT_ROOT / "logs")
# Default INFO to keep prod log volume manageable — dev workstations
# that want verbose output should set LOG_LEVEL=DEBUG in .env explicitly.
LOG_LEVEL = os.getenv("LOG_LEVEL", "INFO").upper()

# --- Case workspace (docs/case_workspace_foundation.md) ---
# Feature-flagged router + worker. Off by default: with the flag off the
# /pyapi/cases router is not mounted at all.
def _truthy_env(name: str, default: str = "0") -> bool:
    return os.getenv(name, default).strip().lower() in ("1", "true", "yes", "on")

CASE_WORKSPACE_ENABLED = _truthy_env("CASE_WORKSPACE_ENABLED", "0")
# Owner identity = Node's HS256 access token (claim userId). No unsigned mode.
# Falls back to the user-memory secret so one secret serves both features.
CASE_JWT_SECRET = os.getenv("CASE_JWT_SECRET", "").strip() or os.getenv("USER_MEMORY_JWT_SECRET", "").strip()
CASE_JWT_CLAIM = os.getenv("CASE_JWT_CLAIM", "userId").strip() or "userId"
CASE_JWT_LEEWAY_S = float(os.getenv("CASE_JWT_LEEWAY_S", "30") or 30)
# How a case request's access token is checked:
#   jwt  (default) verify Node's HS256 token here with CASE_JWT_SECRET;
#   node           ask Node's user service (POST CASE_NODE_VERIFY_URL, token in the
#                  `accesstoken` header, body {"userId": <the token's userId>}) and
#                  accept only 200 + status true. No signing secret on this server.
#                  Fails closed: Node unreachable or answering oddly -> 503.
# A confirmed token is remembered for CASE_NODE_VERIFY_CACHE_S (never past its
# exp), keyed by its sha256, so /status polling does not call Node every time.
CASE_AUTH_MODE = os.getenv("CASE_AUTH_MODE", "jwt").strip().lower() or "jwt"
CASE_NODE_VERIFY_URL = os.getenv("CASE_NODE_VERIFY_URL", "").strip()
CASE_NODE_VERIFY_TIMEOUT_S = float(os.getenv("CASE_NODE_VERIFY_TIMEOUT_S", "5") or 5)
CASE_NODE_VERIFY_CACHE_S = float(os.getenv("CASE_NODE_VERIFY_CACHE_S", "120") or 120)
# case_view audit rows are written at most once per user per case per window,
# so frontend status polling cannot flood case_audit.
CASE_AUDIT_VIEW_WINDOW_SEC = int(os.getenv("CASE_AUDIT_VIEW_WINDOW_SEC", "900") or 900)
# Object storage for case files: a SEPARATE private bucket (decision 4, 30 Oct
# 2026). Block Public Access, versioning and default SSE-S3 are bucket-wide,
# and the judgment pipelines' credentials must not be able to write or delete
# client files, so case files never share the public `lawttorney` bucket.
# Keys are always `cases/{case_id}/...` inside this bucket (no prefix setting).
CASE_S3_BUCKET = os.getenv("CASE_S3_BUCKET", "lawttorney-cases").strip()
CASE_S3_REGION = os.getenv("CASE_S3_REGION", "").strip() or S3_REGION
# Optional key pair for the case bucket only (an IAM user scoped to it). Set
# both and only the case client uses them, so they never mix with any other
# AWS_* key on the box; leave both empty for boto3's default chain (instance
# role, AWS_* env vars, profile). Setting one without the other is refused.
CASE_AWS_ACCESS_KEY_ID = os.getenv("CASE_AWS_ACCESS_KEY_ID", "").strip()
CASE_AWS_SECRET_ACCESS_KEY = _MaskedStr(os.getenv("CASE_AWS_SECRET_ACCESS_KEY", "").strip())

# Slice 2: uploads (presign / complete / download / soft delete)
CASE_S3_SSE = os.getenv("CASE_S3_SSE", "AES256").strip() or "AES256"          # expected ServerSideEncryption at complete
CASE_MAX_FILE_MB = float(os.getenv("CASE_MAX_FILE_MB", "1024") or 1024)       # per file (matches the chat upload cap)
CASE_MAX_DOCS_PER_CASE = int(os.getenv("CASE_MAX_DOCS_PER_CASE", "500") or 500)
CASE_MAX_BYTES_PER_CASE_GB = float(os.getenv("CASE_MAX_BYTES_PER_CASE_GB", "5") or 5)
CASE_PRESIGN_TTL_SEC = int(os.getenv("CASE_PRESIGN_TTL_SEC", "900") or 900)
CASE_DOWNLOAD_TTL_SEC = int(os.getenv("CASE_DOWNLOAD_TTL_SEC", "300") or 300)
CASE_PURGE_GRACE_DAYS = int(os.getenv("CASE_PURGE_GRACE_DAYS", "7") or 7)     # soft delete -> purge job delay
# Client upload link (core/case_client_upload.py): public routes with the link's
# code as the only key, so they have a switch of their own. Off until the
# advocate's consent wording is in config/case_client_consent.py.
CASE_CLIENT_UPLOAD_ENABLED = _truthy_env("CASE_CLIENT_UPLOAD_ENABLED", "0")
CASE_CLIENT_LINK_DAYS = int(os.getenv("CASE_CLIENT_LINK_DAYS", "14") or 14)
CASE_CLIENT_LINK_MAX_FILES = int(os.getenv("CASE_CLIENT_LINK_MAX_FILES", "100") or 100)
CASE_CLIENT_LINK_MAX_GB = float(os.getenv("CASE_CLIENT_LINK_MAX_GB", "2") or 2)
# "Send link": the link goes to the client by email (core/case_email.py), from a
# Lawttorney mailbox on Outlook (Microsoft 365). Off, or with a setting missing,
# the lawyer can still copy the link.
CASE_CLIENT_EMAIL_ENABLED = _truthy_env("CASE_CLIENT_EMAIL_ENABLED", "0")
CASE_CLIENT_UPLOAD_PAGE_URL = os.getenv("CASE_CLIENT_UPLOAD_PAGE_URL", "").strip()       # the app's upload page, https
CASE_EMAIL_USER = os.getenv("CASE_EMAIL_USER", "").strip()                               # the mailbox: login and sender
CASE_EMAIL_PASSWORD = _MaskedStr(os.getenv("CASE_EMAIL_PASSWORD", "").strip())           # its app password
CASE_EMAIL_HOST = os.getenv("CASE_EMAIL_HOST", "").strip() or "smtp.office365.com"
CASE_EMAIL_PORT = int(os.getenv("CASE_EMAIL_PORT", "587") or 587)                        # must offer STARTTLS
# Lawyer recommendation (core/lawyer_directory.py). LAWYER_DIRECTORY=db turns on its
# tables and routes; sign-in is checked as CASE_AUTH_MODE says. Email codes use the
# CASE_EMAIL_* mailbox, SMS codes SmartPing. With a piece missing, that code is not
# sent and the route says so.
LAWYER_CODE_SECRET = _MaskedStr(os.getenv("LAWYER_CODE_SECRET", "").strip())             # random; scrambles stored codes
LAWYER_REVIEW_KEY = _MaskedStr(os.getenv("LAWYER_REVIEW_KEY", "").strip())               # the team's key for approvals
LAWYER_SMS_DAILY_MAX = int(os.getenv("LAWYER_SMS_DAILY_MAX", "500") or 500)              # whole service: caps the SMS bill
SMARTPING_URL = os.getenv("SMARTPING_URL", "").strip() or "https://pgapi.smartping.ai/fe/api/v1/send"
SMARTPING_USERNAME = os.getenv("SMARTPING_USERNAME", "").strip()
SMARTPING_PASSWORD = _MaskedStr(os.getenv("SMARTPING_PASSWORD", "").strip())
SMARTPING_SENDER_ID = os.getenv("SMARTPING_SENDER_ID", "").strip()
SMARTPING_ENTITY_ID = os.getenv("SMARTPING_ENTITY_ID", "").strip()
SMARTPING_OTP_TEMPLATE_ID = os.getenv("SMARTPING_OTP_TEMPLATE_ID", "").strip()
SMARTPING_OTP_TEMPLATE = os.getenv("SMARTPING_OTP_TEMPLATE", "").strip()                 # exactly as registered, with {otp}
CASE_JOB_MAX_ATTEMPTS = int(os.getenv("CASE_JOB_MAX_ATTEMPTS", "4") or 4)     # ingest jobs created at complete

# Slice 3: the queue worker (workers/case_worker.py), ingestion and purge.
CASE_TMP_ROOT = os.getenv("CASE_TMP_ROOT", "").strip() or str(_PROJECT_ROOT / "case_tmp")   # scratch, per job id
CASE_JOB_LOCK_TTL_SEC = int(os.getenv("CASE_JOB_LOCK_TTL_SEC", "120") or 120)      # heartbeat every third of it
CASE_INGEST_TIMEOUT_SEC = int(os.getenv("CASE_INGEST_TIMEOUT_SEC", "900") or 900)  # child process killed after this
CASE_WORKER_POLL_SEC = float(os.getenv("CASE_WORKER_POLL_SEC", "2") or 2)          # idle sleep between claims
CASE_WORKER_SHUTDOWN_GRACE_SEC = int(os.getenv("CASE_WORKER_SHUTDOWN_GRACE_SEC", "30") or 30)
CASE_HOUSEKEEPING_INTERVAL_SEC = int(os.getenv("CASE_HOUSEKEEPING_INTERVAL_SEC", "600") or 600)
CASE_UPLOAD_EXPIRE_HOURS = int(os.getenv("CASE_UPLOAD_EXPIRE_HOURS", "24") or 24)  # uploading -> expired
CASE_TMP_SWEEP_AGE_SEC = int(os.getenv("CASE_TMP_SWEEP_AGE_SEC", "3600") or 3600)  # leftover case_tmp dirs
CASE_RETRY_BACKOFF_SEC = os.getenv("CASE_RETRY_BACKOFF_SEC", "30,120,600").strip() or "30,120,600"
CASE_CLASSIFY_ON_INGEST = _truthy_env("CASE_CLASSIFY_ON_INGEST", "0")             # Gemini kind classification
# Recordings (core/case_transcribe.py): audio and the sound of videos into text
# with times and speakers. Off: they are stored and marked ``unsupported``. No
# other model is ever used quietly; a new name must be added to SUPPORTED_MODELS.
CASE_RECORDINGS_ENABLED = _truthy_env("CASE_RECORDINGS_ENABLED", "0")
CASE_TRANSCRIBE_MODEL = os.getenv("CASE_TRANSCRIBE_MODEL", "").strip() or "gemini-transcribe-1"
CASE_RECORDING_MAX_MINUTES = int(os.getenv("CASE_RECORDING_MAX_MINUTES", "180") or 180)
CASE_RECORDING_TIMEOUT_SEC = int(os.getenv("CASE_RECORDING_TIMEOUT_SEC", "3600") or 3600)  # child process killed after this
CASE_TRANSCRIBE_PARALLEL = int(os.getenv("CASE_TRANSCRIBE_PARALLEL", "4") or 4)            # parts of one recording at a time
# Every transcript line that names an amount is heard again by this model, which
# is not shown the transcript (core/case_amounts.py). Runs whenever recordings do.
CASE_AMOUNT_CHECK_MODEL = os.getenv("CASE_AMOUNT_CHECK_MODEL", "").strip() or "gemini-3.8-flash"
CASE_WORKER_METRICS_PORT = int(os.getenv("CASE_WORKER_METRICS_PORT", "0") or 0)    # 0 = no metrics listener
CASE_WORKER_STALE_SEC = int(os.getenv("CASE_WORKER_STALE_SEC", "180") or 180)      # health: worker considered gone

# --- Case workspace, slice 4: the case brief -----------------------------------
# One model, set here, no fallback: the brief records the model that answered and
# refuses an answer served by another model (Google routes retired names).
CASE_BRIEF_MODEL = os.getenv("CASE_BRIEF_MODEL", "").strip() or GEMINI_MODELS["flash"]
CASE_BRIEF_THINKING_LEVEL = os.getenv("CASE_BRIEF_THINKING_LEVEL", "medium").strip().lower() or "medium"
CASE_BRIEF_TIMEOUT_SEC = int(os.getenv("CASE_BRIEF_TIMEOUT_SEC", "900") or 900)          # whole job, model call included
CASE_BRIEF_MAX_INPUT_CHARS = int(os.getenv("CASE_BRIEF_MAX_INPUT_CHARS", "600000") or 600000)  # evidence pack cap; the rest is "unread"
CASE_BRIEF_MAX_OUTPUT_TOKENS = int(os.getenv("CASE_BRIEF_MAX_OUTPUT_TOKENS", "65535") or 65535)
CASE_BRIEF_MAX_ATTEMPTS = int(os.getenv("CASE_BRIEF_MAX_ATTEMPTS", "3") or 3)
