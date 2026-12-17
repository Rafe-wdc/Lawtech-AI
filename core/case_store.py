"""Case workspace store — PostgreSQL only.

Why Postgres only: production and dev both run Postgres (see
docs/case_workspace_foundation.md), and the ingestion queue (slice 3) claims
jobs with ``SELECT … FOR UPDATE SKIP LOCKED``, which SQLite does not have.
Tests run against a real Postgres named by ``TEST_POSTGRES_URL`` (a throwaway
schema per run) and skip locally when it is absent; with ``CI=true`` they fail.

Conventions copied from ``core/chat_store._PostgresChatHistoryStore``:
psycopg3 with a ``ConnectionPool``, ``dict_row``, sync ``_x_sync`` methods
wrapped by async ``x`` via ``asyncio.to_thread``, schema created in code.
What is new: the schema is **versioned** (``case_schema_version``) and
applied under an advisory lock, so several API and worker processes can
start at once without racing on DDL.

Logging rule for this module: ids, counts and codes only. Never a title,
client name, filename or any text a lawyer typed.
"""
from __future__ import annotations

import asyncio
import json
import threading
import uuid
from datetime import date, datetime, timedelta, timezone
from typing import Any, Optional, Protocol, Sequence

from core.case_deadlines import apply_choices, india_today, next_open_deadline, parse_iso_date
from core.logger import get_logger, short_err

log = get_logger("CaseStore")

# ---------------------------------------------------------------------------
# Schema, versioned. Append a new (version, [statements]) tuple to migrate.
# Statements must be idempotent where possible; the version row guards the rest.
# ---------------------------------------------------------------------------

_SCHEMA_V1: list[str] = [
    """CREATE TABLE IF NOT EXISTS cases (
        case_id        UUID PRIMARY KEY,
        owner_user_id  TEXT NOT NULL,
        title          TEXT NOT NULL,
        client_name    TEXT NOT NULL DEFAULT '',
        our_side       TEXT NOT NULL DEFAULT '',
        matter_type    TEXT NOT NULL DEFAULT '',
        stage          TEXT NOT NULL DEFAULT '',
        forum          TEXT NOT NULL DEFAULT '',
        case_number    TEXT NOT NULL DEFAULT '',
        cnr            TEXT NOT NULL DEFAULT '',
        objective      TEXT NOT NULL DEFAULT '',
        status         TEXT NOT NULL DEFAULT 'active',
        doc_count      INTEGER NOT NULL DEFAULT 0,
        bytes_total    BIGINT  NOT NULL DEFAULT 0,
        created_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
        updated_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
        deleted_at     TIMESTAMPTZ
    )""",
    """CREATE INDEX IF NOT EXISTS idx_cases_owner_updated
         ON cases (owner_user_id, updated_at DESC) WHERE status <> 'deleted'""",
    """CREATE TABLE IF NOT EXISTS case_documents (
        doc_id          UUID PRIMARY KEY,
        case_id         UUID NOT NULL REFERENCES cases(case_id),
        owner_user_id   TEXT NOT NULL,
        filename        TEXT NOT NULL,
        ext             TEXT NOT NULL,
        declared_mime   TEXT NOT NULL DEFAULT '',
        sniffed_mime    TEXT NOT NULL DEFAULT '',
        size_bytes      BIGINT NOT NULL,
        sha256          TEXT,
        client_sha256   TEXT,
        s3_key          TEXT NOT NULL,
        s3_version_id   TEXT,
        sse             TEXT,
        source          TEXT NOT NULL DEFAULT 'lawyer',
        status          TEXT NOT NULL,
        error_code      TEXT,
        error_detail    TEXT,
        duplicate_of    UUID REFERENCES case_documents(doc_id),
        kind            TEXT NOT NULL DEFAULT '',
        kind_confidence REAL NOT NULL DEFAULT 0,
        page_count      INTEGER,
        chars_total     INTEGER,
        ocr_pages       INTEGER NOT NULL DEFAULT 0,
        extractor       TEXT,
        text_key        TEXT,
        meta_key        TEXT,
        created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
        updated_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
        ready_at        TIMESTAMPTZ,
        deleted_at      TIMESTAMPTZ
    )""",
    """CREATE INDEX IF NOT EXISTS idx_case_documents_case
         ON case_documents (case_id, created_at)""",
    """CREATE INDEX IF NOT EXISTS idx_case_documents_sha
         ON case_documents (case_id, sha256) WHERE sha256 IS NOT NULL""",
    """CREATE INDEX IF NOT EXISTS idx_case_documents_pending
         ON case_documents (status, created_at)
         WHERE status IN ('uploading','queued','processing')""",
    """CREATE TABLE IF NOT EXISTS case_jobs (
        job_id           UUID PRIMARY KEY,
        case_id          UUID NOT NULL REFERENCES cases(case_id),
        doc_id           UUID REFERENCES case_documents(doc_id),
        type             TEXT NOT NULL,
        status           TEXT NOT NULL,
        priority         SMALLINT NOT NULL DEFAULT 100,
        attempts         INTEGER NOT NULL DEFAULT 0,
        max_attempts     INTEGER NOT NULL DEFAULT 4,
        run_after        TIMESTAMPTZ NOT NULL DEFAULT now(),
        locked_by        TEXT,
        locked_at        TIMESTAMPTZ,
        lock_expires_at  TIMESTAMPTZ,
        last_error_code  TEXT,
        last_error       TEXT,
        history          JSONB NOT NULL DEFAULT '[]'::jsonb,
        created_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
        updated_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
        finished_at      TIMESTAMPTZ
    )""",
    """CREATE INDEX IF NOT EXISTS idx_case_jobs_claim
         ON case_jobs (priority, run_after) WHERE status IN ('queued','running')""",
    """CREATE UNIQUE INDEX IF NOT EXISTS uq_case_jobs_active_per_doc
         ON case_jobs (doc_id, type) WHERE status IN ('queued','running')""",
    """CREATE INDEX IF NOT EXISTS idx_case_jobs_case
         ON case_jobs (case_id, created_at DESC)""",
    """CREATE TABLE IF NOT EXISTS case_audit (
        audit_id    BIGSERIAL PRIMARY KEY,
        case_id     UUID NOT NULL,
        user_id     TEXT NOT NULL,
        action      TEXT NOT NULL,
        object_id   TEXT,
        request_id  TEXT,
        at          TIMESTAMPTZ NOT NULL DEFAULT now()
    )""",
    """CREATE INDEX IF NOT EXISTS idx_case_audit_case ON case_audit (case_id, at DESC)""",
    """CREATE INDEX IF NOT EXISTS idx_case_audit_view_window
         ON case_audit (case_id, user_id, at DESC) WHERE action = 'case_view'""",
    """CREATE TABLE IF NOT EXISTS case_workers (
        worker_id     TEXT PRIMARY KEY,
        started_at    TIMESTAMPTZ NOT NULL,
        last_seen_at  TIMESTAMPTZ NOT NULL,
        jobs_done     INTEGER NOT NULL DEFAULT 0,
        jobs_failed   INTEGER NOT NULL DEFAULT 0
    )""",
]

_SCHEMA_V2: list[str] = [
    # ETag from HEAD at complete. A HINT only (surfaced as `duplicate_hint`):
    # a document is marked `duplicate` solely by the worker, after it has
    # hashed the bytes and found a `ready` sibling with the same sha256.
    "ALTER TABLE case_documents ADD COLUMN IF NOT EXISTS s3_etag TEXT",
    """CREATE INDEX IF NOT EXISTS idx_case_documents_etag
         ON case_documents (case_id, s3_etag) WHERE s3_etag IS NOT NULL""",
    # `stored`: the object was accepted at complete; the row counts towards
    # doc_count / bytes_total / the caps and may be downloaded. Explicit rather
    # than derived from status, because `failed` has two shapes: rejected at
    # complete (object deleted, never stored) and failed at ingest (slice 3,
    # object retained, still stored).
    "ALTER TABLE case_documents ADD COLUMN IF NOT EXISTS stored BOOLEAN NOT NULL DEFAULT FALSE",
    """UPDATE case_documents SET stored = TRUE
        WHERE status IN ('queued','processing','ready','unsupported','duplicate')""",
]

_SCHEMA_V3: list[str] = [
    # Slice 3. purged_at: the purge job ran (objects gone, free text blanked).
    "ALTER TABLE cases ADD COLUMN IF NOT EXISTS purged_at TIMESTAMPTZ",
    "ALTER TABLE case_documents ADD COLUMN IF NOT EXISTS purged_at TIMESTAMPTZ",
    # Worker rows: a clean stop is distinguishable from a dead worker, and the
    # job a worker is on is visible from SQL.
    "ALTER TABLE case_workers ADD COLUMN IF NOT EXISTS stopped_at TIMESTAMPTZ",
    "ALTER TABLE case_workers ADD COLUMN IF NOT EXISTS current_job_id UUID",
]

_SCHEMA_V4: list[str] = [
    # Slice 4: the brief and the approval queue. ``brief`` holds the filtered
    # sections (JSONB); ``checks`` what the filter removed, rewrote or flagged;
    # ``inputs`` the document ids and pack labels the brief was built from.
    # Free text lives only in ``brief``/``checks``/``inputs`` so a case purge
    # blanks them in one UPDATE.
    """CREATE TABLE IF NOT EXISTS case_briefs (
        brief_id         UUID PRIMARY KEY,
        case_id          UUID NOT NULL REFERENCES cases(case_id),
        owner_user_id    TEXT NOT NULL,
        version          INTEGER NOT NULL,
        status           TEXT NOT NULL,
        job_id           UUID,
        requested_by     TEXT NOT NULL,
        playbook_id      TEXT,
        model_requested  TEXT,
        model_version    TEXT,
        inputs           JSONB NOT NULL DEFAULT '{}'::jsonb,
        brief            JSONB,
        checks           JSONB NOT NULL DEFAULT '[]'::jsonb,
        meta             JSONB NOT NULL DEFAULT '{}'::jsonb,
        error_code       TEXT,
        error_detail     TEXT,
        created_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
        started_at       TIMESTAMPTZ,
        finished_at      TIMESTAMPTZ,
        updated_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
        purged_at        TIMESTAMPTZ,
        UNIQUE (case_id, version)
    )""",
    """CREATE INDEX IF NOT EXISTS idx_case_briefs_case ON case_briefs (case_id, version DESC)""",
    # one brief in flight per case
    """CREATE UNIQUE INDEX IF NOT EXISTS uq_case_jobs_active_brief_per_case
         ON case_jobs (case_id) WHERE type = 'brief' AND status IN ('queued','running')""",
    # Suggestions: one row per (case, key); a later brief that proposes the
    # same thing updates the payload and the brief id but keeps the decision
    # (E2: a rejected suggestion is not re-shown as new).
    """CREATE TABLE IF NOT EXISTS case_suggestions (
        suggestion_id    UUID PRIMARY KEY,
        seq              BIGSERIAL NOT NULL,
        case_id          UUID NOT NULL REFERENCES cases(case_id),
        brief_id         UUID NOT NULL,
        kind             TEXT NOT NULL,
        key              TEXT NOT NULL,
        payload          JSONB NOT NULL,
        involves_filing_or_deadline BOOLEAN NOT NULL DEFAULT FALSE,
        status           TEXT NOT NULL DEFAULT 'pending',
        decided_by       TEXT,
        decided_role     TEXT,
        decided_at       TIMESTAMPTZ,
        decision_note    TEXT,
        created_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
        updated_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
        purged_at        TIMESTAMPTZ,
        UNIQUE (case_id, key)
    )""",
    """CREATE INDEX IF NOT EXISTS idx_case_suggestions_case_status
         ON case_suggestions (case_id, status, created_at)""",
]

_SCHEMA_V5: list[str] = [
    # What the case screens need. ``open_deadline`` is the earliest deadline the
    # latest papers do not show as done ({deadline_id, rule, date, uncertain}),
    # copied out of the brief so the case list never reads brief bodies.
    "ALTER TABLE cases ADD COLUMN IF NOT EXISTS opposite_party TEXT NOT NULL DEFAULT ''",
    "ALTER TABLE case_briefs ADD COLUMN IF NOT EXISTS open_deadline JSONB",
    # The advocate's pick on a ``conflict`` suggestion: a | b | both.
    "ALTER TABLE case_suggestions ADD COLUMN IF NOT EXISTS choice TEXT",
]

_SCHEMA_V6: list[str] = [
    # A link the lawyer sends to the client (core/case_client_upload.py). Only
    # the SHA-256 of the code is kept. One live link per case: a new one ends
    # the old.
    """CREATE TABLE IF NOT EXISTS case_upload_links (
        link_id          UUID PRIMARY KEY,
        case_id          UUID NOT NULL REFERENCES cases(case_id),
        owner_user_id    TEXT NOT NULL,
        token_hash       TEXT NOT NULL UNIQUE,
        from_name        TEXT NOT NULL DEFAULT '',
        max_files        INTEGER NOT NULL,
        max_bytes        BIGINT NOT NULL,
        created_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
        expires_at       TIMESTAMPTZ NOT NULL,
        revoked_at       TIMESTAMPTZ,
        first_opened_at  TIMESTAMPTZ,
        last_opened_at   TIMESTAMPTZ,
        consent_at       TIMESTAMPTZ,
        consent_version  TEXT,
        consent_lang     TEXT
    )""",
    """CREATE UNIQUE INDEX IF NOT EXISTS uq_case_upload_links_live
         ON case_upload_links (case_id) WHERE revoked_at IS NULL""",
    "ALTER TABLE case_documents ADD COLUMN IF NOT EXISTS link_id UUID",
    "CREATE INDEX IF NOT EXISTS idx_case_documents_link ON case_documents (link_id) WHERE link_id IS NOT NULL",
]

_SCHEMA_V7: list[str] = [
    # How to reach the client, and the email that carried a link to them.
    "ALTER TABLE cases ADD COLUMN IF NOT EXISTS client_email TEXT NOT NULL DEFAULT ''",
    "ALTER TABLE cases ADD COLUMN IF NOT EXISTS client_phone TEXT NOT NULL DEFAULT ''",
    "ALTER TABLE case_upload_links ADD COLUMN IF NOT EXISTS sent_to TEXT NOT NULL DEFAULT ''",
    "ALTER TABLE case_upload_links ADD COLUMN IF NOT EXISTS sent_at TIMESTAMPTZ",
    "ALTER TABLE case_upload_links ADD COLUMN IF NOT EXISTS send_error TEXT",
]

_SCHEMA_V8: list[str] = [
    # What is known about an audio or video file once it was read: length,
    # voices (with the names the advocate gave them), languages.
    "ALTER TABLE case_documents ADD COLUMN IF NOT EXISTS recording JSONB",
]

MIGRATIONS: list[tuple[int, list[str]]] = [
    (1, _SCHEMA_V1),
    (2, _SCHEMA_V2),
    (3, _SCHEMA_V3),
    (4, _SCHEMA_V4),
    (5, _SCHEMA_V5),
    (6, _SCHEMA_V6),
    (7, _SCHEMA_V7),
    (8, _SCHEMA_V8),
]

SCHEMA_VERSION = MIGRATIONS[-1][0]

# Columns a client may set on a case (create or update). Everything else is server-owned.
CASE_EDITABLE = (
    "title", "client_name", "client_email", "client_phone", "opposite_party", "our_side", "matter_type", "stage",
    "forum", "case_number", "cnr", "objective",
)
CASE_COLUMNS = (
    "case_id", "owner_user_id", *CASE_EDITABLE, "status", "doc_count", "bytes_total",
    "created_at", "updated_at",
)

ACTION_CASE_CREATE = "case_create"
ACTION_CASE_UPDATE = "case_update"
ACTION_CASE_VIEW = "case_view"


class CaseStoreProtocol(Protocol):
    """What the routes need. ``tests/case_support.py`` has an in-memory fake."""

    async def create_case(self, owner_user_id: str, data: dict) -> dict: ...
    async def list_cases(self, owner_user_id: str, limit: int, offset: int, view: Optional[str] = None,
                         q: Optional[str] = None, matter_type: Optional[str] = None,
                         today: Optional[date] = None) -> tuple[list[dict], int, dict]: ...
    async def get_case(self, case_id: str, owner_user_id: str) -> Optional[dict]: ...
    async def update_case(self, case_id: str, owner_user_id: str, fields: dict) -> Optional[dict]: ...
    async def record_audit(self, case_id: str, user_id: str, action: str,
                           object_id: Optional[str] = None, request_id: Optional[str] = None) -> None: ...
    async def record_view(self, case_id: str, user_id: str, request_id: Optional[str],
                          window_sec: int) -> bool: ...
    # slice 2
    async def create_document(self, case_id: str, owner_user_id: str, doc_id: str, fields: dict,
                              max_docs: int, max_bytes: int) -> Optional[dict]: ...
    async def get_document(self, case_id: str, doc_id: str, owner_user_id: str) -> Optional[dict]: ...
    async def list_documents(self, case_id: str, owner_user_id: str, limit: int, offset: int,
                             status: Optional[str] = None) -> Optional[tuple[list[dict], int, dict]]: ...
    async def find_duplicate(self, case_id: str, *, etag: Optional[str] = None, size: Optional[int] = None,
                             sha256: Optional[str] = None, exclude_doc_id: Optional[str] = None) -> Optional[str]: ...
    async def finish_complete(self, case_id: str, doc_id: str, owner_user_id: str, *, outcome: str,
                              **kw) -> Optional[dict]: ...
    async def soft_delete_document(self, case_id: str, doc_id: str, owner_user_id: str,
                                   purge_after_days: int) -> Optional[dict]: ...
    async def soft_delete_case(self, case_id: str, owner_user_id: str, purge_after_days: int) -> Optional[dict]: ...
    async def requeue_document(self, case_id: str, doc_id: str, owner_user_id: str, *,
                               max_attempts: int) -> Optional[dict]: ...
    async def name_speakers(self, case_id: str, doc_id: str, owner_user_id: str,
                            names: dict[str, str]) -> Optional[dict]: ...
    async def speaker_names(self, case_id: str, owner_user_id: str) -> list[str]: ...
    async def case_status(self, case_id: str, owner_user_id: str) -> Optional[dict]: ...
    # client upload link
    async def create_upload_link(self, case_id: str, owner_user_id: str, *, token_hash: str, from_name: str,
                                 days: int, max_files: int, max_bytes: int,
                                 send_to: str = "") -> Optional[dict]: ...
    async def mark_link_sent(self, link_id: str, *, error: Optional[str] = None) -> Optional[dict]: ...
    async def get_upload_link(self, case_id: str, owner_user_id: str) -> Optional[dict]: ...
    async def close_upload_link(self, case_id: str, owner_user_id: str) -> Optional[dict]: ...
    async def resolve_upload_link(self, token_hash: str) -> Optional[dict]: ...
    async def open_upload_link(self, link_id: str) -> bool: ...
    async def consent_upload_link(self, link_id: str, *, version: str, lang: str) -> None: ...
    async def list_link_documents(self, link_id: str) -> list[dict]: ...
    # slice 4
    async def request_brief(self, case_id: str, owner_user_id: str, *, max_attempts: int) -> Optional[dict]: ...
    async def get_brief(self, case_id: str, owner_user_id: str, brief_id: Optional[str] = None) -> Optional[dict]: ...
    async def list_briefs(self, case_id: str, owner_user_id: str, limit: int) -> Optional[list[dict]]: ...
    async def list_suggestions(self, case_id: str, owner_user_id: str, status: Optional[str],
                               kind: Optional[str]) -> Optional[list[dict]]: ...
    async def get_suggestion(self, case_id: str, suggestion_id: str, owner_user_id: str) -> Optional[dict]: ...
    async def decide_suggestion(self, case_id: str, suggestion_id: str, owner_user_id: str, *, status: str,
                                decided_by: Optional[str], decided_role: Optional[str] = None,
                                note: Optional[str] = None, choice: Optional[str] = None) -> Optional[dict]: ...


def _as_uuid(value: str) -> Optional[uuid.UUID]:
    try:
        return uuid.UUID(str(value))
    except (ValueError, AttributeError, TypeError):
        return None


CASE_VIEWS = ("active", "needs_attention", "processing", "brief_ready", "archived")
ATTENTION_DAYS = 15           # an open deadline this close (or past) puts the case under "needs attention"


def like_pattern(q: Optional[str]) -> Optional[str]:
    """A contains-pattern for ILIKE with the user's own % _ \\ taken literally."""
    t = " ".join((q or "").split())
    return "%" + t.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%" if t else None


def cnr_pattern(q: Optional[str]) -> Optional[str]:
    """CNR numbers are stored without spaces or dashes; search them the same way."""
    t = "".join(ch for ch in (q or "").upper() if ch.isascii() and ch.isalnum())
    return f"%{t}%" if len(t) >= 4 else None


def _row_to_list_item(row: dict, today: date) -> dict:
    out = _row_to_case(row)
    dl = dict(row.get("open_deadline") or {}) or None
    if dl:
        dl["days_left"] = (date.fromisoformat(dl["date"]) - today).days
    out.update(
        brief={"brief_id": str(row["b_id"]), "version": int(row["b_version"]), "status": row["b_status"],
               "finished_at": _tz(row["b_finished"])} if row.get("b_id") else None,
        documents_processing=int(row["processing"]), documents_failed=int(row["failed"]),
        missing_documents_pending=int(row["missing"]), conflicts_pending=int(row["conflicts"]),
        suggestions_pending=int(row["pending"]), next_deadline=dl,
        needs_attention=bool(row["attention"]) and row["status"] == "active")
    return out


def _row_to_case(row: dict) -> dict:
    out = {k: row.get(k) for k in CASE_COLUMNS}
    out["case_id"] = str(out["case_id"])
    for k in ("created_at", "updated_at"):
        v = out.get(k)
        if isinstance(v, datetime):
            out[k] = v if v.tzinfo else v.replace(tzinfo=timezone.utc)
    return out


# ---------------------------------------------------------------------------
# Slice 2: documents, soft delete, case status
# ---------------------------------------------------------------------------

DOC_UPLOADING = "uploading"
DOC_QUEUED = "queued"
DOC_PROCESSING = "processing"
DOC_READY = "ready"
DOC_FAILED = "failed"
DOC_DUPLICATE = "duplicate"
DOC_UNSUPPORTED = "unsupported"
DOC_EXPIRED = "expired"
DOC_DELETED = "deleted"

# Statuses a stored object passes through. Accounting (caps, counts, download)
# reads the explicit ``stored`` column, set when ``complete`` accepts the object;
# this tuple only says which complete outcomes set it.
DOC_STORED = (DOC_QUEUED, DOC_PROCESSING, DOC_READY, DOC_UNSUPPORTED, DOC_DUPLICATE)
# What the duplicate HINT may point at (client hash or ETag): never another
# duplicate, never a failed or deleted row. The authoritative match the worker
# uses is narrower: a ``ready`` sibling with the same server-computed sha256.
DOC_DEDUPE_TARGETS = (DOC_QUEUED, DOC_PROCESSING, DOC_READY, DOC_UNSUPPORTED)

DOC_COLUMNS = (
    "doc_id", "case_id", "filename", "ext", "declared_mime", "sniffed_mime", "size_bytes",
    "sha256", "sse", "status", "error_code", "duplicate_of", "kind", "kind_confidence",
    "page_count", "chars_total", "ocr_pages", "extractor", "text_key", "meta_key",
    "s3_key", "s3_version_id", "s3_etag", "stored", "source", "link_id", "recording",
    "created_at", "updated_at", "ready_at",
)

JOB_INGEST = "ingest"
JOB_PURGE = "purge"
JOB_BRIEF = "brief"
JOB_QUEUED = "queued"
JOB_RUNNING = "running"
JOB_DONE = "done"
JOB_FAILED = "failed"
JOB_CANCELLED = "cancelled"
JOB_COLUMNS = (
    "job_id", "case_id", "doc_id", "type", "status", "priority", "attempts", "max_attempts", "run_after",
    "locked_by", "locked_at", "lock_expires_at", "last_error_code", "last_error", "history",
    "created_at", "updated_at", "finished_at",
)

ACTION_CASE_DELETE = "case_delete"
ACTION_DOC_PRESIGN = "doc_presign"
ACTION_DOC_COMPLETE = "doc_complete"
ACTION_DOC_DOWNLOAD = "doc_download_url"
ACTION_DOC_DELETE = "doc_delete"
ACTION_DOC_TRANSCRIPT = "doc_transcript"      # the words of a recording were opened
ACTION_DOC_SPEAKERS = "doc_speakers"          # voices named; the names are not in the audit row
ACTION_DOC_READ = "doc_read"                  # a stored recording was sent to be read
ACTION_LINK_CREATE = "upload_link_create"
ACTION_LINK_SEND = "upload_link_send"         # object_id: <link>:sent, or <link>:<why it was not>
ACTION_LINK_OFF = "upload_link_off"
# user_id = "client:<link_id>"
ACTION_LINK_OPEN = "upload_link_open"
ACTION_LINK_CONSENT = "upload_link_consent"
# written by the worker, user_id = SYSTEM_USER
ACTION_DOC_EXPIRE = "doc_expire"
ACTION_DOC_PURGE = "doc_purge"
ACTION_CASE_PURGE = "case_purge"

LINK_ACTIVE, LINK_EXPIRED, LINK_OFF = "active", "expired", "off"
LINK_ATTEMPTS_PER_FILE = 5     # rows a link may ever create, refused ones included, per file it may hold
# Emails we send for a lawyer, in 24 hours, failed ones included. A second one
# to the same address within a minute is a double click: it would end the link
# the first email carries. Another address is a typo put right, and goes.
LINK_EMAILS_PER_CASE, LINK_EMAILS_PER_OWNER = 10, 100
LINK_EMAIL_GAP_SEC = 60

# slice 4
BRIEF_QUEUED = "queued"
BRIEF_RUNNING = "running"
BRIEF_READY = "ready"
BRIEF_FAILED = "failed"
BRIEF_COLUMNS = (
    "brief_id", "case_id", "version", "status", "job_id", "requested_by", "playbook_id",
    "model_requested", "model_version", "inputs", "brief", "checks", "meta", "error_code", "error_detail",
    "created_at", "started_at", "finished_at", "updated_at",
)
SUGGESTION_PENDING = "pending"
SUGGESTION_APPROVED = "approved"
SUGGESTION_REJECTED = "rejected"
SUGGESTION_CLOSED = "closed"          # was pending; the latest brief no longer raises it
SUGGESTION_STATUSES = (SUGGESTION_PENDING, SUGGESTION_APPROVED, SUGGESTION_REJECTED, SUGGESTION_CLOSED)
KIND_CONFLICT = "conflict"
SUGGESTION_COLUMNS = (
    "suggestion_id", "case_id", "brief_id", "kind", "key", "payload", "involves_filing_or_deadline",
    "status", "choice", "decided_by", "decided_role", "decided_at", "decision_note", "created_at", "updated_at",
)
ACTION_BRIEF_REQUEST = "brief_request"
ACTION_BRIEF_VIEW = "brief_view"
ACTION_SUGGESTION_APPROVE = "suggestion_approve"
ACTION_SUGGESTION_REJECT = "suggestion_reject"
ACTION_SUGGESTION_REOPEN = "suggestion_reopen"
SYSTEM_USER = "system"


class CaseLimitError(Exception):
    """``create_document`` refused the upload: ``case_not_active`` |
    ``case_doc_cap`` | ``case_bytes_cap``, and through a client's link also
    ``link_off`` | ``link_file_cap`` | ``link_bytes_cap``."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


def _open_deadline(brief: Optional[dict]) -> Optional[str]:
    """The brief's earliest open deadline as JSON for its own column."""
    d = next_open_deadline((brief or {}).get("deadlines") or [])
    return json.dumps(d) if d else None


def rework_brief(brief: dict, meta: Optional[dict], choices: dict[str, str]) -> dict:
    """A stored brief with the advocate's current choices on its conflicts and its
    deadlines counted again, as of the day the brief was written."""
    from core.case_playbook import load_playbook
    meta = meta or {}
    day = parse_iso_date(meta.get("today")) or india_today()
    playbook = load_playbook(meta.get("matter_type")) if meta.get("playbook_id") else None
    return apply_choices(brief, choices, playbook, day)


def _row_to_job(row: dict) -> dict:
    out = {k: row.get(k) for k in JOB_COLUMNS}
    for k in ("job_id", "case_id", "doc_id"):
        if out.get(k) is not None:
            out[k] = str(out[k])
    for k in ("run_after", "locked_at", "lock_expires_at", "created_at", "updated_at", "finished_at"):
        v = out.get(k)
        if isinstance(v, datetime) and not v.tzinfo:
            out[k] = v.replace(tzinfo=timezone.utc)
    out["history"] = list(out.get("history") or [])
    return out


def _tz(v):
    return v.replace(tzinfo=timezone.utc) if isinstance(v, datetime) and not v.tzinfo else v


def _row_to_brief(row: dict, with_body: bool = True) -> dict:
    out = {k: row.get(k) for k in BRIEF_COLUMNS}
    for k in ("brief_id", "case_id", "job_id"):
        if out.get(k) is not None:
            out[k] = str(out[k])
    for k in ("created_at", "started_at", "finished_at", "updated_at"):
        out[k] = _tz(out.get(k))
    out["inputs"] = dict(out.get("inputs") or {})
    out["checks"] = list(out.get("checks") or [])
    out["meta"] = dict(out.get("meta") or {})
    if not with_body:
        out["brief"] = None
    return out


def _row_to_suggestion(row: dict) -> dict:
    out = {k: row.get(k) for k in SUGGESTION_COLUMNS}
    for k in ("suggestion_id", "case_id", "brief_id"):
        if out.get(k) is not None:
            out[k] = str(out[k])
    for k in ("decided_at", "created_at", "updated_at"):
        out[k] = _tz(out.get(k))
    out["payload"] = dict(out.get("payload") or {})
    out["involves_filing_or_deadline"] = bool(out.get("involves_filing_or_deadline"))
    return out


def _row_to_doc(row: dict) -> dict:
    out = {k: row.get(k) for k in DOC_COLUMNS}
    for k in ("doc_id", "case_id", "duplicate_of", "link_id"):
        if out.get(k) is not None:
            out[k] = str(out[k])
    out["stored"] = bool(out.get("stored"))
    for k in ("created_at", "updated_at", "ready_at"):
        v = out.get(k)
        if isinstance(v, datetime) and not v.tzinfo:
            out[k] = v.replace(tzinfo=timezone.utc)
    return out


def with_speaker_names(recording: dict, names: dict[str, str]) -> dict:
    """``recording`` with the given names on its voices; the others keep theirs."""
    return {**recording, "speakers": [{**s, "name": names.get(s["id"], s.get("name") or "")}
                                      for s in recording.get("speakers") or []]}


LINK_COLUMNS = (
    "link_id", "case_id", "owner_user_id", "from_name", "state", "max_files", "max_bytes", "created_at", "expires_at",
    "first_opened_at", "consent_at", "consent_version", "files_received", "bytes_received", "last_received_at",
    "files_reserved", "bytes_reserved", "sent_to", "sent_at", "send_error",
)


def _row_to_link(row: dict) -> dict:
    out = {k: row.get(k) for k in LINK_COLUMNS}
    for k in ("link_id", "case_id"):
        out[k] = str(out[k])
    for k in ("files_received", "bytes_received", "files_reserved", "bytes_reserved", "max_files", "max_bytes"):
        out[k] = int(out[k] or 0)
    for k in ("created_at", "expires_at", "first_opened_at", "consent_at", "last_received_at", "sent_at"):
        out[k] = _tz(out[k])
    return out


class CaseStore:
    """PostgreSQL-backed store. One instance per process (see ``get_case_store``)."""

    def __init__(self, postgres_url: str, schema: Optional[str] = None,
                 min_size: int = 1, max_size: int = 8):
        if not postgres_url:
            raise RuntimeError("CaseStore requires POSTGRES_URL (the case workspace is Postgres-only)")
        self._url = postgres_url
        self._schema = schema          # tests: isolate in a throwaway schema
        self._min_size = min_size
        self._max_size = max_size
        self._pool = None
        self._pool_lock = threading.Lock()
        self._schema_ok = False
        self._schema_lock = threading.Lock()

    # ------------------------------------------------------------------ pool

    def _configure_conn(self, conn) -> None:
        from psycopg.rows import dict_row
        conn.row_factory = dict_row
        if self._schema:
            conn.execute(f'SET search_path TO "{self._schema}", public')
            conn.commit()

    def _get_pool(self):
        if self._pool is None:
            with self._pool_lock:
                if self._pool is None:
                    from psycopg_pool import ConnectionPool
                    self._pool = ConnectionPool(
                        conninfo=self._url, min_size=self._min_size, max_size=self._max_size,
                        open=True, timeout=10.0, configure=self._configure_conn,
                    )
                    log.info("Case-store pool initialised", schema=self._schema or "public")
        return self._pool

    def close(self) -> None:
        if self._pool is not None:
            try:
                self._pool.close()
            except Exception as e:  # pragma: no cover - shutdown noise
                log.warning("Case-store pool close failed", error=short_err(e))
            self._pool = None

    # ---------------------------------------------------------------- schema

    def ensure_schema(self) -> None:
        """Apply any migration newer than the recorded version. Safe to call
        from many processes: a transaction-scoped advisory lock serialises it."""
        if self._schema_ok:
            return
        with self._schema_lock:
            if self._schema_ok:
                return
            with self._get_pool().connection() as conn:
                conn.execute("SELECT pg_advisory_xact_lock(hashtext('lawtech.case_schema'))")
                conn.execute("""CREATE TABLE IF NOT EXISTS case_schema_version (
                                    version    INTEGER PRIMARY KEY,
                                    applied_at TIMESTAMPTZ NOT NULL DEFAULT now())""")
                row = conn.execute("SELECT COALESCE(MAX(version), 0) AS v FROM case_schema_version").fetchone()
                current = int(row["v"]) if row else 0
                applied = []
                for version, statements in MIGRATIONS:
                    if version <= current:
                        continue
                    for stmt in statements:
                        conn.execute(stmt)
                    conn.execute("INSERT INTO case_schema_version (version) VALUES (%s)", (version,))
                    applied.append(version)
                conn.commit()
            self._schema_ok = True
            if applied:
                log.info("Case schema migrated", applied=applied, now=SCHEMA_VERSION)

    def schema_version(self) -> int:
        self.ensure_schema()
        with self._get_pool().connection() as conn:
            row = conn.execute("SELECT COALESCE(MAX(version), 0) AS v FROM case_schema_version").fetchone()
            return int(row["v"]) if row else 0

    # ----------------------------------------------------------------- cases

    def _create_case_sync(self, owner_user_id: str, data: dict) -> dict:
        self.ensure_schema()
        case_id = uuid.uuid4()
        cols = ["case_id", "owner_user_id"] + [c for c in CASE_EDITABLE if c in data]
        vals: list[Any] = [case_id, owner_user_id] + [data[c] for c in CASE_EDITABLE if c in data]
        placeholders = ", ".join(["%s"] * len(cols))
        with self._get_pool().connection() as conn:
            row = conn.execute(
                f"INSERT INTO cases ({', '.join(cols)}) VALUES ({placeholders}) RETURNING *",
                vals,
            ).fetchone()
            conn.commit()
        log.info("Case created", case=str(case_id)[:8], user=owner_user_id[:8])
        return _row_to_case(row)

    async def create_case(self, owner_user_id: str, data: dict) -> dict:
        return await asyncio.to_thread(self._create_case_sync, owner_user_id, data)

    # One row per case with what the list screen shows. ``open_deadline`` is kept
    # on the brief row (written with it), so no brief body is read here.
    _LIST_SQL = """
        WITH base AS (
            SELECT c.*, d.processing, d.failed, lb.brief_id AS b_id, lb.version AS b_version,
                   lb.status AS b_status, lb.finished_at AS b_finished, rb.brief_id AS ready_id,
                   rb.open_deadline, s.missing, s.conflicts, s.pending
              FROM cases c
              CROSS JOIN LATERAL (
                   SELECT COUNT(*) FILTER (WHERE status IN ('queued','processing')) AS processing,
                          COUNT(*) FILTER (WHERE status = 'failed') AS failed
                     FROM case_documents WHERE case_id = c.case_id AND status <> 'deleted') d
              LEFT JOIN LATERAL (
                   SELECT brief_id, version, status, finished_at FROM case_briefs
                    WHERE case_id = c.case_id ORDER BY version DESC LIMIT 1) lb ON TRUE
              LEFT JOIN LATERAL (
                   SELECT brief_id, open_deadline FROM case_briefs
                    WHERE case_id = c.case_id AND status = 'ready' ORDER BY version DESC LIMIT 1) rb ON TRUE
              CROSS JOIN LATERAL (
                   SELECT COUNT(*) FILTER (WHERE kind = 'missing_document') AS missing,
                          COUNT(*) FILTER (WHERE kind = 'conflict') AS conflicts, COUNT(*) AS pending
                     FROM case_suggestions WHERE case_id = c.case_id AND status = 'pending') s
             WHERE c.owner_user_id = %(owner)s AND c.status <> 'deleted'
               AND (%(matter)s::text IS NULL OR c.matter_type = %(matter)s)
               AND (%(like)s::text IS NULL OR c.title ILIKE %(like)s OR c.client_name ILIKE %(like)s
                    OR c.opposite_party ILIKE %(like)s OR c.case_number ILIKE %(like)s
                    OR (%(cnr)s::text IS NOT NULL AND c.cnr LIKE %(cnr)s))
        ), seen AS (
            SELECT *,
                   (missing > 0 OR conflicts > 0 OR failed > 0
                    OR (open_deadline->>'date') <= %(soon)s) IS TRUE AS attention,
                   (processing > 0 OR b_status IN ('queued','running')) IS TRUE AS is_processing,
                   ready_id IS NOT NULL AS is_ready
              FROM base
        )"""
    _VIEW_WHERE = {
        None: "TRUE",
        "active": "status = 'active'",
        "archived": "status = 'archived'",
        "needs_attention": "status = 'active' AND attention",
        "processing": "status = 'active' AND is_processing",
        "brief_ready": "status = 'active' AND is_ready",
    }

    def _list_cases_sync(self, owner_user_id: str, limit: int, offset: int, view: Optional[str] = None,
                         q: Optional[str] = None, matter_type: Optional[str] = None,
                         today: Optional[date] = None) -> tuple[list[dict], int, dict]:
        self.ensure_schema()
        today = today or india_today()
        where = self._VIEW_WHERE[view]
        params = {"owner": owner_user_id, "matter": matter_type or None, "like": like_pattern(q),
                  "cnr": cnr_pattern(q), "soon": (today + timedelta(days=ATTENTION_DAYS)).isoformat(),
                  "limit": int(limit), "offset": int(offset)}
        with self._get_pool().connection() as conn:
            n = conn.execute(
                self._LIST_SQL + " SELECT " + ", ".join(
                    f"COUNT(*) FILTER (WHERE {cond}) AS {name}" for name, cond in self._VIEW_WHERE.items() if name)
                + f", COUNT(*) FILTER (WHERE {where}) AS wanted FROM seen", params).fetchone()
            rows = conn.execute(
                self._LIST_SQL + f""" SELECT * FROM seen WHERE {where}
                    ORDER BY updated_at DESC, case_id LIMIT %(limit)s OFFSET %(offset)s""", params).fetchall()
        counts = {name: int(n[name]) for name in self._VIEW_WHERE if name}
        return [_row_to_list_item(r, today) for r in rows], int(n["wanted"]), counts

    async def list_cases(self, owner_user_id: str, limit: int = 50, offset: int = 0, view: Optional[str] = None,
                         q: Optional[str] = None, matter_type: Optional[str] = None,
                         today: Optional[date] = None) -> tuple[list[dict], int, dict]:
        return await asyncio.to_thread(self._list_cases_sync, owner_user_id, limit, offset, view, q, matter_type,
                                       today)

    def _get_case_sync(self, case_id: str, owner_user_id: str) -> Optional[dict]:
        cid = _as_uuid(case_id)
        if cid is None:
            return None
        self.ensure_schema()
        with self._get_pool().connection() as conn:
            row = conn.execute(
                "SELECT * FROM cases WHERE case_id = %s AND owner_user_id = %s AND status <> 'deleted'",
                (cid, owner_user_id),
            ).fetchone()
        return _row_to_case(row) if row else None

    async def get_case(self, case_id: str, owner_user_id: str) -> Optional[dict]:
        return await asyncio.to_thread(self._get_case_sync, case_id, owner_user_id)

    def _update_case_sync(self, case_id: str, owner_user_id: str, fields: dict) -> Optional[dict]:
        cid = _as_uuid(case_id)
        if cid is None:
            return None
        self.ensure_schema()
        allowed = {k: v for k, v in fields.items() if k in CASE_EDITABLE or k == "status"}
        if "status" in allowed and allowed["status"] not in ("active", "archived"):
            allowed.pop("status")
        if not allowed:
            return self._get_case_sync(case_id, owner_user_id)
        sets = ", ".join(f"{k} = %s" for k in allowed) + ", updated_at = now()"
        with self._get_pool().connection() as conn:
            row = conn.execute(
                f"""UPDATE cases SET {sets}
                     WHERE case_id = %s AND owner_user_id = %s AND status <> 'deleted'
                     RETURNING *""",
                [*allowed.values(), cid, owner_user_id],
            ).fetchone()
            conn.commit()
        if row:
            log.info("Case updated", case=str(cid)[:8], fields=sorted(allowed))
        return _row_to_case(row) if row else None

    async def update_case(self, case_id: str, owner_user_id: str, fields: dict) -> Optional[dict]:
        return await asyncio.to_thread(self._update_case_sync, case_id, owner_user_id, fields)

    # ----------------------------------------------------------------- audit

    def _record_audit_sync(self, case_id: str, user_id: str, action: str,
                           object_id: Optional[str], request_id: Optional[str]) -> None:
        cid = _as_uuid(case_id)
        if cid is None:
            return
        self.ensure_schema()
        with self._get_pool().connection() as conn:
            conn.execute(
                """INSERT INTO case_audit (case_id, user_id, action, object_id, request_id)
                   VALUES (%s, %s, %s, %s, %s)""",
                (cid, user_id, action, object_id, request_id),
            )
            conn.commit()

    async def record_audit(self, case_id: str, user_id: str, action: str,
                           object_id: Optional[str] = None, request_id: Optional[str] = None) -> None:
        try:
            await asyncio.to_thread(self._record_audit_sync, case_id, user_id, action, object_id, request_id)
        except Exception as e:  # audit must never fail the request
            log.warning("Audit write failed", action=action, error=short_err(e))

    def _record_view_sync(self, case_id: str, user_id: str, request_id: Optional[str],
                          window_sec: int) -> bool:
        """Insert a case_view row unless one exists for (case, user) inside the window.
        Status polling therefore writes at most one row per window."""
        cid = _as_uuid(case_id)
        if cid is None:
            return False
        self.ensure_schema()
        with self._get_pool().connection() as conn:
            row = conn.execute(
                """INSERT INTO case_audit (case_id, user_id, action, object_id, request_id)
                   SELECT %s, %s, 'case_view', NULL, %s
                    WHERE NOT EXISTS (
                        SELECT 1 FROM case_audit
                         WHERE case_id = %s AND user_id = %s AND action = 'case_view'
                           AND at > now() - (%s * interval '1 second'))
                   RETURNING audit_id""",
                (cid, user_id, request_id, cid, user_id, int(window_sec)),
            ).fetchone()
            conn.commit()
        return row is not None

    async def record_view(self, case_id: str, user_id: str, request_id: Optional[str],
                          window_sec: int) -> bool:
        try:
            return await asyncio.to_thread(self._record_view_sync, case_id, user_id, request_id, window_sec)
        except Exception as e:
            log.warning("Audit view write failed", error=short_err(e))
            return False


    # ------------------------------------------------------------- documents

    def _create_document_sync(self, case_id: str, owner_user_id: str, doc_id: str, fields: dict,
                              max_docs: int, max_bytes: int) -> Optional[dict]:
        """Reserve a document row (status ``uploading``) under the case lock so
        the per-case caps hold under concurrent presigns."""
        cid, did = _as_uuid(case_id), _as_uuid(doc_id)
        if cid is None or did is None:
            return None
        self.ensure_schema()
        with self._get_pool().connection() as conn:
            case = conn.execute(
                """SELECT status FROM cases
                    WHERE case_id = %s AND owner_user_id = %s AND status <> 'deleted' FOR UPDATE""",
                (cid, owner_user_id),
            ).fetchone()
            if case is None:
                conn.rollback()
                return None
            if case["status"] != "active":
                conn.rollback()
                raise CaseLimitError("case_not_active")
            # in-flight uploads hold a slot too, so a burst of presigns cannot pass the cap
            agg = conn.execute(
                """SELECT COUNT(*) AS n, COALESCE(SUM(size_bytes), 0) AS b
                     FROM case_documents WHERE case_id = %s AND (status = %s OR stored)""",
                (cid, DOC_UPLOADING),
            ).fetchone()
            if int(agg["n"]) >= int(max_docs):
                conn.rollback()
                raise CaseLimitError("case_doc_cap")
            if int(agg["b"]) + int(fields["size_bytes"]) > int(max_bytes):
                conn.rollback()
                raise CaseLimitError("case_bytes_cap")
            link = _as_uuid(fields["link_id"]) if fields.get("link_id") else None
            if link is not None:
                refused = self._link_refuses(conn, link, cid, int(fields["size_bytes"]))
                if refused:
                    conn.rollback()
                    raise CaseLimitError(refused)
            row = conn.execute(
                """INSERT INTO case_documents
                       (doc_id, case_id, owner_user_id, filename, ext, declared_mime, size_bytes,
                        client_sha256, s3_key, source, link_id, status)
                   VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) RETURNING *""",
                (did, cid, owner_user_id, fields["filename"], fields["ext"],
                 fields.get("declared_mime", "") or "", int(fields["size_bytes"]),
                 fields.get("client_sha256") or None, fields["s3_key"],
                 fields.get("source", "lawyer") or "lawyer", link, DOC_UPLOADING),
            ).fetchone()
            conn.commit()
        log.info("Document presigned", case=str(cid)[:8], doc=str(did)[:8], bytes=int(fields["size_bytes"]))
        return _row_to_doc(row)

    async def create_document(self, case_id: str, owner_user_id: str, doc_id: str, fields: dict,
                              max_docs: int, max_bytes: int) -> Optional[dict]:
        return await asyncio.to_thread(self._create_document_sync, case_id, owner_user_id, doc_id,
                                       fields, max_docs, max_bytes)

    def _get_document_sync(self, case_id: str, doc_id: str, owner_user_id: str) -> Optional[dict]:
        cid, did = _as_uuid(case_id), _as_uuid(doc_id)
        if cid is None or did is None:
            return None
        self.ensure_schema()
        with self._get_pool().connection() as conn:
            row = conn.execute(
                """SELECT * FROM case_documents
                    WHERE doc_id = %s AND case_id = %s AND owner_user_id = %s AND status <> 'deleted'""",
                (did, cid, owner_user_id),
            ).fetchone()
        return _row_to_doc(row) if row else None

    async def get_document(self, case_id: str, doc_id: str, owner_user_id: str) -> Optional[dict]:
        return await asyncio.to_thread(self._get_document_sync, case_id, doc_id, owner_user_id)

    def _list_documents_sync(self, case_id: str, owner_user_id: str, limit: int, offset: int,
                             status: Optional[str] = None) -> Optional[tuple[list[dict], int, dict]]:
        cid = _as_uuid(case_id)
        if cid is None:
            return None
        self.ensure_schema()
        with self._get_pool().connection() as conn:
            owned = conn.execute(
                "SELECT 1 FROM cases WHERE case_id = %s AND owner_user_id = %s AND status <> 'deleted'",
                (cid, owner_user_id),
            ).fetchone()
            if owned is None:
                return None
            counts = {r["status"]: int(r["n"]) for r in conn.execute(
                """SELECT status, COUNT(*) AS n FROM case_documents
                    WHERE case_id = %s AND status <> 'deleted' GROUP BY status""", (cid,)).fetchall()}
            where = "case_id = %s AND owner_user_id = %s AND status <> 'deleted'"
            params: list[Any] = [cid, owner_user_id]
            if status:
                where += " AND status = %s"
                params.append(status)
            total = conn.execute(f"SELECT COUNT(*) AS n FROM case_documents WHERE {where}", params).fetchone()["n"]
            rows = conn.execute(
                f"SELECT * FROM case_documents WHERE {where} ORDER BY created_at, doc_id LIMIT %s OFFSET %s",
                [*params, int(limit), int(offset)],
            ).fetchall()
        return [_row_to_doc(r) for r in rows], int(total), counts

    async def list_documents(self, case_id: str, owner_user_id: str, limit: int = 100, offset: int = 0,
                             status: Optional[str] = None) -> Optional[tuple[list[dict], int, dict]]:
        return await asyncio.to_thread(self._list_documents_sync, case_id, owner_user_id, limit, offset, status)

    def _find_duplicate_sync(self, case_id: str, etag: Optional[str] = None, size: Optional[int] = None,
                             sha256: Optional[str] = None, exclude_doc_id: Optional[str] = None) -> Optional[str]:
        """Earliest candidate in the case with the same content HINT: S3's ETag
        plus size, or a SHA-256 (client-declared or worker-computed). Used for
        ``duplicate_hint`` only; the worker's authoritative check is
        ``find_ready_by_sha256`` (slice 3)."""
        cid = _as_uuid(case_id)
        if cid is None:
            return None
        self.ensure_schema()
        excl = _as_uuid(exclude_doc_id) if exclude_doc_id else None
        with self._get_pool().connection() as conn:
            if etag and size is not None:
                row = conn.execute(
                    """SELECT doc_id FROM case_documents
                        WHERE case_id = %s AND s3_etag = %s AND size_bytes = %s AND status = ANY(%s)
                          AND (%s::uuid IS NULL OR doc_id <> %s)
                        ORDER BY created_at LIMIT 1""",
                    (cid, etag, int(size), list(DOC_DEDUPE_TARGETS), excl, excl),
                ).fetchone()
            elif sha256:
                row = conn.execute(
                    """SELECT doc_id FROM case_documents
                        WHERE case_id = %s AND (sha256 = %s OR client_sha256 = %s) AND status = ANY(%s)
                          AND (%s::uuid IS NULL OR doc_id <> %s)
                        ORDER BY created_at LIMIT 1""",
                    (cid, sha256, sha256, list(DOC_DEDUPE_TARGETS), excl, excl),
                ).fetchone()
            else:
                row = None
        return str(row["doc_id"]) if row else None

    async def find_duplicate(self, case_id: str, *, etag: Optional[str] = None, size: Optional[int] = None,
                             sha256: Optional[str] = None, exclude_doc_id: Optional[str] = None) -> Optional[str]:
        return await asyncio.to_thread(self._find_duplicate_sync, case_id, etag, size, sha256, exclude_doc_id)

    def _finish_complete_sync(self, case_id: str, doc_id: str, owner_user_id: str, *, outcome: str,
                              sniffed_mime: str = "", sse: str = "", version_id: str = "", etag: str = "",
                              error_code: Optional[str] = None, duplicate_of: Optional[str] = None,
                              enqueue_job: bool = False, max_attempts: int = 4) -> Optional[dict]:
        """``uploading`` -> ``outcome`` in one transaction: ``stored`` and the
        counts when the object is accepted, and the ingest job when asked.
        Idempotent: a row that already left ``uploading`` is returned unchanged."""
        cid, did = _as_uuid(case_id), _as_uuid(doc_id)
        if cid is None or did is None:
            return None
        dup = _as_uuid(duplicate_of) if duplicate_of else None
        self.ensure_schema()
        already = False
        with self._get_pool().connection() as conn:
            row = conn.execute(
                """UPDATE case_documents
                      SET status = %s, stored = %s, sniffed_mime = %s, sse = NULLIF(%s, ''),
                          s3_version_id = NULLIF(%s, ''), s3_etag = NULLIF(%s, ''),
                          error_code = %s, duplicate_of = %s, updated_at = now()
                    WHERE doc_id = %s AND case_id = %s AND owner_user_id = %s AND status = %s
                RETURNING *""",
                (outcome, outcome in DOC_STORED, sniffed_mime or "", sse or "", version_id or "",
                 etag or "", error_code, dup, did, cid, owner_user_id, DOC_UPLOADING),
            ).fetchone()
            if row is None:
                conn.rollback()
                already = True
            else:
                if row["stored"]:
                    conn.execute(
                        """UPDATE cases SET doc_count = doc_count + 1, bytes_total = bytes_total + %s,
                                            updated_at = now() WHERE case_id = %s""",
                        (int(row["size_bytes"]), cid),
                    )
                if enqueue_job:
                    conn.execute(
                        """INSERT INTO case_jobs (job_id, case_id, doc_id, type, status, max_attempts)
                           VALUES (%s, %s, %s, %s, 'queued', %s)
                           ON CONFLICT (doc_id, type) WHERE status IN ('queued','running') DO NOTHING""",
                        (uuid.uuid4(), cid, did, JOB_INGEST, int(max_attempts)),
                    )
                conn.commit()
        if already:
            return self._get_document_sync(case_id, doc_id, owner_user_id)
        log.info("Document completed", case=str(cid)[:8], doc=str(did)[:8], outcome=outcome,
                 code=error_code or "", job=bool(enqueue_job))
        return _row_to_doc(row)

    async def finish_complete(self, case_id: str, doc_id: str, owner_user_id: str, *, outcome: str,
                              **kw) -> Optional[dict]:
        return await asyncio.to_thread(
            lambda: self._finish_complete_sync(case_id, doc_id, owner_user_id, outcome=outcome, **kw))

    # --------------------------------------------------- client upload link

    _LINK_SQL = """
        SELECT l.*, u.*,
               CASE WHEN l.revoked_at IS NOT NULL OR c.status <> 'active' THEN 'off'
                    WHEN l.expires_at <= now() THEN 'expired' ELSE 'active' END AS state
          FROM case_upload_links l
          JOIN cases c ON c.case_id = l.case_id
          CROSS JOIN LATERAL (
               SELECT COUNT(*) FILTER (WHERE stored AND status <> 'deleted') AS files_received,
                      COALESCE(SUM(size_bytes) FILTER (WHERE stored AND status <> 'deleted'), 0) AS bytes_received,
                      MAX(created_at) FILTER (WHERE stored AND status <> 'deleted') AS last_received_at,
                      COUNT(*) FILTER (WHERE stored OR status = 'uploading') AS files_reserved,
                      COALESCE(SUM(size_bytes) FILTER (WHERE stored OR status = 'uploading'), 0) AS bytes_reserved,
                      COUNT(*) AS attempts
                 FROM case_documents WHERE link_id = l.link_id) u"""

    def _link_refuses(self, conn, link_id, case_id, size_bytes: int) -> Optional[str]:
        """Checked under the case lock, so the link's own caps hold when the
        client sends many files at once."""
        row = conn.execute(self._LINK_SQL + " WHERE l.link_id = %s AND l.case_id = %s", (link_id, case_id)).fetchone()
        if row is None or row["state"] != LINK_ACTIVE:
            return "link_off"
        if row["files_reserved"] >= row["max_files"] or row["attempts"] >= row["max_files"] * LINK_ATTEMPTS_PER_FILE:
            return "link_file_cap"
        if int(row["bytes_reserved"]) + size_bytes > int(row["max_bytes"]):
            return "link_bytes_cap"
        return None

    def _email_refuses(self, conn, case_id, owner_user_id: str, send_to: str) -> Optional[str]:
        row = conn.execute(
            """SELECT COUNT(*) AS by_owner, COUNT(*) FILTER (WHERE case_id = %(c)s) AS by_case,
                      COALESCE(bool_or(case_id = %(c)s AND sent_to = %(to)s AND send_error IS NULL AND revoked_at IS NULL
                                       AND created_at > now() - %(gap)s * interval '1 second'), FALSE) AS just_sent
                 FROM case_upload_links
                WHERE owner_user_id = %(o)s AND sent_to <> '' AND created_at > now() - interval '1 day'""",
            {"c": case_id, "o": owner_user_id, "to": send_to, "gap": LINK_EMAIL_GAP_SEC}).fetchone()
        if row["just_sent"]:
            return "just_sent"
        if row["by_case"] >= LINK_EMAILS_PER_CASE or row["by_owner"] >= LINK_EMAILS_PER_OWNER:
            return "email_limit"
        return None

    def _create_upload_link_sync(self, case_id: str, owner_user_id: str, token_hash: str, from_name: str,
                                 days: int, max_files: int, max_bytes: int, send_to: str) -> Optional[dict]:
        cid = _as_uuid(case_id)
        if cid is None:
            return None
        self.ensure_schema()
        lid = uuid.uuid4()
        with self._get_pool().connection() as conn:
            case = conn.execute(
                """SELECT status FROM cases
                    WHERE case_id = %s AND owner_user_id = %s AND status <> 'deleted' FOR UPDATE""",
                (cid, owner_user_id)).fetchone()
            if case is None:
                conn.rollback()
                return None
            if case["status"] != "active":
                conn.rollback()
                raise CaseLimitError("case_not_active")
            refused = self._email_refuses(conn, cid, owner_user_id, send_to) if send_to else None
            if refused:
                conn.rollback()
                raise CaseLimitError(refused)
            replaced = conn.execute(
                "UPDATE case_upload_links SET revoked_at = now() WHERE case_id = %s AND revoked_at IS NULL",
                (cid,)).rowcount
            # A client agrees once per case: what they agreed to on an earlier
            # link comes along, with the time they agreed. Two different email
            # addresses may be two people, so the second one is asked; only the
            # link agreed on counts (consent_at >= created_at), or a copied link
            # in between would pass one person's consent on to the other.
            agreed = conn.execute(
                """SELECT consent_at, consent_version, consent_lang FROM case_upload_links
                    WHERE case_id = %(c)s AND consent_at >= created_at
                      AND (sent_to = %(to)s OR sent_to = '' OR %(to)s = '')
                    ORDER BY consent_at DESC LIMIT 1""", {"c": cid, "to": send_to or ""}).fetchone() or {}
            conn.execute(
                """INSERT INTO case_upload_links (link_id, case_id, owner_user_id, token_hash, from_name, max_files,
                                                  max_bytes, sent_to, consent_at, consent_version, consent_lang,
                                                  expires_at)
                   VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, now() + %s * interval '1 day')""",
                (lid, cid, owner_user_id, token_hash, from_name or "", int(max_files), int(max_bytes), send_to or "",
                 agreed.get("consent_at"), agreed.get("consent_version"), agreed.get("consent_lang"), int(days)))
            row = conn.execute(self._LINK_SQL + " WHERE l.link_id = %s", (lid,)).fetchone()
            conn.commit()
        log.info("Upload link created", case=str(cid)[:8], link=str(lid)[:8], replaced=int(replaced))
        return _row_to_link(row)

    async def create_upload_link(self, case_id: str, owner_user_id: str, *, token_hash: str, from_name: str,
                                 days: int, max_files: int, max_bytes: int, send_to: str = "") -> Optional[dict]:
        """``send_to``: the address this link is about to be emailed to. The
        email limits are checked with it, before the old link ends. The new link
        keeps the consent the client gave on an earlier link of this case."""
        return await asyncio.to_thread(self._create_upload_link_sync, case_id, owner_user_id, token_hash, from_name,
                                       days, max_files, max_bytes, send_to)

    def _mark_link_sent_sync(self, link_id: str, error: Optional[str]) -> Optional[dict]:
        lid = _as_uuid(link_id)
        with self._get_pool().connection() as conn:
            conn.execute(
                """UPDATE case_upload_links SET sent_at = CASE WHEN %s::text IS NULL THEN now() END, send_error = %s
                    WHERE link_id = %s""", (error, error, lid))
            row = conn.execute(self._LINK_SQL + " WHERE l.link_id = %s", (lid,)).fetchone()
            conn.commit()
        return _row_to_link(row) if row else None

    async def mark_link_sent(self, link_id: str, *, error: Optional[str] = None) -> Optional[dict]:
        """How emailing the link went: taken by the mail service, or why not."""
        return await asyncio.to_thread(self._mark_link_sent_sync, link_id, error)

    def _get_upload_link_sync(self, case_id: str, owner_user_id: str) -> Optional[dict]:
        cid = _as_uuid(case_id)
        if cid is None:
            return None
        self.ensure_schema()
        with self._get_pool().connection() as conn:
            row = conn.execute(
                self._LINK_SQL + """ WHERE l.case_id = %s AND l.owner_user_id = %s AND c.status <> 'deleted'
                                     ORDER BY l.revoked_at IS NULL DESC, l.created_at DESC LIMIT 1""",
                (cid, owner_user_id)).fetchone()
        return _row_to_link(row) if row else None

    async def get_upload_link(self, case_id: str, owner_user_id: str) -> Optional[dict]:
        return await asyncio.to_thread(self._get_upload_link_sync, case_id, owner_user_id)

    def _close_upload_link_sync(self, case_id: str, owner_user_id: str) -> Optional[dict]:
        cid = _as_uuid(case_id)
        if cid is None:
            return None
        self.ensure_schema()
        with self._get_pool().connection() as conn:
            conn.execute(
                """UPDATE case_upload_links SET revoked_at = now()
                    WHERE case_id = %s AND owner_user_id = %s AND revoked_at IS NULL""", (cid, owner_user_id))
            conn.commit()
        return self._get_upload_link_sync(case_id, owner_user_id)

    async def close_upload_link(self, case_id: str, owner_user_id: str) -> Optional[dict]:
        return await asyncio.to_thread(self._close_upload_link_sync, case_id, owner_user_id)

    def _resolve_upload_link_sync(self, token_hash: str) -> Optional[dict]:
        self.ensure_schema()
        with self._get_pool().connection() as conn:
            row = conn.execute(self._LINK_SQL + " WHERE l.token_hash = %s AND c.status <> 'deleted'",
                               (token_hash,)).fetchone()
        return _row_to_link(row) if row else None

    async def resolve_upload_link(self, token_hash: str) -> Optional[dict]:
        """The link a code belongs to, whatever its state. The only lookup that
        is not scoped by owner: the code is the key."""
        return await asyncio.to_thread(self._resolve_upload_link_sync, token_hash)

    def _open_upload_link_sync(self, link_id: str) -> bool:
        with self._get_pool().connection() as conn:
            row = conn.execute(
                """UPDATE case_upload_links
                      SET first_opened_at = COALESCE(first_opened_at, now()), last_opened_at = now()
                    WHERE link_id = %s RETURNING first_opened_at = last_opened_at AS first""",
                (_as_uuid(link_id),)).fetchone()
            conn.commit()
        return bool(row and row["first"])

    async def open_upload_link(self, link_id: str) -> bool:
        """Note that the page was opened; True the first time."""
        return await asyncio.to_thread(self._open_upload_link_sync, link_id)

    def _consent_upload_link_sync(self, link_id: str, version: str, lang: str) -> None:
        with self._get_pool().connection() as conn:
            conn.execute(
                """UPDATE case_upload_links SET consent_at = now(), consent_version = %s, consent_lang = %s
                    WHERE link_id = %s""", (version, lang, _as_uuid(link_id)))
            conn.commit()

    async def consent_upload_link(self, link_id: str, *, version: str, lang: str) -> None:
        await asyncio.to_thread(self._consent_upload_link_sync, link_id, version, lang)

    def _list_link_documents_sync(self, link_id: str) -> list[dict]:
        with self._get_pool().connection() as conn:
            rows = conn.execute(
                """SELECT * FROM case_documents WHERE link_id = %s AND status <> 'deleted'
                    ORDER BY created_at, doc_id""", (_as_uuid(link_id),)).fetchall()
        return [_row_to_doc(r) for r in rows]

    async def list_link_documents(self, link_id: str) -> list[dict]:
        return await asyncio.to_thread(self._list_link_documents_sync, link_id)

    # ----------------------------------------------------------- soft delete

    def _soft_delete_document_sync(self, case_id: str, doc_id: str, owner_user_id: str,
                                   purge_after_days: int) -> Optional[dict]:
        cid, did = _as_uuid(case_id), _as_uuid(doc_id)
        if cid is None or did is None:
            return None
        self.ensure_schema()
        with self._get_pool().connection() as conn:
            row = conn.execute(
                """WITH old AS (
                       SELECT doc_id, status AS prev_status, size_bytes, stored FROM case_documents
                        WHERE doc_id = %s AND case_id = %s AND owner_user_id = %s AND status <> 'deleted'
                        FOR UPDATE)
                   UPDATE case_documents d
                      SET status = 'deleted', deleted_at = now(), updated_at = now()
                     FROM old WHERE d.doc_id = old.doc_id
                RETURNING d.doc_id, old.prev_status, old.size_bytes, old.stored""",
                (did, cid, owner_user_id),
            ).fetchone()
            if row is None:
                conn.rollback()
                return None
            cancelled = conn.execute(
                """UPDATE case_jobs SET status = 'cancelled', finished_at = now(), updated_at = now()
                    WHERE doc_id = %s AND status = 'queued' AND type <> %s""", (did, JOB_PURGE),
            ).rowcount
            if row["stored"]:
                conn.execute(
                    """UPDATE cases SET doc_count = GREATEST(doc_count - 1, 0),
                                        bytes_total = GREATEST(bytes_total - %s, 0), updated_at = now()
                        WHERE case_id = %s""",
                    (int(row["size_bytes"]), cid),
                )
            conn.execute(
                """INSERT INTO case_jobs (job_id, case_id, doc_id, type, status, priority, run_after)
                   VALUES (%s, %s, %s, %s, 'queued', 200, now() + %s * interval '1 day')""",
                (uuid.uuid4(), cid, did, JOB_PURGE, int(purge_after_days)),
            )
            conn.commit()
        log.info("Document deleted", case=str(cid)[:8], doc=str(did)[:8], jobs_cancelled=int(cancelled))
        return {"doc_id": str(did), "case_id": str(cid), "status": DOC_DELETED,
                "prev_status": row["prev_status"], "jobs_cancelled": int(cancelled)}

    async def soft_delete_document(self, case_id: str, doc_id: str, owner_user_id: str,
                                   purge_after_days: int) -> Optional[dict]:
        return await asyncio.to_thread(self._soft_delete_document_sync, case_id, doc_id, owner_user_id,
                                       purge_after_days)

    def _soft_delete_case_sync(self, case_id: str, owner_user_id: str, purge_after_days: int) -> Optional[dict]:
        cid = _as_uuid(case_id)
        if cid is None:
            return None
        self.ensure_schema()
        with self._get_pool().connection() as conn:
            case = conn.execute(
                """SELECT case_id FROM cases
                    WHERE case_id = %s AND owner_user_id = %s AND status <> 'deleted' FOR UPDATE""",
                (cid, owner_user_id),
            ).fetchone()
            if case is None:
                conn.rollback()
                return None
            docs = conn.execute(
                """UPDATE case_documents SET status = 'deleted', deleted_at = now(), updated_at = now()
                    WHERE case_id = %s AND status <> 'deleted'""", (cid,),
            ).rowcount
            cancelled = conn.execute(
                """UPDATE case_jobs SET status = 'cancelled', finished_at = now(), updated_at = now()
                    WHERE case_id = %s AND status = 'queued' AND type <> %s""", (cid, JOB_PURGE),
            ).rowcount
            conn.execute(
                "UPDATE cases SET status = 'deleted', deleted_at = now(), updated_at = now() WHERE case_id = %s",
                (cid,),
            )
            conn.execute(
                "UPDATE case_upload_links SET revoked_at = now() WHERE case_id = %s AND revoked_at IS NULL", (cid,))
            conn.execute(
                """INSERT INTO case_jobs (job_id, case_id, doc_id, type, status, priority, run_after)
                   VALUES (%s, %s, NULL, %s, 'queued', 200, now() + %s * interval '1 day')""",
                (uuid.uuid4(), cid, JOB_PURGE, int(purge_after_days)),
            )
            conn.commit()
        log.info("Case deleted", case=str(cid)[:8], documents=int(docs), jobs_cancelled=int(cancelled))
        return {"case_id": str(cid), "status": "deleted", "documents": int(docs), "jobs_cancelled": int(cancelled)}

    async def soft_delete_case(self, case_id: str, owner_user_id: str, purge_after_days: int) -> Optional[dict]:
        return await asyncio.to_thread(self._soft_delete_case_sync, case_id, owner_user_id, purge_after_days)

    # ---------------------------------------------------------------- status

    def _case_status_sync(self, case_id: str, owner_user_id: str) -> Optional[dict]:
        cid = _as_uuid(case_id)
        if cid is None:
            return None
        self.ensure_schema()
        with self._get_pool().connection() as conn:
            case = conn.execute(
                """SELECT case_id, status, doc_count, bytes_total, updated_at FROM cases
                    WHERE case_id = %s AND owner_user_id = %s AND status <> 'deleted'""",
                (cid, owner_user_id),
            ).fetchone()
            if case is None:
                return None
            counts = {r["status"]: int(r["n"]) for r in conn.execute(
                """SELECT status, COUNT(*) AS n FROM case_documents
                    WHERE case_id = %s AND status <> 'deleted' GROUP BY status""", (cid,)).fetchall()}
            latest = conn.execute(
                """SELECT brief_id, version, status, finished_at, error_code FROM case_briefs
                    WHERE case_id = %s ORDER BY version DESC LIMIT 1""", (cid,)).fetchone()
            pend = conn.execute(
                """SELECT COUNT(*) AS n FROM case_suggestions WHERE case_id = %s AND status = 'pending'""",
                (cid,)).fetchone()
        updated = case["updated_at"]
        if isinstance(updated, datetime) and not updated.tzinfo:
            updated = updated.replace(tzinfo=timezone.utc)
        brief = None
        if latest:
            brief = {"brief_id": str(latest["brief_id"]), "version": int(latest["version"]),
                     "status": latest["status"], "finished_at": _tz(latest["finished_at"]),
                     "error_code": latest["error_code"]}
        return {
            "case_id": str(cid), "status": case["status"], "doc_count": int(case["doc_count"]),
            "bytes_total": int(case["bytes_total"]), "updated_at": updated, "documents": counts,
            "pending": sum(counts.get(s, 0) for s in (DOC_UPLOADING, DOC_QUEUED, DOC_PROCESSING)),
            "brief": brief, "suggestions_pending": int(pend["n"]) if pend else 0,
        }

    async def case_status(self, case_id: str, owner_user_id: str) -> Optional[dict]:
        return await asyncio.to_thread(self._case_status_sync, case_id, owner_user_id)

    def list_jobs_sync(self, case_id: str, doc_id: Optional[str] = None) -> list[dict]:
        """Queue rows for a case (tests and the slice 3 worker tooling)."""
        cid = _as_uuid(case_id)
        if cid is None:
            return []
        self.ensure_schema()
        where, params = "case_id = %s", [cid]
        if doc_id:
            where += " AND doc_id = %s"
            params.append(_as_uuid(doc_id))
        with self._get_pool().connection() as conn:
            rows = conn.execute(
                f"""SELECT job_id, case_id, doc_id, type, status, priority, attempts, max_attempts, run_after
                      FROM case_jobs WHERE {where} ORDER BY created_at""", params).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            for k in ("job_id", "case_id", "doc_id"):
                if d.get(k) is not None:
                    d[k] = str(d[k])
            out.append(d)
        return out


    # =====================================================================
    # Slice 3: queue (claim / heartbeat / finish), worker-side document
    # transitions, housekeeping, worker rows, purge. All sync: the worker is
    # a plain process. Nothing here is owner-scoped; the worker trusts the
    # job row and re-checks ``doc.case_id == job.case_id``.
    # =====================================================================

    # ----------------------------------------------------------------- jobs

    def claim_job_sync(self, worker_id: str, lock_ttl_s: int,
                       types: Optional[Sequence[str]] = None) -> Optional[dict]:
        """Claim the next runnable job with ``FOR UPDATE SKIP LOCKED`` (the
        only place it is used). Runnable: ``queued`` with ``run_after``
        passed, or ``running`` with an expired lock (dead worker: reclaimed,
        and the lost attempt is written to ``history``). Every claim counts an
        attempt, so a crash loop ends in ``failed``."""
        self.ensure_schema()
        type_list = list(types) if types else None
        with self._get_pool().connection() as conn:
            row = conn.execute(
                """WITH next AS (
                       SELECT job_id FROM case_jobs
                        WHERE ((status = 'queued' AND run_after <= now())
                            OR (status = 'running' AND lock_expires_at < now()))
                          AND (%(types)s::text[] IS NULL OR type = ANY(%(types)s::text[]))
                        ORDER BY priority, run_after
                        FOR UPDATE SKIP LOCKED
                        LIMIT 1)
                   UPDATE case_jobs j
                      SET status = 'running', locked_by = %(worker)s, locked_at = now(),
                          lock_expires_at = now() + %(ttl)s * interval '1 second',
                          attempts = j.attempts + 1, updated_at = now(),
                          history = CASE WHEN j.status = 'running' THEN
                              (CASE WHEN jsonb_array_length(j.history) >= 20 THEN j.history - 0 ELSE j.history END)
                              || jsonb_build_array(jsonb_build_object(
                                     'attempt', j.attempts, 'worker', j.locked_by,
                                     'started', j.locked_at, 'ended', now(),
                                     'outcome', 'lost', 'error_code', 'worker_lost'))
                              ELSE j.history END
                     FROM next WHERE j.job_id = next.job_id
                RETURNING j.*""",
                {"worker": worker_id, "ttl": int(lock_ttl_s), "types": type_list},
            ).fetchone()
            conn.commit()
        if row is None:
            return None
        job = _row_to_job(row)
        log.info("Job claimed", job=job["job_id"][:8], type=job["type"], case=job["case_id"][:8],
                 doc=(job["doc_id"] or "")[:8], attempt=job["attempts"], worker=worker_id)
        return job

    def heartbeat_job_sync(self, job_id: str, worker_id: str, lock_ttl_s: int) -> bool:
        """Extend the lock. ``False`` means the job is no longer this worker's
        (reclaimed after a missed heartbeat, or cancelled): stop working on it."""
        jid = _as_uuid(job_id)
        if jid is None:
            return False
        self.ensure_schema()
        with self._get_pool().connection() as conn:
            n = conn.execute(
                """UPDATE case_jobs SET lock_expires_at = now() + %s * interval '1 second', updated_at = now()
                    WHERE job_id = %s AND locked_by = %s AND status = 'running'""",
                (int(lock_ttl_s), jid, worker_id),
            ).rowcount
            conn.commit()
        return n == 1

    def finish_job_sync(self, job_id: str, worker_id: str, outcome: str, *,
                        error_code: Optional[str] = None, error: Optional[str] = None,
                        retry_in_s: Optional[int] = None, started_at: Optional[datetime] = None) -> bool:
        """Close this worker's attempt. ``outcome``: ``done`` | ``failed`` |
        ``retry`` (back to ``queued`` after ``retry_in_s``) | ``cancelled`` |
        ``release`` (graceful shutdown: back to ``queued`` now, attempt not
        counted). Guarded by ``locked_by``: a late finish from a worker whose
        lock was reclaimed changes nothing and returns ``False``."""
        jid = _as_uuid(job_id)
        if jid is None or outcome not in (JOB_DONE, JOB_FAILED, "retry", JOB_CANCELLED, "release"):
            return False
        self.ensure_schema()
        status = {JOB_DONE: JOB_DONE, JOB_FAILED: JOB_FAILED, "retry": JOB_QUEUED,
                  JOB_CANCELLED: JOB_CANCELLED, "release": JOB_QUEUED}[outcome]
        finished = status in (JOB_DONE, JOB_FAILED, JOB_CANCELLED)
        err_text = (error or "")[:200] or None
        entry = {"worker": worker_id, "started": started_at.isoformat() if started_at else None,
                 "outcome": outcome, "error_code": error_code}
        with self._get_pool().connection() as conn:
            n = conn.execute(
                """UPDATE case_jobs
                      SET status = %(status)s,
                          finished_at = CASE WHEN %(finished)s THEN now() ELSE NULL END,
                          run_after = CASE WHEN %(status)s = 'queued'
                                           THEN now() + %(retry)s * interval '1 second' ELSE run_after END,
                          attempts = CASE WHEN %(outcome)s = 'release' THEN GREATEST(attempts - 1, 0)
                                          ELSE attempts END,
                          locked_by = NULL, locked_at = NULL, lock_expires_at = NULL,
                          last_error_code = %(code)s, last_error = %(err)s, updated_at = now(),
                          history = (CASE WHEN jsonb_array_length(history) >= 20 THEN history - 0 ELSE history END)
                                    || jsonb_build_array(%(entry)s::jsonb
                                         || jsonb_build_object('attempt', attempts, 'ended', now()))
                    WHERE job_id = %(jid)s AND locked_by = %(worker)s AND status = 'running'""",
                {"status": status, "finished": finished, "retry": int(retry_in_s or 0), "outcome": outcome,
                 "code": error_code, "err": err_text, "entry": json.dumps(entry), "jid": jid, "worker": worker_id},
            ).rowcount
            conn.commit()
        if n == 1:
            log.info("Job finished", job=str(jid)[:8], outcome=outcome, code=error_code or "",
                     retry_in_s=int(retry_in_s or 0) if outcome == "retry" else 0)
        else:
            log.warning("Job finish ignored: lock no longer held", job=str(jid)[:8], outcome=outcome,
                        worker=worker_id)
        return n == 1

    def get_job_sync(self, job_id: str) -> Optional[dict]:
        jid = _as_uuid(job_id)
        if jid is None:
            return None
        self.ensure_schema()
        with self._get_pool().connection() as conn:
            row = conn.execute("SELECT * FROM case_jobs WHERE job_id = %s", (jid,)).fetchone()
        return _row_to_job(row) if row else None

    # ---------------------------------------------- documents, worker side

    def get_document_for_job_sync(self, doc_id: str, case_id: str) -> Optional[dict]:
        """The row by ids, whatever its status (the worker decides what a
        ``deleted`` or already-``ready`` row means for its job)."""
        cid, did = _as_uuid(case_id), _as_uuid(doc_id)
        if cid is None or did is None:
            return None
        self.ensure_schema()
        with self._get_pool().connection() as conn:
            row = conn.execute("SELECT * FROM case_documents WHERE doc_id = %s AND case_id = %s",
                               (did, cid)).fetchone()
        return _row_to_doc(row) if row else None

    # ----------------------------------------------------------- recordings

    def _requeue_document_sync(self, case_id: str, doc_id: str, owner_user_id: str,
                               max_attempts: int) -> Optional[dict]:
        """A stored file that was not read (``unsupported``) or could not be
        (``failed``) goes back to the queue with a new ingest job. Any other
        row is returned as it is, so asking twice does nothing twice."""
        cid, did = _as_uuid(case_id), _as_uuid(doc_id)
        if cid is None or did is None:
            return None
        self.ensure_schema()
        with self._get_pool().connection() as conn:
            row = conn.execute(
                """UPDATE case_documents d
                      SET status = %s, error_code = NULL, error_detail = NULL, updated_at = now()
                     FROM cases c
                    WHERE d.doc_id = %s AND d.case_id = %s AND d.owner_user_id = %s AND d.stored
                      AND d.status IN (%s, %s) AND c.case_id = d.case_id AND c.status = 'active'
                RETURNING d.*""",
                (DOC_QUEUED, did, cid, owner_user_id, DOC_UNSUPPORTED, DOC_FAILED)).fetchone()
            if row is not None:
                conn.execute(
                    """INSERT INTO case_jobs (job_id, case_id, doc_id, type, status, max_attempts)
                       VALUES (%s, %s, %s, %s, 'queued', %s)
                       ON CONFLICT (doc_id, type) WHERE status IN ('queued','running') DO NOTHING""",
                    (uuid.uuid4(), cid, did, JOB_INGEST, int(max_attempts)))
            conn.commit()
        if row is None:
            return self._get_document_sync(case_id, doc_id, owner_user_id)
        log.info("Document queued again", case=str(cid)[:8], doc=str(did)[:8])
        return _row_to_doc(row)

    async def requeue_document(self, case_id: str, doc_id: str, owner_user_id: str, *,
                               max_attempts: int) -> Optional[dict]:
        return await asyncio.to_thread(self._requeue_document_sync, case_id, doc_id, owner_user_id, max_attempts)

    def _name_speakers_sync(self, case_id: str, doc_id: str, owner_user_id: str,
                            names: dict[str, str]) -> Optional[dict]:
        cid, did = _as_uuid(case_id), _as_uuid(doc_id)
        if cid is None or did is None:
            return None
        self.ensure_schema()
        with self._get_pool().connection() as conn:
            row = conn.execute(
                """SELECT recording FROM case_documents
                    WHERE doc_id = %s AND case_id = %s AND owner_user_id = %s AND status <> 'deleted' FOR UPDATE""",
                (did, cid, owner_user_id)).fetchone()
            if row is None or not row["recording"]:
                conn.rollback()
                return None
            row = conn.execute(
                """UPDATE case_documents SET recording = %s::jsonb, updated_at = now()
                    WHERE doc_id = %s RETURNING *""",
                (json.dumps(with_speaker_names(row["recording"], names), ensure_ascii=False), did)).fetchone()
            conn.commit()
        return _row_to_doc(row)

    async def name_speakers(self, case_id: str, doc_id: str, owner_user_id: str, names: dict[str, str]) -> Optional[dict]:
        """Put the advocate's names on the voices of one recording; an empty
        name takes it off again. ``None`` when there is no such recording."""
        return await asyncio.to_thread(self._name_speakers_sync, case_id, doc_id, owner_user_id, names)

    def _speaker_names_sync(self, case_id: str, owner_user_id: str) -> list[str]:
        cid = _as_uuid(case_id)
        if cid is None:
            return []
        self.ensure_schema()
        with self._get_pool().connection() as conn:
            rows = conn.execute(
                """SELECT DISTINCT s->>'name' AS name
                     FROM case_documents d, jsonb_array_elements(d.recording->'speakers') s
                    WHERE d.case_id = %s AND d.owner_user_id = %s AND d.status <> 'deleted'
                      AND COALESCE(s->>'name', '') <> '' ORDER BY 1 LIMIT 100""", (cid, owner_user_id)).fetchall()
        return [r["name"] for r in rows]

    async def speaker_names(self, case_id: str, owner_user_id: str) -> list[str]:
        """The names already given in this case, offered for the next recording."""
        return await asyncio.to_thread(self._speaker_names_sync, case_id, owner_user_id)

    def mark_processing_sync(self, doc_id: str, case_id: str) -> bool:
        """``queued`` (or ``processing`` after a reclaim) -> ``processing``.
        ``False`` when the row moved on (deleted, failed, ready): skip the job."""
        cid, did = _as_uuid(case_id), _as_uuid(doc_id)
        if cid is None or did is None:
            return False
        self.ensure_schema()
        with self._get_pool().connection() as conn:
            n = conn.execute(
                """UPDATE case_documents SET status = %s, updated_at = now()
                    WHERE doc_id = %s AND case_id = %s AND status IN (%s, %s)""",
                (DOC_PROCESSING, did, cid, DOC_QUEUED, DOC_PROCESSING),
            ).rowcount
            conn.commit()
        return n == 1

    def find_ready_by_sha256_sync(self, case_id: str, sha256: str, exclude_doc_id: str) -> Optional[str]:
        """The authoritative duplicate check: a ``ready`` sibling in the same
        case whose worker-computed sha256 equals ours. Client hashes and
        ETags never count here."""
        cid, excl = _as_uuid(case_id), _as_uuid(exclude_doc_id)
        if cid is None or not sha256:
            return None
        self.ensure_schema()
        with self._get_pool().connection() as conn:
            row = conn.execute(
                """SELECT doc_id FROM case_documents
                    WHERE case_id = %s AND sha256 = %s AND status = %s AND doc_id <> %s
                    ORDER BY ready_at, created_at LIMIT 1""",
                (cid, sha256.lower(), DOC_READY, excl),
            ).fetchone()
        return str(row["doc_id"]) if row else None

    def finish_document_sync(self, doc_id: str, case_id: str, *, status: str, sha256: Optional[str] = None,
                             error_code: Optional[str] = None, error_detail: Optional[str] = None,
                             duplicate_of: Optional[str] = None, page_count: Optional[int] = None,
                             chars_total: Optional[int] = None, ocr_pages: int = 0,
                             extractor: Optional[str] = None, text_key: Optional[str] = None,
                             meta_key: Optional[str] = None, kind: str = "",
                             kind_confidence: float = 0.0, recording: Optional[dict] = None) -> Optional[dict]:
        """``processing`` -> ``ready`` | ``duplicate`` | ``failed`` | ``queued``
        (transient error, will be retried). Only from ``processing``, so a
        document deleted mid-job is never resurrected."""
        cid, did = _as_uuid(case_id), _as_uuid(doc_id)
        if cid is None or did is None or status not in (DOC_READY, DOC_DUPLICATE, DOC_FAILED, DOC_QUEUED):
            return None
        dup = _as_uuid(duplicate_of) if duplicate_of else None
        self.ensure_schema()
        with self._get_pool().connection() as conn:
            row = conn.execute(
                """UPDATE case_documents
                      SET status = %s, sha256 = COALESCE(%s, sha256), error_code = %s, error_detail = %s,
                          duplicate_of = %s, page_count = %s, chars_total = %s, ocr_pages = %s,
                          extractor = %s, text_key = %s, meta_key = %s,
                          kind = %s, kind_confidence = %s, recording = %s::jsonb,
                          ready_at = CASE WHEN %s = 'ready' THEN now() ELSE ready_at END,
                          updated_at = now()
                    WHERE doc_id = %s AND case_id = %s AND status = %s
                RETURNING *""",
                (status, (sha256 or "").lower() or None, error_code, (error_detail or "")[:200] or None,
                 dup, page_count, chars_total, int(ocr_pages or 0), extractor, text_key, meta_key,
                 kind or "", float(kind_confidence or 0),
                 json.dumps(recording, ensure_ascii=False) if recording else None, status, did, cid, DOC_PROCESSING),
            ).fetchone()
            conn.commit()
        if row is None:
            return None
        log.info("Document finished", case=str(cid)[:8], doc=str(did)[:8], status=status,
                 code=error_code or "", pages=page_count, chars=chars_total, ocr_pages=int(ocr_pages or 0))
        return _row_to_doc(row)

    # ---------------------------------------------------------- housekeeping

    def expire_stale_uploads_sync(self, older_than_hours: int) -> list[dict]:
        """``uploading`` rows older than the window -> ``expired`` (they were
        never counted). Returns their keys so the caller can delete any
        object a browser PUT but never completed."""
        self.ensure_schema()
        with self._get_pool().connection() as conn:
            rows = conn.execute(
                """UPDATE case_documents SET status = %s, updated_at = now()
                    WHERE status = %s AND created_at < now() - %s * interval '1 hour'
                RETURNING doc_id, case_id, s3_key""",
                (DOC_EXPIRED, DOC_UPLOADING, int(older_than_hours)),
            ).fetchall()
            for r in rows:
                conn.execute(
                    "INSERT INTO case_audit (case_id, user_id, action, object_id) VALUES (%s, %s, %s, %s)",
                    (r["case_id"], SYSTEM_USER, ACTION_DOC_EXPIRE, str(r["doc_id"])),
                )
            conn.commit()
        if rows:
            log.info("Stale uploads expired", count=len(rows), older_than_hours=int(older_than_hours))
        return [{"doc_id": str(r["doc_id"]), "case_id": str(r["case_id"]), "s3_key": r["s3_key"]} for r in rows]

    # --------------------------------------------------------------- workers

    def worker_heartbeat_sync(self, worker_id: str, started_at: datetime, current_job_id: Optional[str] = None,
                              done_delta: int = 0, failed_delta: int = 0) -> None:
        self.ensure_schema()
        with self._get_pool().connection() as conn:
            conn.execute(
                """INSERT INTO case_workers (worker_id, started_at, last_seen_at, jobs_done, jobs_failed,
                                             current_job_id)
                   VALUES (%s, %s, now(), %s, %s, %s)
                   ON CONFLICT (worker_id) DO UPDATE
                      SET last_seen_at = now(), stopped_at = NULL,
                          jobs_done = case_workers.jobs_done + EXCLUDED.jobs_done,
                          jobs_failed = case_workers.jobs_failed + EXCLUDED.jobs_failed,
                          current_job_id = EXCLUDED.current_job_id""",
                (worker_id, started_at, int(done_delta), int(failed_delta), _as_uuid(current_job_id or "")),
            )
            conn.commit()

    def worker_stopped_sync(self, worker_id: str) -> None:
        self.ensure_schema()
        with self._get_pool().connection() as conn:
            conn.execute(
                """UPDATE case_workers SET stopped_at = now(), last_seen_at = now(), current_job_id = NULL
                    WHERE worker_id = %s""", (worker_id,))
            conn.commit()

    def prune_workers_sync(self, older_than_days: int = 7) -> int:
        self.ensure_schema()
        with self._get_pool().connection() as conn:
            n = conn.execute("DELETE FROM case_workers WHERE last_seen_at < now() - %s * interval '1 day'",
                             (int(older_than_days),)).rowcount
            conn.commit()
        return int(n)

    def queue_summary_sync(self, stale_after_s: int = 180) -> dict:
        """For ``/pyapi/health``: live workers, age of the newest heartbeat,
        queue depth and how long the oldest runnable job has waited.

        ``queued`` counts jobs that may run now; ``scheduled`` counts queued
        jobs whose ``run_after`` is still ahead (the 7-day purge after a
        delete, a retry in backoff), which are not waiting on any worker."""
        self.ensure_schema()
        with self._get_pool().connection() as conn:
            w = conn.execute(
                """SELECT COUNT(*) FILTER (WHERE stopped_at IS NULL
                                             AND last_seen_at > now() - %s * interval '1 second') AS live,
                          EXTRACT(EPOCH FROM (now() - MAX(last_seen_at) FILTER (WHERE stopped_at IS NULL))) AS age
                     FROM case_workers""", (int(stale_after_s),)).fetchone()
            j = conn.execute(
                """SELECT COUNT(*) FILTER (WHERE status = 'queued' AND run_after <= now()) AS queued,
                          COUNT(*) FILTER (WHERE status = 'queued' AND run_after > now()) AS scheduled,
                          COUNT(*) FILTER (WHERE status = 'running') AS running,
                          EXTRACT(EPOCH FROM (now() - MIN(run_after) FILTER (WHERE status = 'queued'
                                                                             AND run_after <= now()))) AS oldest
                     FROM case_jobs WHERE status IN ('queued', 'running')""").fetchone()
        return {
            "workers_live": int(w["live"] or 0),
            "last_seen_age_s": round(float(w["age"]), 1) if w["age"] is not None else None,
            "queued": int(j["queued"] or 0), "scheduled": int(j["scheduled"] or 0),
            "running": int(j["running"] or 0),
            "oldest_queued_s": round(float(j["oldest"]), 1) if j["oldest"] is not None else None,
        }

    # ----------------------------------------------------------------- purge

    def purge_target_sync(self, case_id: str, doc_id: Optional[str]) -> Optional[dict]:
        """What a purge job may touch. ``None`` unless the row is ``deleted``:
        a purge never runs against a live case or document."""
        cid = _as_uuid(case_id)
        if cid is None:
            return None
        self.ensure_schema()
        with self._get_pool().connection() as conn:
            if doc_id:
                did = _as_uuid(doc_id)
                row = conn.execute(
                    """SELECT doc_id, case_id, status, s3_key, purged_at FROM case_documents
                        WHERE doc_id = %s AND case_id = %s""", (did, cid)).fetchone()
                if row is None or row["status"] != DOC_DELETED:
                    return None
                return {"case_id": str(cid), "doc_id": str(row["doc_id"]), "s3_key": row["s3_key"],
                        "purged_at": row["purged_at"]}
            row = conn.execute("SELECT status, purged_at FROM cases WHERE case_id = %s", (cid,)).fetchone()
            if row is None or row["status"] != DOC_DELETED:
                return None
            return {"case_id": str(cid), "doc_id": None, "s3_key": None, "purged_at": row["purged_at"]}

    def purge_document_row_sync(self, doc_id: str, case_id: str, versions_deleted: int = 0) -> bool:
        """Blank the free text of a tombstoned document row: its filename and
        the names given to the voices of a recording."""
        cid, did = _as_uuid(case_id), _as_uuid(doc_id)
        if cid is None or did is None:
            return False
        self.ensure_schema()
        with self._get_pool().connection() as conn:
            n = conn.execute(
                """UPDATE case_documents SET filename = '', recording = NULL, purged_at = now(), updated_at = now()
                    WHERE doc_id = %s AND case_id = %s AND status = %s""", (did, cid, DOC_DELETED)).rowcount
            if n:
                conn.execute(
                    "INSERT INTO case_audit (case_id, user_id, action, object_id) VALUES (%s, %s, %s, %s)",
                    (cid, SYSTEM_USER, ACTION_DOC_PURGE, f"{did}:{int(versions_deleted)}"))
            conn.commit()
        return n == 1

    def purge_case_rows_sync(self, case_id: str, versions_deleted: int = 0) -> dict:
        """Blank title, client_name, client_email, client_phone, opposite_party, case_number, cnr and
        objective on the tombstoned case, the filename and the voices' names on every tombstoned document."""
        cid = _as_uuid(case_id)
        if cid is None:
            return {"case": 0, "documents": 0, "briefs": 0, "suggestions": 0}
        self.ensure_schema()
        with self._get_pool().connection() as conn:
            c = conn.execute(
                """UPDATE cases SET title = '', client_name = '', client_email = '', client_phone = '',
                                    opposite_party = '', case_number = '', cnr = '', objective = '',
                                    purged_at = now(), updated_at = now()
                    WHERE case_id = %s AND status = %s""", (cid, DOC_DELETED)).rowcount
            d = 0
            if c:
                d = conn.execute(
                    """UPDATE case_documents SET filename = '', recording = NULL, purged_at = now(), updated_at = now()
                        WHERE case_id = %s AND status = %s""", (cid, DOC_DELETED)).rowcount
                b = conn.execute(
                    """UPDATE case_briefs SET brief = NULL, checks = '[]'::jsonb, inputs = '{}'::jsonb,
                                              meta = '{}'::jsonb, open_deadline = NULL, error_detail = NULL,
                                              purged_at = now(),
                                              updated_at = now()
                        WHERE case_id = %s AND purged_at IS NULL""", (cid,)).rowcount
                sg = conn.execute(
                    """UPDATE case_suggestions SET payload = '{}'::jsonb, decision_note = NULL, purged_at = now(),
                                                   updated_at = now()
                        WHERE case_id = %s AND purged_at IS NULL""", (cid,)).rowcount
                conn.execute("UPDATE case_upload_links SET from_name = '', sent_to = '' WHERE case_id = %s", (cid,))
                conn.execute(
                    "INSERT INTO case_audit (case_id, user_id, action, object_id) VALUES (%s, %s, %s, %s)",
                    (cid, SYSTEM_USER, ACTION_CASE_PURGE, f"{cid}:{int(versions_deleted)}"))
            else:
                b = sg = 0
            conn.commit()
        return {"case": int(c), "documents": int(d), "briefs": int(b), "suggestions": int(sg)}

    # ------------------------------------------------------- briefs (slice 4)

    def _request_brief_sync(self, case_id: str, owner_user_id: str, *, max_attempts: int) -> Optional[dict]:
        """Next brief version as ``queued`` plus its ``brief`` job, in one
        transaction. The case row is locked so two requests cannot both pass
        the in-flight check; the partial unique index on ``case_jobs`` is the
        second guard. Raises ``CaseLimitError`` with ``case_not_active``,
        ``no_ready_documents`` or ``brief_in_progress``."""
        import psycopg
        cid = _as_uuid(case_id)
        if cid is None:
            return None
        self.ensure_schema()
        with self._get_pool().connection() as conn:
            case = conn.execute(
                """SELECT case_id, status FROM cases
                    WHERE case_id = %s AND owner_user_id = %s AND status <> 'deleted' FOR UPDATE""",
                (cid, owner_user_id)).fetchone()
            if case is None:
                conn.rollback()
                return None
            if case["status"] != "active":
                conn.rollback()
                raise CaseLimitError("case_not_active")
            docs = conn.execute(
                """SELECT doc_id, status, text_key FROM case_documents
                    WHERE case_id = %s AND status <> 'deleted' ORDER BY created_at""", (cid,)).fetchall()
            ready = [str(d["doc_id"]) for d in docs if d["status"] == DOC_READY and d["text_key"]]
            if not ready:
                conn.rollback()
                raise CaseLimitError("no_ready_documents")
            active = conn.execute(
                """SELECT 1 FROM case_briefs WHERE case_id = %s AND status IN ('queued','running')
                    UNION ALL
                   SELECT 1 FROM case_jobs WHERE case_id = %s AND type = %s AND status IN ('queued','running')
                   LIMIT 1""",
                (cid, cid, JOB_BRIEF)).fetchone()
            if active:
                conn.rollback()
                raise CaseLimitError("brief_in_progress")
            version = int(conn.execute(
                "SELECT COALESCE(MAX(version), 0) + 1 AS v FROM case_briefs WHERE case_id = %s", (cid,)
            ).fetchone()["v"])
            bid, jid = uuid.uuid4(), uuid.uuid4()
            inputs = {"documents": [{"doc_id": str(d["doc_id"]), "status": d["status"]} for d in docs],
                      "ready": len(ready)}
            try:
                conn.execute(
                    """INSERT INTO case_jobs (job_id, case_id, doc_id, type, status, priority, max_attempts)
                       VALUES (%s, %s, NULL, %s, 'queued', 50, %s)""",
                    (jid, cid, JOB_BRIEF, int(max_attempts)))
                row = conn.execute(
                    """INSERT INTO case_briefs (brief_id, case_id, owner_user_id, version, status, job_id,
                                                requested_by, inputs)
                       VALUES (%s, %s, %s, %s, 'queued', %s, %s, %s) RETURNING *""",
                    (bid, cid, owner_user_id, version, jid, owner_user_id, json.dumps(inputs))).fetchone()
                conn.commit()
            except psycopg.errors.UniqueViolation:
                conn.rollback()
                raise CaseLimitError("brief_in_progress")
        log.info("Brief requested", case=str(cid)[:8], brief=str(bid)[:8], version=version, ready_docs=len(ready))
        return _row_to_brief(row)

    async def request_brief(self, case_id: str, owner_user_id: str, *, max_attempts: int) -> Optional[dict]:
        return await asyncio.to_thread(
            lambda: self._request_brief_sync(case_id, owner_user_id, max_attempts=max_attempts))

    def _get_brief_sync(self, case_id: str, owner_user_id: str, brief_id: Optional[str] = None) -> Optional[dict]:
        cid = _as_uuid(case_id)
        if cid is None:
            return None
        bid = _as_uuid(brief_id) if brief_id else None
        if brief_id and bid is None:
            return None
        self.ensure_schema()
        with self._get_pool().connection() as conn:
            if bid is None:
                row = conn.execute(
                    """SELECT b.* FROM case_briefs b JOIN cases c ON c.case_id = b.case_id
                        WHERE b.case_id = %s AND c.owner_user_id = %s AND c.status <> 'deleted'
                        ORDER BY b.version DESC LIMIT 1""", (cid, owner_user_id)).fetchone()
            else:
                row = conn.execute(
                    """SELECT b.* FROM case_briefs b JOIN cases c ON c.case_id = b.case_id
                        WHERE b.brief_id = %s AND b.case_id = %s AND c.owner_user_id = %s AND c.status <> 'deleted'""",
                    (bid, cid, owner_user_id)).fetchone()
        return _row_to_brief(row) if row else None

    async def get_brief(self, case_id: str, owner_user_id: str, brief_id: Optional[str] = None) -> Optional[dict]:
        return await asyncio.to_thread(self._get_brief_sync, case_id, owner_user_id, brief_id)

    def _list_briefs_sync(self, case_id: str, owner_user_id: str, limit: int) -> Optional[list[dict]]:
        if self._get_case_sync(case_id, owner_user_id) is None:
            return None
        cid = _as_uuid(case_id)
        with self._get_pool().connection() as conn:
            rows = conn.execute(
                """SELECT * FROM case_briefs WHERE case_id = %s ORDER BY version DESC LIMIT %s""",
                (cid, int(limit))).fetchall()
        return [_row_to_brief(r, with_body=False) for r in rows]

    async def list_briefs(self, case_id: str, owner_user_id: str, limit: int = 20) -> Optional[list[dict]]:
        return await asyncio.to_thread(self._list_briefs_sync, case_id, owner_user_id, limit)

    # worker side ------------------------------------------------------------

    def brief_for_job_sync(self, job_id: str) -> Optional[str]:
        jid = _as_uuid(job_id)
        if jid is None:
            return None
        self.ensure_schema()
        with self._get_pool().connection() as conn:
            row = conn.execute("SELECT brief_id FROM case_briefs WHERE job_id = %s", (jid,)).fetchone()
        return str(row["brief_id"]) if row else None

    def brief_inputs_sync(self, case_id: str, brief_id: str) -> Optional[dict]:
        """The case row and its live documents for the brief job (no owner
        scoping: the job was created by the owner's request)."""
        cid, bid = _as_uuid(case_id), _as_uuid(brief_id)
        if cid is None or bid is None:
            return None
        self.ensure_schema()
        with self._get_pool().connection() as conn:
            b = conn.execute("SELECT brief_id FROM case_briefs WHERE brief_id = %s AND case_id = %s",
                             (bid, cid)).fetchone()
            if b is None:
                return None
            case = conn.execute("SELECT * FROM cases WHERE case_id = %s", (cid,)).fetchone()
            if case is None:
                return None
            docs = conn.execute(
                """SELECT * FROM case_documents WHERE case_id = %s AND status <> 'deleted' ORDER BY created_at""",
                (cid,)).fetchall()
        return {"case": _row_to_case(case), "documents": [_row_to_doc(d) for d in docs]}

    def mark_brief_running_sync(self, brief_id: str, case_id: str, job_id: Optional[str] = None) -> bool:
        cid, bid = _as_uuid(case_id), _as_uuid(brief_id)
        if cid is None or bid is None:
            return False
        self.ensure_schema()
        with self._get_pool().connection() as conn:
            n = conn.execute(
                """UPDATE case_briefs SET status = 'running', started_at = COALESCE(started_at, now()),
                                          job_id = COALESCE(%s, job_id), updated_at = now()
                    WHERE brief_id = %s AND case_id = %s AND status IN ('queued','running')""",
                (_as_uuid(job_id) if job_id else None, bid, cid)).rowcount
            conn.commit()
        return n == 1

    def finish_brief_sync(self, brief_id: str, case_id: str, *, status: str, brief: Optional[dict] = None,
                          checks: Optional[list] = None, meta: Optional[dict] = None,
                          error_code: Optional[str] = None, error_detail: Optional[str] = None) -> bool:
        if status not in (BRIEF_READY, BRIEF_FAILED):
            return False
        cid, bid = _as_uuid(case_id), _as_uuid(brief_id)
        if cid is None or bid is None:
            return False
        meta = dict(meta or {})
        self.ensure_schema()
        with self._get_pool().connection() as conn:
            n = conn.execute(
                """UPDATE case_briefs
                      SET status = %s, brief = %s, checks = %s, meta = %s,
                          playbook_id = COALESCE(%s, playbook_id), model_requested = COALESCE(%s, model_requested),
                          model_version = COALESCE(%s, model_version),
                          error_code = %s, error_detail = %s, open_deadline = %s, finished_at = now(),
                          updated_at = now()
                    WHERE brief_id = %s AND case_id = %s AND status IN ('queued','running')""",
                (status, json.dumps(brief) if brief is not None else None, json.dumps(checks or []),
                 json.dumps(meta, default=str), meta.get("playbook_id"), meta.get("model_requested"),
                 meta.get("model_version"), error_code, (error_detail or "")[:200] or None, _open_deadline(brief),
                 bid, cid)).rowcount
            conn.commit()
        log.info("Brief finished", case=str(cid)[:8], brief=str(bid)[:8], status=status, code=error_code or "")
        return n == 1

    def upsert_suggestions_sync(self, case_id: str, brief_id: str, suggestions: list[dict]) -> int:
        """One row per (case, key). A key seen before keeps its decision; only
        the payload and the brief that last proposed it move. A pending row this
        brief did not raise again is ``closed`` (a missing paper that has since
        arrived, a question the papers now answer) and opens again if a later
        brief raises it. Returns new rows."""
        cid, bid = _as_uuid(case_id), _as_uuid(brief_id)
        if cid is None or bid is None:
            return 0
        self.ensure_schema()
        new = 0
        with self._get_pool().connection() as conn:
            for sg in suggestions:
                row = conn.execute(
                    """INSERT INTO case_suggestions (suggestion_id, case_id, brief_id, kind, key, payload,
                                                     involves_filing_or_deadline, status)
                       VALUES (%s, %s, %s, %s, %s, %s, %s, 'pending')
                       ON CONFLICT (case_id, key) DO UPDATE
                          SET payload = EXCLUDED.payload, brief_id = EXCLUDED.brief_id,
                              involves_filing_or_deadline = EXCLUDED.involves_filing_or_deadline,
                              status = CASE WHEN case_suggestions.status = 'closed' THEN 'pending'
                                            ELSE case_suggestions.status END,
                              updated_at = now()
                       RETURNING (xmax = 0) AS inserted""",
                    (uuid.uuid4(), cid, bid, sg["kind"], sg["key"], json.dumps(sg.get("payload") or {}),
                     bool(sg.get("involves_filing_or_deadline")))).fetchone()
                new += 1 if row and row["inserted"] else 0
            conn.execute(
                """UPDATE case_suggestions SET status = 'closed', updated_at = now()
                    WHERE case_id = %s AND status = 'pending' AND brief_id <> %s""", (cid, bid))
            conn.commit()
        return new

    def conflict_choices_sync(self, case_id: str) -> dict[str, str]:
        """Conflict key -> the advocate's choice, for every conflict decided so far."""
        cid = _as_uuid(case_id)
        if cid is None:
            return {}
        self.ensure_schema()
        with self._get_pool().connection() as conn:
            return self._choices(conn, cid)

    @staticmethod
    def _choices(conn, cid) -> dict[str, str]:
        rows = conn.execute(
            """SELECT key, choice FROM case_suggestions
                WHERE case_id = %s AND kind = %s AND status = 'approved' AND choice IS NOT NULL""",
            (cid, KIND_CONFLICT)).fetchall()
        return {r["key"]: r["choice"] for r in rows}

    # suggestions, owner side -------------------------------------------------

    def _list_suggestions_sync(self, case_id: str, owner_user_id: str, status: Optional[str],
                               kind: Optional[str]) -> Optional[list[dict]]:
        if self._get_case_sync(case_id, owner_user_id) is None:
            return None
        cid = _as_uuid(case_id)
        with self._get_pool().connection() as conn:
            rows = conn.execute(
                """SELECT * FROM case_suggestions
                    WHERE case_id = %s AND (%s::text IS NULL OR status = %s) AND (%s::text IS NULL OR kind = %s)
                    ORDER BY seq""",
                (cid, status, status, kind, kind)).fetchall()
        return [_row_to_suggestion(r) for r in rows]

    async def list_suggestions(self, case_id: str, owner_user_id: str, status: Optional[str] = None,
                               kind: Optional[str] = None) -> Optional[list[dict]]:
        return await asyncio.to_thread(self._list_suggestions_sync, case_id, owner_user_id, status, kind)

    def _get_suggestion_sync(self, case_id: str, suggestion_id: str, owner_user_id: str) -> Optional[dict]:
        cid, sid = _as_uuid(case_id), _as_uuid(suggestion_id)
        if cid is None or sid is None:
            return None
        self.ensure_schema()
        with self._get_pool().connection() as conn:
            row = conn.execute(
                """SELECT s.* FROM case_suggestions s JOIN cases c ON c.case_id = s.case_id
                    WHERE s.suggestion_id = %s AND s.case_id = %s AND c.owner_user_id = %s AND c.status <> 'deleted'""",
                (sid, cid, owner_user_id)).fetchone()
        return _row_to_suggestion(row) if row else None

    async def get_suggestion(self, case_id: str, suggestion_id: str, owner_user_id: str) -> Optional[dict]:
        return await asyncio.to_thread(self._get_suggestion_sync, case_id, suggestion_id, owner_user_id)

    def _decide_suggestion_sync(self, case_id: str, suggestion_id: str, owner_user_id: str, *, status: str,
                                decided_by: Optional[str], decided_role: Optional[str] = None,
                                note: Optional[str] = None, choice: Optional[str] = None) -> Optional[dict]:
        """Record a decision, or take it back (``pending``). A decision on a
        conflict also counts the latest brief's deadlines again, in the same
        transaction, so the brief never shows a date the advocate has dropped."""
        if status not in (SUGGESTION_APPROVED, SUGGESTION_REJECTED, SUGGESTION_PENDING):
            return None
        cid, sid = _as_uuid(case_id), _as_uuid(suggestion_id)
        if cid is None or sid is None:
            return None
        self.ensure_schema()
        with self._get_pool().connection() as conn:
            row = conn.execute(
                """UPDATE case_suggestions s
                      SET status = %s, decided_by = %s, decided_role = %s,
                          decided_at = CASE WHEN %s THEN NULL ELSE now() END,
                          decision_note = %s, choice = CASE WHEN s.kind = 'conflict' THEN %s::text END,
                          updated_at = now()
                     FROM cases c
                    WHERE s.suggestion_id = %s AND s.case_id = %s AND c.case_id = s.case_id
                      AND c.owner_user_id = %s AND c.status <> 'deleted'
                RETURNING s.*""",
                (status, decided_by, decided_role, status == SUGGESTION_PENDING, (note or "")[:500] or None,
                 choice, sid, cid, owner_user_id)).fetchone()
            if row and row["kind"] == KIND_CONFLICT:
                self._rework_latest_brief(conn, cid)
            conn.commit()
        if row:
            log.info("Suggestion decided", case=str(cid)[:8], suggestion=str(sid)[:8], status=status)
        return _row_to_suggestion(row) if row else None

    async def decide_suggestion(self, case_id: str, suggestion_id: str, owner_user_id: str, *, status: str,
                                decided_by: Optional[str], decided_role: Optional[str] = None,
                                note: Optional[str] = None, choice: Optional[str] = None) -> Optional[dict]:
        return await asyncio.to_thread(
            lambda: self._decide_suggestion_sync(case_id, suggestion_id, owner_user_id, status=status,
                                                 decided_by=decided_by, decided_role=decided_role, note=note,
                                                 choice=choice))

    def _rework_latest_brief(self, conn, cid) -> None:
        row = conn.execute(
            """SELECT b.brief_id, b.brief, b.meta, c.matter_type FROM case_briefs b JOIN cases c ON c.case_id = b.case_id
                WHERE b.case_id = %s AND b.status = 'ready' AND b.brief IS NOT NULL
                ORDER BY b.version DESC LIMIT 1 FOR UPDATE OF b""", (cid,)).fetchone()
        if not row:
            return
        brief = rework_brief(row["brief"], row["meta"], self._choices(conn, cid))
        conn.execute("UPDATE case_briefs SET brief = %s, open_deadline = %s, updated_at = now() WHERE brief_id = %s",
                     (json.dumps(brief), _open_deadline(brief), row["brief_id"]))

    def case_document_keys_sync(self, case_id: str) -> list[str]:
        """Raw keys of every document row of a case (any status), for a
        case-level purge that must not rely on a listing alone."""
        cid = _as_uuid(case_id)
        if cid is None:
            return []
        self.ensure_schema()
        with self._get_pool().connection() as conn:
            rows = conn.execute("SELECT s3_key FROM case_documents WHERE case_id = %s", (cid,)).fetchall()
        return [r["s3_key"] for r in rows if r["s3_key"]]


# ---------------------------------------------------------------------------
# Process-wide instance (FastAPI dependency). Tests override the dependency.
# ---------------------------------------------------------------------------

_store: Optional[CaseStore] = None
_store_lock = threading.Lock()


def get_case_store() -> CaseStore:
    global _store
    if _store is None:
        with _store_lock:
            if _store is None:
                from core.settings import POSTGRES_URL
                _store = CaseStore(POSTGRES_URL)
    return _store
