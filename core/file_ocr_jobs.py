"""Reading the rest of a scanned upload after the answer has gone out.

A scanned bundle can take longer to read than the upload has (prod, 14 Dec
2026: a 1,035-page charge sheet, 85 pages read in the 240 s file budget).
The answer is built from the pages read in time and says how many are still
being read (core/page_status.py). The pages left over are queued here and the
runner process (workers/run_worker.py) reads them afterwards. When every page
has been tried, the file's text is rebuilt with them and swapped in (new
ChromaDB collection, then `thread_files`), so the next question on the
thread uses the whole file.

Survives restarts:
  * the job and the result of every page live in the run store database
    (Postgres in prod, SQLite locally), next to `runs`;
  * progress is saved after each slice of pages, fenced by the job's lease
    token like every run write; a runner that lost its lease cannot write;
  * a page read but not yet saved when the runner stopped is in the per-page
    OCR cache (`{pdf hash}_p{page}`), so the next runner gets it free;
  * a runner asked to stop finishes its slice and puts the job back in the
    queue; a runner that died leaves a lease that runs out, and the next
    claim takes the job over;
  * the PDF stays in `uploads/<thread>/` until the job ends: core/file_gc.py
    skips threads with an open job.

Pages: 0-based here (as in the file processor), 1-based in the text.
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import uuid
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Awaitable, Callable, Iterable, Optional

from core.logger import get_logger
from core.page_status import LATE_PAGE_NOTE, PENDING_PAGE_NOTE, UNREAD_PAGE_NOTE
from core.run_store import LeaseLost, RunStore, _AsyncFacade, _parse_ts

log = get_logger("FileOcrJobs")

OPEN_STATUSES = ("queued", "running")
# A job whose file record is not saved yet is tried again this often, for
# at most this long after it was queued (then the record is taken as gone).
RECORD_WAIT_RETRY_S = 10.0
RECORD_WAIT_MAX_S = 900.0

_PG_DDL = [
    """CREATE TABLE IF NOT EXISTS file_ocr_jobs (
        job_id        TEXT PRIMARY KEY,
        thread_id     TEXT NOT NULL,
        file_id       TEXT NOT NULL,
        file_name     TEXT NOT NULL DEFAULT '',
        pdf_path      TEXT NOT NULL,
        page_count    INTEGER NOT NULL DEFAULT 0,
        pages_json    TEXT NOT NULL,
        status        TEXT NOT NULL
                      CHECK (status IN ('queued','running','done','failed')),
        attempts      INTEGER NOT NULL DEFAULT 0,
        lease_token   TEXT NOT NULL DEFAULT '',
        lease_until   TIMESTAMPTZ,
        not_before    TIMESTAMPTZ,
        worker_id     TEXT NOT NULL DEFAULT '',
        pages_read    INTEGER NOT NULL DEFAULT 0,
        pages_failed  INTEGER NOT NULL DEFAULT 0,
        old_collection TEXT NOT NULL DEFAULT '',
        error         TEXT NOT NULL DEFAULT '',
        created_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
        started_at    TIMESTAMPTZ,
        finished_at   TIMESTAMPTZ,
        UNIQUE (thread_id, file_id)
    )""",
    "CREATE INDEX IF NOT EXISTS idx_file_ocr_jobs_status ON file_ocr_jobs(status, created_at)",
    """CREATE TABLE IF NOT EXISTS file_ocr_pages (
        job_id    TEXT NOT NULL,
        page      INTEGER NOT NULL,
        status    TEXT NOT NULL,
        attempts  INTEGER NOT NULL DEFAULT 0,
        text      TEXT NOT NULL DEFAULT '',
        PRIMARY KEY (job_id, page)
    )""",
]

_SQLITE_DDL = [
    """CREATE TABLE IF NOT EXISTS file_ocr_jobs (
        job_id        TEXT PRIMARY KEY,
        thread_id     TEXT NOT NULL,
        file_id       TEXT NOT NULL,
        file_name     TEXT NOT NULL DEFAULT '',
        pdf_path      TEXT NOT NULL,
        page_count    INTEGER NOT NULL DEFAULT 0,
        pages_json    TEXT NOT NULL,
        status        TEXT NOT NULL
                      CHECK (status IN ('queued','running','done','failed')),
        attempts      INTEGER NOT NULL DEFAULT 0,
        lease_token   TEXT NOT NULL DEFAULT '',
        lease_until   TEXT,
        not_before    TEXT,
        worker_id     TEXT NOT NULL DEFAULT '',
        pages_read    INTEGER NOT NULL DEFAULT 0,
        pages_failed  INTEGER NOT NULL DEFAULT 0,
        old_collection TEXT NOT NULL DEFAULT '',
        error         TEXT NOT NULL DEFAULT '',
        created_at    TEXT NOT NULL,
        started_at    TEXT,
        finished_at   TEXT,
        UNIQUE (thread_id, file_id)
    )""",
    "CREATE INDEX IF NOT EXISTS idx_file_ocr_jobs_status ON file_ocr_jobs(status, created_at)",
    """CREATE TABLE IF NOT EXISTS file_ocr_pages (
        job_id    TEXT NOT NULL,
        page      INTEGER NOT NULL,
        status    TEXT NOT NULL,
        attempts  INTEGER NOT NULL DEFAULT 0,
        text      TEXT NOT NULL DEFAULT '',
        PRIMARY KEY (job_id, page)
    )""",
]


@dataclass
class FileOcrJob:
    job_id: str
    thread_id: str
    file_id: str
    file_name: str
    pdf_path: str
    page_count: int
    pages: list[int]
    status: str
    attempts: int
    lease_token: str = ""
    old_collection: str = ""
    error: str = ""
    created_at: object = None


@dataclass
class PageResult:
    """One page's outcome so far. status: done (text read), blank (read,
    nothing on it), failed (the call failed), late (not back in time)."""
    status: str
    attempts: int
    text: str = ""


@dataclass
class JobOutcome:
    status: str                      # done | requeued | waiting | lost | failed
    pages_read: int = 0
    pages_failed: int = 0
    ocr_calls_pages: list[int] = field(default_factory=list)


class FileOcrJobs:
    """The job table, on the run store's connection and transaction
    plumbing (one database, same fencing as runs)."""

    def __init__(self, store: RunStore):
        self.store = store
        self._schema_ok = False
        self.aio = _AsyncFacade(self)

    # -- schema -----------------------------------------------------------------

    def ensure_schema(self) -> None:
        if self._schema_ok:
            return
        with self.store._tx() as cx:
            for stmt in (_PG_DDL if cx.pg else _SQLITE_DDL):
                cx.execute(stmt)
        self._schema_ok = True

    def _tx(self):
        self.ensure_schema()
        return self.store._tx()

    def _read(self):
        self.ensure_schema()
        return self.store._read()

    def _ts(self, dt):
        return self.store._ts(dt)

    def _now(self):
        return self.store._now()

    @staticmethod
    def _job(r) -> FileOcrJob:
        return FileOcrJob(
            job_id=r["job_id"], thread_id=r["thread_id"], file_id=r["file_id"],
            file_name=r["file_name"], pdf_path=r["pdf_path"],
            page_count=int(r["page_count"] or 0),
            pages=[int(p) for p in json.loads(r["pages_json"] or "[]")],
            status=r["status"], attempts=int(r["attempts"] or 0),
            lease_token=r["lease_token"] or "",
            old_collection=r["old_collection"] or "", error=r["error"] or "",
            created_at=_parse_ts(r["created_at"]),
        )

    # -- the request side -----------------------------------------------------------

    def enqueue(self, *, thread_id: str, file_id: str, file_name: str,
                pdf_path: str, page_count: int, pages: Iterable[int]) -> str:
        """Queue `pages` of a file for reading. One job per file; a second
        call for the same file returns the job already there."""
        job_id = uuid.uuid4().hex
        pages = sorted(set(int(p) for p in pages))
        with self._tx() as cx:
            r = cx.one("SELECT job_id FROM file_ocr_jobs WHERE thread_id = ? AND file_id = ?",
                       (thread_id, file_id))
            if r:
                return r["job_id"]
            cx.execute(
                "INSERT INTO file_ocr_jobs (job_id, thread_id, file_id, file_name, pdf_path, "
                "page_count, pages_json, status, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, 'queued', ?)",
                (job_id, thread_id, file_id, file_name, os.path.abspath(pdf_path),
                 int(page_count), json.dumps(pages), self._ts(self._now())),
            )
        log.info("Background page reading queued", job_id=job_id[:12],
                 thread_id=thread_id[:12], file=file_name, pages=len(pages))
        return job_id

    # -- the runner side ----------------------------------------------------------

    def claim(self, worker_id: str, lease_s: int) -> Optional[FileOcrJob]:
        """Oldest queued job, or a running one whose lease ran out (its
        runner died). Each claim gets a fresh lease token."""
        token = uuid.uuid4().hex
        now = self._now()
        with self._tx() as cx:
            r = cx.one(
                "UPDATE file_ocr_jobs SET status = 'running', lease_token = ?, lease_until = ?, "
                "worker_id = ?, attempts = attempts + 1, started_at = COALESCE(started_at, ?) "
                "WHERE job_id = (SELECT job_id FROM file_ocr_jobs WHERE "
                "(status = 'queued' AND (not_before IS NULL OR not_before <= ?)) "
                "OR (status = 'running' AND lease_until < ?) ORDER BY created_at LIMIT 1"
                + self.store._lock() + ") RETURNING *",
                (token, self._ts(now + timedelta(seconds=lease_s)), worker_id,
                 self._ts(now), self._ts(now), self._ts(now)),
            )
        if not r:
            return None
        job = self._job(r)
        log.info("Background page reading claimed", job_id=job.job_id[:12],
                 file=job.file_name, pages=len(job.pages), claim=job.attempts,
                 worker=worker_id)
        return job

    def heartbeat(self, job_id: str, lease_token: str, lease_s: int) -> bool:
        with self._tx() as cx:
            r = cx.one(
                "UPDATE file_ocr_jobs SET lease_until = ? WHERE job_id = ? AND lease_token = ? "
                "AND status = 'running' RETURNING job_id",
                (self._ts(self._now() + timedelta(seconds=lease_s)), job_id, lease_token),
            )
        return r is not None

    def save_pages(self, job_id: str, lease_token: str, lease_s: int,
                   results: list[tuple[int, str, str]]) -> None:
        """Record one slice: (page, status, text) each, one attempt each,
        and extend the lease. Raises LeaseLost if the job is no longer
        ours (nothing is written then)."""
        with self._tx() as cx:
            r = cx.one(
                "UPDATE file_ocr_jobs SET lease_until = ? WHERE job_id = ? AND lease_token = ? "
                "AND status = 'running' RETURNING job_id",
                (self._ts(self._now() + timedelta(seconds=lease_s)), job_id, lease_token),
            )
            if r is None:
                raise LeaseLost(job_id)
            for page, status, text in results:
                cx.execute(
                    "INSERT INTO file_ocr_pages (job_id, page, status, attempts, text) "
                    "VALUES (?, ?, ?, 1, ?) ON CONFLICT (job_id, page) DO UPDATE SET "
                    "status = excluded.status, text = excluded.text, "
                    "attempts = file_ocr_pages.attempts + 1",
                    (job_id, int(page), status, text or ""),
                )

    def page_results(self, job_id: str) -> dict[int, PageResult]:
        with self._read() as cx:
            rows = cx.all("SELECT page, status, attempts, text FROM file_ocr_pages "
                          "WHERE job_id = ?", (job_id,))
        return {int(r["page"]): PageResult(r["status"], int(r["attempts"]), r["text"] or "")
                for r in rows}

    def requeue(self, job_id: str, lease_token: str, wait_s: float = 0.0) -> bool:
        """Back to the queue (the runner is stopping, or the job waits for
        the upload to save the file record), claimable again after `wait_s`.
        The claim this run used is given back: neither is a failure."""
        not_before = self._ts(self._now() + timedelta(seconds=wait_s)) if wait_s else None
        with self._tx() as cx:
            r = cx.one(
                "UPDATE file_ocr_jobs SET status = 'queued', lease_token = '', lease_until = NULL, "
                "not_before = ?, worker_id = '', "
                "attempts = CASE WHEN attempts > 0 THEN attempts - 1 ELSE 0 END "
                "WHERE job_id = ? AND lease_token = ? AND status = 'running' RETURNING job_id",
                (not_before, job_id, lease_token),
            )
        return r is not None

    def finish(self, job_id: str, lease_token: str, *, status: str, pages_read: int,
               pages_failed: int, old_collection: str = "", error: str = "") -> bool:
        with self._tx() as cx:
            r = cx.one(
                "UPDATE file_ocr_jobs SET status = ?, lease_token = '', lease_until = NULL, "
                "pages_read = ?, pages_failed = ?, old_collection = ?, error = ?, finished_at = ? "
                "WHERE job_id = ? AND lease_token = ? AND status = 'running' RETURNING job_id",
                (status, pages_read, pages_failed, old_collection, error[:500],
                 self._ts(self._now()), job_id, lease_token),
            )
        return r is not None

    def collections_to_delete(self, limit: int = 20) -> list[tuple[str, str, str]]:
        """(job_id, thread_id, collection) of finished jobs whose replaced
        collection is still on disk."""
        with self._read() as cx:
            rows = cx.all("SELECT job_id, thread_id, old_collection FROM file_ocr_jobs "
                          "WHERE status IN ('done','failed') AND old_collection <> '' "
                          "ORDER BY finished_at LIMIT ?", (limit,))
        return [(r["job_id"], r["thread_id"], r["old_collection"]) for r in rows]

    def collection_deleted(self, job_id: str) -> None:
        with self._tx() as cx:
            cx.execute("UPDATE file_ocr_jobs SET old_collection = '' WHERE job_id = ?", (job_id,))

    def open_thread_ids(self) -> set[str]:
        """Threads with a job not finished: their uploads must stay."""
        with self._read() as cx:
            rows = cx.all("SELECT DISTINCT thread_id FROM file_ocr_jobs "
                          "WHERE status IN ('queued','running')")
        return {r["thread_id"] for r in rows}

    def get(self, job_id: str) -> Optional[FileOcrJob]:
        with self._read() as cx:
            r = cx.one("SELECT * FROM file_ocr_jobs WHERE job_id = ?", (job_id,))
        return self._job(r) if r else None

    def get_for_file(self, thread_id: str, file_id: str) -> Optional[FileOcrJob]:
        with self._read() as cx:
            r = cx.one("SELECT * FROM file_ocr_jobs WHERE thread_id = ? AND file_id = ?",
                       (thread_id, file_id))
        return self._job(r) if r else None

    def counts(self) -> dict:
        with self._read() as cx:
            rows = cx.all("SELECT status, COUNT(*) AS n FROM file_ocr_jobs GROUP BY status")
        out = {"queued": 0, "running": 0, "done": 0, "failed": 0}
        for r in rows:
            out[r["status"]] = int(r["n"])
        return out


_jobs: Optional[FileOcrJobs] = None


def get_file_ocr_jobs() -> FileOcrJobs:
    global _jobs
    if _jobs is None:
        from core.run_store import get_run_store
        _jobs = FileOcrJobs(get_run_store())
    return _jobs


# ---------------------------------------------------------------------------
# Rebuilding the text
# ---------------------------------------------------------------------------

_MARKED_PAGE_RE = re.compile(
    r"(\n\n)?--- Page (\d+) ---[ \t]*\r?\n[ \t]*("
    + re.escape(PENDING_PAGE_NOTE) + "|" + re.escape(LATE_PAGE_NOTE)
    + r")[ \t]*(?=\r?\n\r?\n--- Page |\s*\Z)"
)


def apply_pages(text: str, results: dict[int, PageResult], *, page_attempts: int,
                final: bool) -> str:
    """`text` with each page still marked as waiting replaced by what the
    background reader found: the page's text, nothing (a blank sheet), the
    could-not-be-read marker (tried `page_attempts` times), or, when
    `final` and the page was never finished, the not-read-in-time marker
    (send the file again). Pages are 0-based in `results`."""
    def repl(m: re.Match) -> str:
        lead = m.group(1) or ""
        n = int(m.group(2))
        res = results.get(n - 1)
        if res is not None and res.status == "done" and res.text.strip():
            return f"{lead}--- Page {n} ---\n{res.text.strip()}"
        if res is not None and res.status == "blank":
            return ""
        if res is not None and res.status in ("failed", "late") and res.attempts >= page_attempts:
            return f"{lead}--- Page {n} ---\n{UNREAD_PAGE_NOTE}"
        if final:
            return f"{lead}--- Page {n} ---\n{LATE_PAGE_NOTE}"
        return m.group(0)

    out = _MARKED_PAGE_RE.sub(repl, text or "")
    return out.lstrip("\n")


def mark_pending(text: str, pages: Iterable[int]) -> str:
    """The upload's text with the given pages (0-based) switched from
    not-read-in-time to still-being-read, once a job has them."""
    want = {int(p) + 1 for p in pages}

    def repl(m: re.Match) -> str:
        n = int(m.group(2))
        if n in want and m.group(3) == LATE_PAGE_NOTE:
            return f"{m.group(1) or ''}--- Page {n} ---\n{PENDING_PAGE_NOTE}"
        return m.group(0)

    return _MARKED_PAGE_RE.sub(repl, text or "")


# ---------------------------------------------------------------------------
# The runner side
# ---------------------------------------------------------------------------

# reader(pdf_path, pages, file_name, failed, timed_out, concurrency) -> {page: text}
Reader = Callable[[str, list[int], str, set, set, int], dict[int, str]]


def _default_reader(pdf_path: str, pages: list[int], file_name: str,
                    failed: set, timed_out: set, concurrency: int) -> dict[int, str]:
    from core.file_processor import _vision_ocr_pdf_pages
    # Two passes per page at most, each bounded like the upload reader's.
    budget = max(240.0, 3.0 * len(pages))
    return _vision_ocr_pdf_pages(pdf_path, pages, None, file_name, budget_s=budget,
                                 failed=failed, timed_out=timed_out,
                                 max_workers=concurrency)


async def _default_store_text(text: str, collection_id: str, file_name: str) -> None:
    from core.file_processor import _store_in_chromadb
    await asyncio.to_thread(_store_in_chromadb, text, collection_id, file_name)


def _default_delete_collection(collection_id: str) -> None:
    from core.clients import get_chroma_client
    try:
        get_chroma_client().delete_collection(collection_id)
    except Exception as e:
        # Already gone is fine; anything else is retried next round.
        if "does not exist" not in str(e).lower() and "not found" not in str(e).lower():
            raise


class FileOcrRunner:
    """Reads queued pages, one job at a time, inside the runner process."""

    def __init__(
        self,
        jobs: FileOcrJobs,
        *,
        worker_id: str,
        concurrency: int,
        slice_pages: int,
        page_attempts: int,
        max_claims: int,
        lease_s: int,
        poll_s: float = 5.0,
        reader: Optional[Reader] = None,
        store_text: Optional[Callable[[str, str, str], Awaitable[None]]] = None,
        delete_collection: Optional[Callable[[str], None]] = None,
        chat_store=None,
        thread_busy: Optional[Callable[[str], bool]] = None,
    ):
        self.jobs = jobs
        self.worker_id = worker_id
        self.concurrency = max(1, concurrency)
        self.slice_pages = max(1, slice_pages)
        self.page_attempts = max(1, page_attempts)
        self.max_claims = max(1, max_claims)
        self.lease_s = lease_s
        self.poll_s = poll_s
        self.reader = reader or _default_reader
        self.store_text = store_text or _default_store_text
        self.delete_collection = delete_collection or _default_delete_collection
        if chat_store is None:
            from core.chat_store import chat_store as _cs
            chat_store = _cs
        self.chat_store = chat_store
        if thread_busy is None:
            def thread_busy(thread_id: str) -> bool:
                return jobs.store.active_run(thread_id) is not None
        self.thread_busy = thread_busy
        self._wake = asyncio.Event()

    def wake(self) -> None:
        self._wake.set()

    async def run(self, stopping: asyncio.Event) -> None:
        """Until `stopping` is set: claim a job, read it, repeat. Stops at
        the end of a slice."""
        log.info("Background page reader started", worker=self.worker_id,
                 concurrency=self.concurrency, slice_pages=self.slice_pages)
        while not stopping.is_set():
            try:
                await self._delete_replaced_collections()
                job = await self.jobs.aio.claim(self.worker_id, self.lease_s)
            except Exception as e:
                log.error("Background page reader could not claim", error=str(e)[:200])
                job = None
            if job is None:
                self._wake.clear()
                try:
                    await asyncio.wait_for(self._wake.wait(), timeout=self.poll_s)
                except asyncio.TimeoutError:
                    pass
                continue
            try:
                outcome = await self.run_job(job, stopping)
                if outcome.status == "waiting":
                    await asyncio.sleep(min(self.poll_s, RECORD_WAIT_RETRY_S))
            except asyncio.CancelledError:
                raise
            except Exception as e:
                # The lease runs out and a later claim takes the job over.
                log.error("Background page reading failed; will retry after the lease",
                          job_id=job.job_id[:12], error=str(e)[:300])
        log.info("Background page reader stopped", worker=self.worker_id)

    async def run_job(self, job: FileOcrJob, stopping: asyncio.Event) -> JobOutcome:
        results = await self.jobs.aio.page_results(job.job_id)
        outcome = JobOutcome(status="done")

        if job.attempts > self.max_claims:
            log.error("Background page reading gave up after repeated claims",
                      job_id=job.job_id[:12], claims=job.attempts)
            return await self._complete(job, results, outcome, error="too many claims")
        if not os.path.exists(job.pdf_path):
            log.error("Background page reading: the PDF is gone", job_id=job.job_id[:12],
                      path=job.pdf_path)
            return await self._complete(job, results, outcome, error="file missing")

        while True:
            todo = [p for p in job.pages if self._needs_read(results.get(p))]
            if not todo:
                break
            for i in range(0, len(todo), self.slice_pages):
                if stopping.is_set():
                    await self.jobs.aio.requeue(job.job_id, job.lease_token)
                    log.info("Background page reading paused for a runner stop",
                             job_id=job.job_id[:12],
                             read=sum(1 for r in results.values() if r.status == "done"))
                    outcome.status = "requeued"
                    return outcome
                sl = todo[i:i + self.slice_pages]
                failed: set = set()
                timed_out: set = set()
                hb = asyncio.create_task(self._heartbeat(job))
                try:
                    got = await asyncio.to_thread(
                        self.reader, job.pdf_path, sl, job.file_name, failed, timed_out,
                        self.concurrency)
                finally:
                    hb.cancel()
                    await asyncio.gather(hb, return_exceptions=True)
                rows: list[tuple[int, str, str]] = []
                for p in sl:
                    t = (got.get(p) or "").strip()
                    if t:
                        rows.append((p, "done", t))
                    elif p in failed:
                        rows.append((p, "failed", ""))
                    elif p in timed_out:
                        rows.append((p, "late", ""))
                    else:
                        rows.append((p, "blank", ""))
                try:
                    await self.jobs.aio.save_pages(job.job_id, job.lease_token,
                                                   self.lease_s, rows)
                except LeaseLost:
                    log.warning("Background page reading lost its lease; another runner "
                                "has the job", job_id=job.job_id[:12])
                    outcome.status = "lost"
                    return outcome
                for p, status, text in rows:
                    prev = results.get(p)
                    results[p] = PageResult(status, (prev.attempts if prev else 0) + 1, text)
                log.info("Background page reading progress", job_id=job.job_id[:12],
                         file=job.file_name, slice=len(sl),
                         done=sum(1 for r in results.values() if r.status in ("done", "blank")),
                         of=len(job.pages))
        return await self._complete(job, results, outcome)

    def _needs_read(self, res: Optional[PageResult]) -> bool:
        if res is None:
            return True
        return res.status in ("failed", "late") and res.attempts < self.page_attempts

    async def _heartbeat(self, job: FileOcrJob) -> None:
        every = max(5.0, self.lease_s / 3)
        while True:
            await asyncio.sleep(every)
            try:
                ok = await self.jobs.aio.heartbeat(job.job_id, job.lease_token, self.lease_s)
            except Exception as e:
                log.warning("Background page reading heartbeat failed", error=str(e)[:160])
                continue
            if not ok:
                return            # the save after this slice will find it lost

    async def _complete(self, job: FileOcrJob, results: dict[int, PageResult],
                        outcome: JobOutcome, error: str = "") -> JobOutcome:
        """Rebuild the file's text with every page now read, store it in a new
        collection, point the file record at it, and close the job. The old
        collection is deleted later, when no answer on the thread is running
        (one may still be reading it)."""
        outcome.pages_read = sum(1 for p in job.pages
                                 if (results.get(p) or PageResult("", 0)).status == "done")
        outcome.pages_failed = sum(
            1 for p in job.pages
            if (results.get(p) is not None and results[p].status in ("failed", "late")))
        rows = await self.chat_store.load_thread_files(job.thread_id)
        row = next((r for r in rows or [] if r.get("file_id") == job.file_id), None)
        old_collection = ""
        if row is None and not error and self._young(job):
            # The upload that queued the job saves the file record when it
            # finishes the file; a short job can get here first. Wait for it.
            await self.jobs.aio.requeue(job.job_id, job.lease_token,
                                        wait_s=RECORD_WAIT_RETRY_S)
            outcome.status = "waiting"
            return outcome
        if row is None:
            log.warning("Background page reading: the file record is gone (thread deleted?)",
                        job_id=job.job_id[:12])
        else:
            text = apply_pages(row.get("extracted_text") or "", results,
                               page_attempts=self.page_attempts, final=True)
            old_collection = row.get("chromadb_collection") or ""
            base = f"inline_{job.thread_id}_{job.file_id[:8]}"
            new_collection = f"{base}_r{uuid.uuid4().hex[:3]}"
            stored = ""
            try:
                await self.store_text(text, new_collection, job.file_name)
                stored = new_collection
            except Exception as e:
                # The text still reaches the agents from the file record on
                # the upload turn's path; follow-ups need the collection, so
                # keep the old one rather than none.
                log.error("Background page reading: could not store the full text",
                          job_id=job.job_id[:12], error=str(e)[:200])
                error = error or f"store failed: {str(e)[:200]}"
            ok = await self.chat_store.replace_file_text(
                job.thread_id, job.file_id, text, stored or old_collection, "complete")
            if not stored or not ok:
                old_collection = ""        # nothing replaced: nothing to delete
            elif old_collection == stored:
                old_collection = ""
        status = "failed" if error else "done"
        finished = await self.jobs.aio.finish(
            job.job_id, job.lease_token, status=status, pages_read=outcome.pages_read,
            pages_failed=outcome.pages_failed, old_collection=old_collection, error=error)
        if not finished:
            outcome.status = "lost"
            return outcome
        outcome.status = status
        log.info("Background page reading finished", job_id=job.job_id[:12],
                 file=job.file_name, pages=len(job.pages), read=outcome.pages_read,
                 not_read=outcome.pages_failed, status=status)
        return outcome

    def _young(self, job: FileOcrJob) -> bool:
        if job.created_at is None:
            return False
        return (self.jobs._now() - job.created_at).total_seconds() < RECORD_WAIT_MAX_S

    async def _delete_replaced_collections(self) -> None:
        for job_id, thread_id, coll in await self.jobs.aio.collections_to_delete():
            try:
                if await asyncio.to_thread(self.thread_busy, thread_id):
                    continue
                await asyncio.to_thread(self.delete_collection, coll)
                await self.jobs.aio.collection_deleted(job_id)
                log.info("Replaced collection deleted", job_id=job_id[:12], collection=coll)
            except Exception as e:
                log.warning("Could not delete a replaced collection", collection=coll,
                            error=str(e)[:160])


def make_file_ocr_runner(store: RunStore, worker_id: str) -> FileOcrRunner:
    from core import settings as S
    return FileOcrRunner(
        FileOcrJobs(store),
        worker_id=worker_id,
        concurrency=S.FILE_OCR_JOB_CONCURRENCY,
        slice_pages=S.FILE_OCR_JOB_SLICE_PAGES,
        page_attempts=S.FILE_OCR_JOB_PAGE_ATTEMPTS,
        max_claims=S.FILE_OCR_JOB_MAX_CLAIMS,
        lease_s=S.FILE_OCR_JOB_LEASE_S,
        poll_s=S.FILE_OCR_JOB_POLL_S,
    )


def jobs_enabled() -> bool:
    from core import settings as S
    return bool(S.FILE_OCR_JOBS)


def runner_alive(store: RunStore) -> bool:
    """A runner has reported in recently, so a queued job will be read."""
    try:
        return bool(store.live_workers())
    except Exception:
        return False


__all__ = [
    "FileOcrJob", "FileOcrJobs", "FileOcrRunner", "PageResult", "JobOutcome",
    "apply_pages", "mark_pending", "get_file_ocr_jobs", "make_file_ocr_runner",
    "jobs_enabled", "runner_alive", "OPEN_STATUSES",
]

