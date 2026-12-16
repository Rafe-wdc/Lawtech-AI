"""Gap #4 — in-app TTL / GC for uploads + ChromaDB collections + temp files.

Removes the sole dependency on the `.github/workflows/prod-daily-cleanup.yml`
cron. Any deployment (dev box, local run, new prod machine, one-off VM)
now cleans itself up in-process on a periodic schedule, so the "133 GB
uploads dir / 8 147 stale thread dirs" incident class cannot recur just
because a cron isn't wired up.

Sweep buckets (matched to the cron's cadences so behaviour is
identical, allowing the cron to be retired safely later):

  uploads/{thread_id}/     mtime > UPLOAD_TTL_DAYS   (default 7d)
  chroma_store/{coll}/     mtime > CHROMA_TTL_DAYS   (default 30d)
  collections inside chroma_store's database, by their file record's age
                           created > CHROMA_TTL_DAYS (default 30d)
  chroma_store/.ocr_cache/ mtime > UPLOAD_TTL_DAYS   (default 7d)
  /tmp/tmp*.pdf            mtime > TMP_PDF_TTL_HOURS (default 24h)

Design notes:

  * Best-effort — every filesystem operation is wrapped in try/except so
    a single permission error or lock doesn't halt the sweep.
  * No SQLite migration or schema touch — orphan `thread_files` rows
    are read-only inspected here; deleting rows for gone-on-disk files
    is deferred to Phase B (Gap #8 already tracks a related batch_id
    migration on the same table).
  * Metrics: `lawtech_files_gc_removed_total{kind=uploads|chroma|tmp_pdf}`
    incremented per file/dir removed. Failures counted in
    `lawtech_files_gc_errors_total{kind}`.
  * Concurrency-safe: uses `os.walk` + `os.stat` (no in-memory index),
    so a concurrent upload appending files to `uploads/{thread_id}/` at
    the moment we sweep the same dir is safely no-op'd by the mtime
    check (fresh files pass, stale ones deleted).
  * Cross-platform: falls back to `os.stat().st_mtime` (works on
    Windows + POSIX). Uses `Path.iterdir` instead of `find(1)`.

Called from `core.gateway.lifespan` on startup as an asyncio task that
sleeps `FILE_GC_INTERVAL_HOURS` between sweeps. Disabled by setting
`FILE_GC_ENABLED=0`.
"""
from __future__ import annotations

import asyncio
import os
import shutil
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from core.logger import get_logger, short_err
from core.metrics import METRICS
from core.settings import (
    CHROMA_STORE_ROOT,
    CHROMA_TTL_DAYS,
    FILE_GC_INTERVAL_HOURS,
    TMP_PDF_TTL_HOURS,
    UPLOADS_ROOT,
    UPLOAD_TTL_DAYS,
)

log = get_logger("FileGC")


# ---------------------------------------------------------------------
# Sweep result dataclass (returned from each sweep_* function)
# ---------------------------------------------------------------------

@dataclass
class SweepResult:
    kind: str
    scanned: int = 0
    removed: int = 0
    bytes_freed: int = 0
    errors: int = 0
    dry_run: bool = False
    error_samples: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "scanned": self.scanned,
            "removed": self.removed,
            "bytes_freed": self.bytes_freed,
            "errors": self.errors,
            "dry_run": self.dry_run,
            "error_samples": self.error_samples[:3],
        }


# ---------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------

def _now_epoch() -> float:
    return time.time()


def _dir_size(path: Path) -> int:
    """Approximate directory size in bytes. Best-effort — silently skips
    files we can't stat (permission denied, disappeared mid-walk)."""
    total = 0
    try:
        for root, _dirs, files in os.walk(path):
            for name in files:
                fp = os.path.join(root, name)
                try:
                    total += os.path.getsize(fp)
                except (OSError, ValueError):
                    pass
    except OSError:
        pass
    return total


def _mtime_older_than(path: Path, cutoff_epoch: float) -> bool:
    """True if the path exists and its mtime is older than `cutoff_epoch`."""
    try:
        return path.stat().st_mtime < cutoff_epoch
    except (OSError, ValueError):
        return False


def _rm_dir_safe(path: Path, result: SweepResult) -> None:
    """Delete a directory tree, track size + errors on `result`."""
    size = _dir_size(path)
    try:
        shutil.rmtree(path, ignore_errors=False)
        result.removed += 1
        result.bytes_freed += size
    except Exception as e:
        result.errors += 1
        if len(result.error_samples) < 3:
            result.error_samples.append(f"{path.name}: {short_err(e)}")


def _rm_file_safe(path: Path, result: SweepResult) -> None:
    """Delete a single file, track size + errors on `result`."""
    try:
        size = path.stat().st_size
    except OSError:
        size = 0
    try:
        path.unlink()
        result.removed += 1
        result.bytes_freed += size
    except Exception as e:
        result.errors += 1
        if len(result.error_samples) < 3:
            result.error_samples.append(f"{path.name}: {short_err(e)}")


# ---------------------------------------------------------------------
# Sweepers
# ---------------------------------------------------------------------

def _threads_with_pages_being_read() -> set[str] | None:
    """Threads whose uploaded PDF a background page reader still has to
    read (core/file_ocr_jobs.py): their uploads folder must stay. An empty
    set when background reading is off; None when the job table cannot be
    read."""
    try:
        from core import settings as S
        if not S.FILE_OCR_JOBS:
            return set()
        from core.file_ocr_jobs import get_file_ocr_jobs
        return get_file_ocr_jobs().open_thread_ids()
    except Exception as e:
        log.warning("GC: could not read background page jobs; keeping uploads",
                    error=short_err(e))
        return None


def sweep_uploads(ttl_days: int = None, dry_run: bool = False) -> SweepResult:
    """Delete `uploads/{thread_id}/` dirs older than `ttl_days`.

    Uses mtime (not created_at from SQLite) so we sweep even when the
    row is missing. The chat_store `thread_files.created_at` and dir
    mtime agree at first-upload time and only diverge if the user
    uploads again to the same thread (dir mtime bumps forward -> we
    keep it, correct)."""
    if ttl_days is None:
        ttl_days = UPLOAD_TTL_DAYS
    r = SweepResult(kind="uploads", dry_run=dry_run)
    root = Path(UPLOADS_ROOT)
    if not root.exists():
        return r
    keep = _threads_with_pages_being_read()
    if keep is None:
        # Cannot tell which uploads a background page reader still needs:
        # delete nothing this round rather than a PDF it is reading.
        return r
    cutoff = _now_epoch() - (ttl_days * 86400)
    for child in root.iterdir():
        if not child.is_dir():
            continue
        r.scanned += 1
        if child.name in keep:
            continue
        if not _mtime_older_than(child, cutoff):
            continue
        if dry_run:
            r.removed += 1
            r.bytes_freed += _dir_size(child)
            continue
        _rm_dir_safe(child, r)
    if r.removed:
        try:
            METRICS["files_gc_removed_total"].labels(kind="uploads").inc(r.removed)
        except Exception:
            pass
    if r.errors:
        try:
            METRICS["files_gc_errors_total"].labels(kind="uploads").inc(r.errors)
        except Exception:
            pass
    return r


def sweep_chroma(ttl_days: int = None, dry_run: bool = False) -> SweepResult:
    """Delete `chroma_store/{collection}/` dirs older than `ttl_days`.

    Skips the internal .ocr_cache subdir (managed elsewhere) and the
    ChromaDB internal database file / sqlite catalog directly under
    CHROMA_STORE_ROOT (starts with `.` or is a known Chroma-owned name)."""
    if ttl_days is None:
        ttl_days = CHROMA_TTL_DAYS
    r = SweepResult(kind="chroma", dry_run=dry_run)
    root = Path(CHROMA_STORE_ROOT)
    if not root.exists():
        return r
    cutoff = _now_epoch() - (ttl_days * 86400)
    # ChromaDB's own catalog dirs / files (do not touch)
    _protected = {".ocr_cache"}
    for child in root.iterdir():
        # skip files at the root (ChromaDB catalog SQLite lives here)
        if not child.is_dir():
            continue
        if child.name in _protected or child.name.startswith("."):
            continue
        r.scanned += 1
        if not _mtime_older_than(child, cutoff):
            continue
        if dry_run:
            r.removed += 1
            r.bytes_freed += _dir_size(child)
            continue
        _rm_dir_safe(child, r)
    if r.removed:
        try:
            METRICS["files_gc_removed_total"].labels(kind="chroma").inc(r.removed)
        except Exception:
            pass
    if r.errors:
        try:
            METRICS["files_gc_errors_total"].labels(kind="chroma").inc(r.errors)
        except Exception:
            pass
    return r


def sweep_collections(ttl_days: int = None, dry_run: bool = False) -> SweepResult:
    """Delete the collections of files uploaded more than `ttl_days` ago.

    A small collection lives only in chroma.sqlite3, with no folder of its
    own, so `sweep_chroma` never sees it. Follow-ups do not need it: the
    file's text is in its record (agents/memory._restore_file_context). Goes
    by the records, so a collection whose record is not saved yet is safe."""
    if ttl_days is None:
        ttl_days = CHROMA_TTL_DAYS
    r = SweepResult(kind="collections", dry_run=dry_run)
    if not Path(CHROMA_STORE_ROOT, "chroma.sqlite3").exists():
        return r
    try:
        from core.chat_store import chat_store
        from core.clients import get_chroma_client
        expired = set(chat_store.expired_collections(ttl_days))
        if not expired:
            return r
        client = get_chroma_client()
        existing = {c if isinstance(c, str) else c.name for c in client.list_collections()}
        r.scanned = len(existing)
        for name in expired & existing:
            if not dry_run:
                try:
                    client.delete_collection(name)
                except Exception as e:
                    r.errors += 1
                    if len(r.error_samples) < 3:
                        r.error_samples.append(f"{name}: {short_err(e)}")
                    continue
            r.removed += 1
    except Exception as e:
        r.errors += 1
        r.error_samples.append(short_err(e))
        log.warning("GC: could not sweep old collections", error=short_err(e))
    return r


def sweep_ocr_cache(ttl_days: int = None, dry_run: bool = False) -> SweepResult:
    """Delete cached page text (`chroma_store/.ocr_cache/`) not written for
    `ttl_days`: client documents, kept no longer than the uploads."""
    if ttl_days is None:
        ttl_days = UPLOAD_TTL_DAYS
    r = SweepResult(kind="ocr_cache", dry_run=dry_run)
    root = Path(CHROMA_STORE_ROOT) / ".ocr_cache"
    if not root.exists():
        return r
    cutoff = _now_epoch() - (ttl_days * 86400)
    for child in root.iterdir():
        if not child.is_file():
            continue
        r.scanned += 1
        if not _mtime_older_than(child, cutoff):
            continue
        if dry_run:
            r.removed += 1
            continue
        _rm_file_safe(child, r)
    return r


def sweep_tmp_pdfs(ttl_hours: int = None, dry_run: bool = False) -> SweepResult:
    """Delete `<tempdir>/tmp*.pdf` orphans older than `ttl_hours`.

    Uses `tempfile.gettempdir()` for cross-platform correctness
    (Windows: %TEMP%, POSIX: /tmp). Only matches names that look like
    Python's `tempfile.NamedTemporaryFile` output (tmp*.pdf), so a
    user's own `tmp_notes.pdf` in the tempdir would still be safe if
    they happened to put one there."""
    if ttl_hours is None:
        ttl_hours = TMP_PDF_TTL_HOURS
    r = SweepResult(kind="tmp_pdf", dry_run=dry_run)
    tmp = Path(tempfile.gettempdir())
    if not tmp.exists():
        return r
    cutoff = _now_epoch() - (ttl_hours * 3600)
    for child in tmp.iterdir():
        if not child.is_file():
            continue
        name = child.name
        if not (name.startswith("tmp") and name.lower().endswith(".pdf")):
            continue
        r.scanned += 1
        if not _mtime_older_than(child, cutoff):
            continue
        if dry_run:
            r.removed += 1
            try:
                r.bytes_freed += child.stat().st_size
            except OSError:
                pass
            continue
        _rm_file_safe(child, r)
    if r.removed:
        try:
            METRICS["files_gc_removed_total"].labels(kind="tmp_pdf").inc(r.removed)
        except Exception:
            pass
    if r.errors:
        try:
            METRICS["files_gc_errors_total"].labels(kind="tmp_pdf").inc(r.errors)
        except Exception:
            pass
    return r


# ---------------------------------------------------------------------
# Aggregate + loop
# ---------------------------------------------------------------------

def _tidy_lawyer_tables() -> dict[str, int] | None:
    """ID card photos a month after the decision, and old codes
    (core/lawyer_store.py). None when the feature is off or the database is away."""
    from core.lawyer_directory import is_db
    if not is_db():
        return None
    try:
        from core.lawyer_store import get_lawyer_store
        return get_lawyer_store().tidy()
    except Exception as e:
        log.warning("Lawyer tables not tidied", error=type(e).__name__)
        return None


def sweep_all(dry_run: bool = False) -> dict[str, Any]:
    """Run every sweep bucket. Returns aggregated summary dict.

    Logs one INFO line summarising the sweep — grep-able for prod
    telemetry (`grep '[FileGC] sweep_all'` shows every sweep + counts)."""
    started = time.perf_counter()
    r_uploads = sweep_uploads(dry_run=dry_run)
    r_chroma = sweep_chroma(dry_run=dry_run)
    r_coll = sweep_collections(dry_run=dry_run)
    r_ocr = sweep_ocr_cache(dry_run=dry_run)
    r_tmp = sweep_tmp_pdfs(dry_run=dry_run)
    sweeps = (r_uploads, r_chroma, r_coll, r_ocr, r_tmp)
    elapsed_ms = int((time.perf_counter() - started) * 1000)
    total_removed = sum(r.removed for r in sweeps)
    total_freed = sum(r.bytes_freed for r in sweeps)
    total_errors = sum(r.errors for r in sweeps)
    result = {
        "elapsed_ms": elapsed_ms,
        "dry_run": dry_run,
        "total_removed": total_removed,
        "total_freed_mb": round(total_freed / (1024 * 1024), 2),
        "total_errors": total_errors,
        "uploads": r_uploads.as_dict(),
        "chroma": r_chroma.as_dict(),
        "collections": r_coll.as_dict(),
        "ocr_cache": r_ocr.as_dict(),
        "tmp_pdf": r_tmp.as_dict(),
    }
    if not dry_run:
        result["lawyer_tables"] = _tidy_lawyer_tables()
    log.info("sweep_all completed",
             elapsed_ms=elapsed_ms,
             dry_run=dry_run,
             total_removed=total_removed,
             total_freed_mb=result["total_freed_mb"],
             total_errors=total_errors,
             uploads=r_uploads.removed,
             chroma=r_chroma.removed,
             collections=r_coll.removed,
             ocr_cache=r_ocr.removed,
             tmp_pdf=r_tmp.removed)
    return result


async def start_gc_loop(interval_hours: int = None) -> None:
    """Long-running task: sleep interval, sweep_all, repeat. Never awaits
    inside sweep_all so a slow filesystem doesn't back-pressure the
    event loop; sweep_all is CPU-bound (mostly stat calls) so run in
    a thread pool.

    Silently returns when disabled (checked by caller via
    `settings.FILE_GC_ENABLED`)."""
    if interval_hours is None:
        interval_hours = FILE_GC_INTERVAL_HOURS
    interval_s = max(60, interval_hours * 3600)   # never sleep less than 1 min
    log.info("GC loop starting",
             interval_hours=interval_hours,
             upload_ttl_days=UPLOAD_TTL_DAYS,
             chroma_ttl_days=CHROMA_TTL_DAYS,
             tmp_pdf_ttl_hours=TMP_PDF_TTL_HOURS)
    # Run one sweep immediately on startup — captures accumulated stale
    # files from any downtime window before the first interval elapses.
    try:
        await asyncio.to_thread(sweep_all, False)
    except Exception as e:
        log.warning("GC startup sweep failed",
                    error=short_err(e))
    while True:
        try:
            await asyncio.sleep(interval_s)
            await asyncio.to_thread(sweep_all, False)
        except asyncio.CancelledError:
            log.info("GC loop cancelled — exiting cleanly")
            raise
        except Exception as e:
            log.warning("GC periodic sweep failed — continuing",
                        error=short_err(e))
