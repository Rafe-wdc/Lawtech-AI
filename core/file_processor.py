"""Unified file processing for inline chat attachments.

ChatGPT-style file persistence:
- All files saved permanently to ./uploads/{thread_id}/
- Gemini-supported types (PDF, images, TXT, CSV, MD) uploaded to Gemini Files API
  → persistent URI replaces base64 (48h TTL, auto re-upload from local if expired)
- DOCX / XLSX → text extracted inline (not supported by Gemini Files API)
- Large PDFs (>20 pages) → also stored in ChromaDB for targeted retrieval

Limits: 30 files/request, 30 files/thread, 1 GB/file, 1 GB/thread total.
"""

from __future__ import annotations

import asyncio
import csv
import hashlib
import io
import json
import os
import re
import shutil
import threading
import time
import uuid
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait as _futures_wait
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Optional

from core.logger import get_logger, log_time
from core.settings import (
    MODELS,
    CHROMA_STORE_ROOT,
    UPLOADS_ROOT,
    MAX_FILES_PER_REQUEST,
    MAX_FILES_PER_THREAD,
    MAX_FILE_SIZE_MB,
    MAX_THREAD_STORAGE_MB,
)
from core.gemini_files import (
    get_mime_type,
    is_gemini_supported,
    upload_to_gemini,
    GEMINI_SUPPORTED_MIMES,
)

log = get_logger("FileProcessor")

# --- Constants ---

MAX_INLINE_TEXT_CHARS = 100_000
MAX_INLINE_PDF_PAGES = 20

# Vision OCR DPI. V1 ran at 96 for years on production legal documents with
# acceptable accuracy. V2 raised this to 200 for sharper Indic-script OCR,
# but the resulting 4x increase in pixels per page is the main driver of
# OCR latency on long PDFs. We keep a high-DPI option for genuinely poor
# text-layer cases and default to V1's 96 for the common path.
# (Bug analysis 2026-06-23: V2 file-processing regression — V1 baseline.)
VISION_DPI_LOW = int(os.environ.get("OCR_FIRST_PASS_DPI", "96"))  # V1 default — fast, acceptable for most cases
VISION_DPI_HIGH = 200            # used when low-DPI OCR returns very little text
VISION_DPI = VISION_DPI_LOW      # default; _vision_ocr_pdf may escalate

# Pages per Gemini Vision call. Was 10, dropped to 1 on 2026-07-22 after
# the WhatsApp Devanagari-scan incident: multi-page batching is the primary
# trigger of Gemini's degenerate token-repetition loop on handwritten Indic
# scripts (12,335-char response was 2 real lines + `ज.` repeated ~5,000
# times). Single-page batches produce coherent output on the same file.
# Throughput is still handled by VISION_MAX_CONCURRENT parallel calls.
VISION_BATCH_SIZE = 1
VISION_MAX_CONCURRENT = 4       # max parallel OCR batch calls
# Parallel calls for the page-by-page path (`_vision_ocr_pdf_pages`). Each
# call carries one page, so it can run wider than the whole-file batches.
# Measured 2026-11-20 on a 390-page writ petition: 108 scanned pages took
# 218 s at 4 calls and 67 s at 12, with no rate-limit errors.
VISION_PAGE_MAX_CONCURRENT = int(os.environ.get("OCR_PAGE_CONCURRENCY", "12"))
# Left for embedding + bookkeeping after the page-by-page OCR when the
# caller gave `process_files` a time budget (CHROMA_STORE_TIMEOUT_S + slack).
_POST_OCR_RESERVE_S = 40.0
# Floor for the page-by-page OCR budget. Was 20 s: a floor above what is
# left of the budget let a second scanned file in the same upload run past
# the gateway's envelope, which drops every file. Pages that do not fit are
# now reported unread instead.
_PAGE_OCR_MIN_BUDGET_S = 0.0
# Kept free after each capped step inside `process_files` (see `_cap`), for
# the bookkeeping that follows (file record save, events). 5 s was not
# enough in a live three-file upload (2026-12-01).
_STEP_MARGIN_S = 10.0
# Written in place of a page that was not read, so the agents know the page
# exists and say so instead of answering as if the file ended. Three kinds:
# could not be read (failed), not read in time (late), queued for reading in
# the background (pending). Defined in core.page_status, shared with agents.
from core.page_status import (  # noqa: E402
    LATE_PAGE_NOTE,
    PENDING_PAGE_NOTE,
    UNREAD_PAGE_NOTE,
    page_ranges as _status_page_ranges,
)
# A page with NO text at all is read when an image covers this much of it.
# Lower than `_SCANNER_LAYER_MIN_COVERAGE`: there is no layer to lose, and a
# scan cropped to its margins measured 0.71 on the same writ petition. A
# letterhead logo or a signature on an otherwise empty sheet stays below it.
_UNREAD_PAGE_MIN_COVERAGE = 0.25
OCR_CACHE_DIR = os.path.join(CHROMA_STORE_ROOT, ".ocr_cache")

# Bump when the OCR prompt or model changes so pre-existing cache entries
# (which may contain garbage produced by the old prompt / weaker model) are
# not served to users. Change to "v3" etc. on any future OCR-quality fix.
# v3 (2026-09-07): Vision OCR moved from gemini-2.5-flash to the pinned
# vision tier (gemini-3.6-flash). Cache entries are keyed by file hash +
# this version, so without the bump every previously-uploaded document
# would keep serving OCR text produced by the OLD model - the upgrade
# would be invisible on exactly the files most likely to be re-uploaded.
OCR_CACHE_VERSION = "v3"

# thread_files.ocr_status value meaning "OCR ran on this image but produced
# nothing usable, so its output was withheld pending the user's confirmation".
# Distinct from "failed" (the OCR CALL errored) and "" (nothing to OCR).
# `ocr_retry_unreadable_files` looks for exactly this.
#
# WHY THIS IS A POST-OCR GATE, NOT A PRE-OCR ONE
# ==============================================
# The first implementation scored image sharpness BEFORE the Vision call
# (variance-of-Laplacian over tiles) and skipped OCR on a low score. Measured
# against real uploads on 2026-08-10, it was worse than useless:
#
#   a genuinely blurry scanned memo   scored 13,244   ("very sharp")
#   a sharp, readable Aadhaar photo   scored    107   ("nearly blurry")
#
# Photocopier grain and scan noise are high-frequency energy, and so is
# sharpness — no edge-based statistic separates them. A second, independent
# algorithm (re-blur / Crete) failed on the same samples. Global scalar
# metrics also cannot express partial blur: a page blurred over 75% of its
# area still scored as sharp, because the readable quarter carried the score.
#
# `_ocr_result_is_usable` measures the thing that actually matters — did
# readable text come out — and is already trusted in production.
#
# KNOWN GAP: a page that is HALF readable yields valid text for that half and
# passes this gate. `chars_per_megapixel` is logged on every image so that
# failure mode is measurable before deciding whether it needs solving.
OCR_STATUS_UNREADABLE = "ocr_unreadable"
# Some of a PDF's pages are being read in the background (core/file_ocr_jobs);
# "complete" when the full text has replaced the partial one.
OCR_STATUS_PENDING = "pending"

# ChromaDB chunk size for evidence PDFs. Raised to 15000 in the RAG
# attachment routing plan (docs/rag_attachment_routing_plan.md, Phase A,
# 2026-06-28) — large chunks pair with Gemini Pro's 1M context window so
# the default `get_full_attachment` tool returns sensible chunk counts
# and per-collection MMR (k=5) returns ~75K chars when used.
CHROMA_CHUNK_SIZE = 15000
CHROMA_CHUNK_OVERLAP = 200

# PDF compression timeout. PikePDF lossless re-streaming is fast (<10s for
# a 30 MB PDF on commodity hardware). Ghostscript lossy can take 30-60s
# on the same input. 60s is a generous upper bound; on timeout we skip
# compression and proceed with the original file.
PDF_COMPRESS_TIMEOUT_S = 60

# Per-task timeouts for process_files sub-tasks. None of these existed before
# 2026-06-23; their absence was the root cause of the silent hangs reported on
# 29 MB / 524-page evidence bundles (V2 file-processing regression vs V1, see
# Buglist/v2_file_processing_regression_2026-06-23.md). V1's lean pipeline did
# not need timeouts because the payload was always small enough to keep every
# stage fast. V2's richer pipeline (200 DPI render, 1k-char chunks, Gemini
# Files upload) blows past V1's implicit budgets and needs explicit ceilings.
#
# On timeout: log + skip the affected file with a clear file_processing
# rejection event. Never hang the whole request.
GEMINI_UPLOAD_TIMEOUT_S = 180        # per-file Gemini Files API upload
PDF_EXTRACT_TIMEOUT_S = 120          # per-file PyMuPDF per-page extraction
DOCX_EXTRACT_TIMEOUT_S = 60          # per-file DOCX text extraction
XLSX_EXTRACT_TIMEOUT_S = 60          # per-file XLSX text extraction
CSV_EXTRACT_TIMEOUT_S = 30           # per-file CSV text extraction
CHROMA_STORE_TIMEOUT_S = 30          # per-file embedding + Chroma write
# Lowered from 180s on 2026-06-28: the chromadb HTTP server's default
# SQLAlchemy pool (~5 conns, 30s pool_timeout) exhausts under 6+
# concurrent worker writes. The inner SQLAlchemy "pool timed out"
# fires at ~30s anyway; waiting another 150s past that just makes
# the user stare at a spinner for 3 min before degraded fallback.
# The text is preserved in pf.extracted_text so the Document agent
# still has grounding even if chroma write fails — degraded but
# functional. _store_in_chromadb retries 3× with backoff to absorb
# transient pool bursts before giving up.
#
# 2026-06-29: paired with the Drafting agent fallback (agents/drafting.py
# now prefers FileContextData.extracted_texts over Chroma), this timeout
# can stay aggressive — drafting still gets full facts when Chroma fails.
CHROMA_WRITE_CONCURRENCY = max(1, int(os.getenv("CHROMA_WRITE_CONCURRENCY", "2")))
# Per-worker cap on concurrent _store_in_chromadb invocations. ChromaDB's
# default SQLAlchemy pool is 5 connections; without a client-side cap,
# asyncio.to_thread's default executor can park many writes against a
# single worker (default thread pool = min(32, cpu+4)). Each parked write
# burns a Chroma pool slot for up to pool_timeout (~30s) before raising.
# With 6 gunicorn workers × 2 concurrent writes = 12 max in-flight
# requests against a 5-slot pool — still over but bounded; combined with
# _store_in_chromadb's retry-with-backoff the success rate is high enough
# to keep the Document agent useful. Drafting itself no longer depends on
# Chroma succeeding (extracted_text fallback).
SQLITE_SAVE_TIMEOUT_S = 30           # per-file thread_files row insert

# Per-worker bounded semaphore guarding the chromadb HTTP server's
# connection pool. threading.BoundedSemaphore (not asyncio.Semaphore)
# because _store_in_chromadb runs inside asyncio.to_thread, so the
# blocking acquire keeps the worker thread parked until a slot is free.
_CHROMA_WRITE_SEMAPHORE = threading.BoundedSemaphore(CHROMA_WRITE_CONCURRENCY)

ALLOWED_EXTENSIONS = {
    ".pdf", ".jpg", ".jpeg", ".png", ".webp",
    ".docx", ".doc", ".txt", ".md", ".csv", ".xlsx",
}


# --- Data Structures ---

@dataclass
class ProcessedFile:
    """Result of processing a single uploaded file."""
    original_name: str
    file_type: str      # "pdf", "image", "docx", "txt", "csv", "xlsx"
    mime_type: str
    size_bytes: int
    file_id: str = ""           # stable UUID per file in this thread
    local_path: str = ""        # ./uploads/{thread_id}/{file_id}_{filename}
    # Content routing (one or more may be set)
    gemini_uri: str = ""        # Gemini Files API URI
    gemini_name: str = ""       # Gemini handle e.g. "files/abc123"
    gemini_expiry: str = ""     # ISO 8601 expiry
    extracted_text: str = ""    # DOCX / XLSX / fallback text
    chromadb_collection: str = ""   # large PDFs stored in ChromaDB
    page_count: int = 0
    gemini_supported: bool = False
    error: str | None = None
    # Mirrors thread_files.ocr_status. Set to OCR_STATUS_UNREADABLE when the
    # readability gate withheld an image's OCR output; persisted after the row
    # is inserted (save_thread_file does not write this column) so a later
    # "use it anyway" can find the file and re-run it without a re-upload.
    ocr_status: str = ""
    # Gap #3 (2026-09-02): classified document kind — one of
    # core.file_classifier.ALL_KINDS or "" when the classifier didn't
    # run (extraction failure, empty text) OR "other" when the
    # classifier ran but couldn't confidently categorise. Drives
    # orchestrator routing hints and per-kind specialised prompts.
    file_kind: str = ""
    file_kind_confidence: float = 0.0
    # Gap #8 (2026-09-02): UUID minted per multipart upload request in
    # core.gateway. All files uploaded in the same request share the
    # same batch_id. `agents.memory._restore_file_context` groups files
    # by batch_id (deterministic) instead of by the fragile
    # ±10-second `created_at` window, so double-clicks and slow-save
    # edge cases no longer merge or split batches incorrectly. Empty
    # for legacy rows (pre-migration); those fall back to the timestamp
    # path in the restore code.
    batch_id: str = ""
    # Reading status of a PDF's pages, 1-based (core/page_status.py). Set by
    # the page-by-page OCR paths in `process_files`: pages that could not be
    # read, pages not reached in the time the request had, and (when a
    # background reader took the late pages over) pages still being read.
    pages_failed: list[int] = field(default_factory=list)
    pages_late: list[int] = field(default_factory=list)
    pages_pending: list[int] = field(default_factory=list)
    # The copy of the PDF the OCR read (the compressed one when compression
    # ran): the per-page OCR cache is keyed by its hash, so whoever reads the
    # remaining pages later must read this file, not the original.
    ocr_path: str = ""


@dataclass
class FileContext:
    """Aggregated result of processing all uploaded files for one turn.

    Phase F (2026-06-28): single text pipeline. inline_text and
    gemini_file_parts fields removed; content lives in ChromaDB.

    2026-06-29: ``to_dict()`` also surfaces ``extracted_texts`` so that
    downstream agents (notably Drafting, which wants the *entire* uploaded
    document — not semantic-search chunks) have a Chroma-independent path
    to the facts. When the ChromaDB embed step times out (the documented
    pool-exhaustion incident from 2026-06-28), ``chromadb_collections`` is
    empty but ``extracted_texts`` still carries the PDF/DOCX/XLSX/CSV text
    that PyMuPDF/python-docx/etc. already produced — so the Drafting prompt
    has factual anchors instead of falling back to placeholder boilerplate.
    """
    files: list[ProcessedFile] = field(default_factory=list)
    chromadb_collections: list[str] = field(default_factory=list)
    summary: str = ""
    file_names: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        """Serialize for LangGraph state (JSON-serializable)."""
        extracted_texts = [
            _extracted_text_entry(pf)
            for pf in self.files
            if pf.extracted_text
        ]
        # Gap #3: per-file classifier verdicts surfaced to state so the
        # orchestrator + Document agent can consume them without a
        # ProcessedFile import. `kind` is "" when the classifier didn't
        # run (extraction failed) or "other" when it couldn't decide.
        file_kinds = [
            {
                "name": pf.original_name,
                "kind": pf.file_kind or "",
                "confidence": pf.file_kind_confidence or 0.0,
            }
            for pf in self.files
        ]
        return {
            "chromadb_collections": self.chromadb_collections,
            "summary": self.summary,
            "file_names": self.file_names,
            "extracted_texts": extracted_texts,
            "file_kinds": file_kinds,
        }


def _extracted_text_entry(pf: ProcessedFile) -> dict:
    """One `extracted_texts` entry. A PDF also carries its page count and
    which pages are not in the text (core.page_status.status_from_entry), so
    an agent can say what it has not seen without re-reading the markers."""
    entry: dict = {"name": pf.original_name, "text": pf.extracted_text}
    if pf.file_type == "pdf":
        entry["page_count"] = pf.page_count
        entry["pages_failed"] = list(pf.pages_failed)
        entry["pages_late"] = list(pf.pages_late)
        entry["pages_pending"] = list(pf.pages_pending)
    return entry


def _queue_late_pages(pf: ProcessedFile, thread_id: str, text: str) -> str:
    """Hand a PDF's pages not read in time to the background reader
    (core/file_ocr_jobs.py). On success the pages move from `pages_late` to
    `pages_pending` and the returned text marks them still-being-read; on
    any failure (jobs off, no runner alive, database error) nothing changes
    and the pages stay not-read-in-time, which tells the user to send the
    file again. Blocking (database): call it in a thread."""
    if not pf.pages_late or not thread_id or not pf.file_id:
        return text
    try:
        from core.file_ocr_jobs import (
            get_file_ocr_jobs, jobs_enabled, mark_pending, runner_alive,
        )
        if not jobs_enabled():
            return text
        jobs = get_file_ocr_jobs()
        if not runner_alive(jobs.store):
            log.warning("Pages not read in time, and no runner to read them later",
                        file=pf.original_name, pages=len(pf.pages_late))
            return text
        pages0 = [p - 1 for p in pf.pages_late]
        jobs.enqueue(thread_id=thread_id, file_id=pf.file_id,
                     file_name=pf.original_name,
                     pdf_path=pf.ocr_path or pf.local_path,
                     page_count=pf.page_count, pages=pages0)
    except Exception as e:
        log.error("Could not queue the pages not read in time",
                  file=pf.original_name, error=str(e)[:200])
        return text
    pf.pages_pending = list(pf.pages_late)
    pf.pages_late = []
    pf.ocr_status = OCR_STATUS_PENDING
    return mark_pending(text, pages0)


def _unread_pages_message(name: str, page_count: int, failed, late,
                          pending=()) -> str:
    """The `partial_read_warning` text for pages missing from a PDF (page
    numbers 1-based). Says which pages, why, and what the user can do."""
    of = f" of {page_count}" if page_count else ""
    bits: list[str] = []
    if pending:
        bits.append(f"{len(pending)}{of} pages of \"{name}\" are still being "
                    f"read (pages {_status_page_ranges(pending)}). My answer "
                    f"covers only the pages read so far; ask again in a few "
                    f"minutes to include the rest.")
    if late:
        bits.append(f"{len(late)}{of} pages of \"{name}\" were not read in "
                    f"time (pages {_status_page_ranges(late)}). My answer "
                    f"covers the other pages. Send the file again to include "
                    f"the rest; the pages already read are kept.")
    if failed:
        bits.append(f"{len(failed)}{of} pages of \"{name}\" could not be "
                    f"read (pages {_status_page_ranges(failed)}). A clearer "
                    f"copy would fill the gaps.")
    return " ".join(bits)


# --- Validation ---

def validate_upload(filename: str, size_bytes: int) -> str | None:
    """Return error message if file is invalid, else None."""
    ext = Path(filename).suffix.lower()
    if ext not in ALLOWED_EXTENSIONS:
        return f"Unsupported file type: {ext}. Allowed: {', '.join(sorted(ALLOWED_EXTENSIONS))}"
    size_mb = size_bytes / (1024 * 1024)
    if size_mb > MAX_FILE_SIZE_MB:
        return f"File too large ({size_mb:.1f} MB). Max: {MAX_FILE_SIZE_MB} MB"
    return None


# Seconds to allow LibreOffice to turn one .doc into .docx. A legacy Word
# file is small; the ceiling only guards against a hung soffice process.
DOC_CONVERT_TIMEOUT_S = 90


def _convert_doc_to_docx_sync(src_path: str, out_dir: str) -> str | None:
    """Convert a legacy binary ``.doc`` to ``.docx`` with LibreOffice.

    Returns the output path, or ``None`` when LibreOffice is unavailable or
    the conversion fails for any reason (so the caller treats the attachment
    as unreadable rather than drafting from an empty source).

    Each call uses a private, throwaway LibreOffice user profile so parallel
    conversions — and the PDF-export path, which also drives ``soffice`` —
    cannot collide on the shared default profile lock.
    """
    import subprocess
    import tempfile
    soffice = shutil.which("soffice") or shutil.which("libreoffice")
    if not soffice:
        log.warning("Cannot convert .doc: LibreOffice (soffice) not on PATH")
        return None
    profile = tempfile.mkdtemp(prefix="lo_doc_")
    try:
        proc = subprocess.run(
            [soffice, f"-env:UserInstallation=file://{profile}",
             "--headless", "--convert-to", "docx",
             "--outdir", out_dir, src_path],
            capture_output=True, timeout=DOC_CONVERT_TIMEOUT_S, check=False,
        )
        out_path = os.path.join(out_dir, Path(src_path).stem + ".docx")
        if (proc.returncode == 0 and os.path.exists(out_path)
                and os.path.getsize(out_path) > 0):
            return out_path
        log.warning(".doc -> .docx conversion produced no output",
                    returncode=proc.returncode,
                    stderr=(proc.stderr or b"")[:200])
        return None
    except subprocess.TimeoutExpired:
        log.warning(".doc -> .docx conversion timed out",
                    timeout_s=DOC_CONVERT_TIMEOUT_S)
        return None
    except Exception as e:
        log.warning(".doc -> .docx conversion failed", error=str(e)[:200])
        return None
    finally:
        shutil.rmtree(profile, ignore_errors=True)


async def convert_doc_to_docx(src_path: str, out_dir: str) -> str | None:
    """Async wrapper: run the blocking LibreOffice conversion off the loop."""
    return await asyncio.to_thread(_convert_doc_to_docx_sync, src_path, out_dir)


# --- PDF helpers ---

# --- Garbled text-layer detector (Latin-script PDFs) ---
#
# PyMuPDF returns gibberish when a PDF font has Identity-H encoding without
# a ToUnicode CMap, when the embedded text was OCR'd by a low-quality engine,
# or when the page contains vector-outlined glyphs. Symptoms include:
#   - Many tokens with no vowels ("PHHC vvm rrr")
#   - 5+ consonants in a row (real English: <2%)
#   - Repeated chars like "iiiii" or "1111"
#   - Mostly numeric or single-char fragments
#
# Without this check, the bad text pollutes the Document agent's grounding
# anchor and the Gemini multimodal call hallucinates specific names/numbers
# (root cause of the "IIT Roorkee" misread on the Chandigarh DPR matter where
# the actual document says "IIT Ropar").
#
# Designed to be:
#   - Latin-script specific (defers to other checks for Devanagari/Tamil/etc.)
#   - Tolerant of legal acronyms (PHHC, NGT, IIT, SWM, DPR, BNS, etc.)
#   - Tolerant of imperfect-but-readable OCR ("apphcation", "Honb1e")
#   - Strict on actual gibberish (broken CMaps, page-as-noise)
#
# References:
#   - PyMuPDF maintainer's official advice: OCR fallback for broken CMaps
#     (PyMuPDF Discussion #3801)
#   - firecrawl/pdf-inspector (Rust): per-PDF font-structural detection — we
#     achieve similar discrimination with cheaper text-statistics signals

_GARBLE_VOWELS = frozenset("aeiouyAEIOUY")
_GARBLE_CONS_RUN_RE = re.compile(r"[^aeiouyAEIOUY\s\d\W_]{5,}")
_GARBLE_REPEAT_RE = re.compile(r"(.)\1{3,}")
_GARBLE_TOKEN_RE = re.compile(r"[A-Za-z]{3,}")

# --- Script-aware text-quality detection (all scripts, not just Latin) ---
#
# Indian-language PDFs (Kannada, Hindi, Tamil, Telugu, Malayalam, Bengali,
# Marathi, Gujarati, Punjabi, Odia, ...) routinely ship with broken font
# encodings — an Identity-H CMap with no ToUnicode table, or a Devanagari/
# Kannada glyph set mislabelled as WinAnsiEncoding — so PyMuPDF returns either
# U+FFFD replacement chars or a deterministic-but-wrong Latin/Latin-Extended
# soup ("ªÉÉ´ÉlÉ" for real Kannada/Devanagari). See PyMuPDF Discussions/Issues
# #3801, #3799, #4805, #4701 — the maintainer's advice is "fall back to OCR".
#
# The Latin-script garble heuristics above can't see this (the bad output isn't
# Latin words), so we add a *script-coherence* check: real text is dominated by
# one or two coherent scripts with very few U+FFFD and very little Latin-Extended
# "dump-zone" noise; broken-CMap output is the opposite.

# Inclusive Unicode-block ranges for the scripts we care about. Order matters
# only for the first-match lookup in _script_of(); ranges don't overlap.
_SCRIPT_BLOCKS: tuple[tuple[int, int, str], ...] = (
    (0x0900, 0x097F, "devanagari"),   # Hindi, Marathi, Sanskrit, Nepali, Konkani
    (0x0980, 0x09FF, "bengali"),      # Bengali, Assamese
    (0x0A00, 0x0A7F, "gurmukhi"),     # Punjabi
    (0x0A80, 0x0AFF, "gujarati"),
    (0x0B00, 0x0B7F, "oriya"),        # Odia
    (0x0B80, 0x0BFF, "tamil"),
    (0x0C00, 0x0C7F, "telugu"),
    (0x0C80, 0x0CFF, "kannada"),
    (0x0D00, 0x0D7F, "malayalam"),
    (0x0D80, 0x0DFF, "sinhala"),
    (0x0E00, 0x0E7F, "thai"),
    (0x0E80, 0x0EFF, "lao"),
    (0x1000, 0x109F, "myanmar"),
    (0x0F00, 0x0FFF, "tibetan"),
    (0x3040, 0x30FF, "kana"),         # Hiragana + Katakana
    (0x3400, 0x4DBF, "cjk"),          # CJK Extension A
    (0x4E00, 0x9FFF, "cjk"),          # CJK Unified Ideographs
    (0xAC00, 0xD7AF, "hangul"),
    (0x0600, 0x06FF, "arabic"),
    (0x0750, 0x077F, "arabic"),       # Arabic Supplement
    (0x0590, 0x05FF, "hebrew"),
    (0x0400, 0x04FF, "cyrillic"),
    (0x0370, 0x03FF, "greek"),
)

# Latin-1 Supplement + Latin Extended-A/B + Latin Extended Additional. The
# *letters* in this zone are accented Latin in legitimate text — but it is also
# exactly where broken Identity-H CMaps for Indic fonts dump their gibberish, so
# we keep it as its own bucket rather than lumping it with plain ASCII Latin.
_LATIN_EXT_RANGES: tuple[tuple[int, int], ...] = ((0x00A0, 0x024F), (0x1E00, 0x1EFF))


def _script_of(ch: str) -> str | None:
    """Return a coarse script name for a *letter* character, or None for
    digits / punctuation / symbols / whitespace / control chars.

    Buckets: "latin" (ASCII letters), "latin_ext" (accented + Latin Extended —
    also the broken-CMap dump zone), a named non-Latin script, or
    "other_letter" (a letter in some script we don't enumerate).
    """
    o = ord(ch)
    if o < 0x80:
        return "latin" if ch.isalpha() else None
    for lo, hi, name in _SCRIPT_BLOCKS:
        if lo <= o <= hi:
            return name
    for lo, hi in _LATIN_EXT_RANGES:
        if lo <= o <= hi:
            return "latin_ext" if ch.isalpha() else None
    # Everything else: only count it if Python considers it a letter (covers
    # less-common scripts we don't enumerate); otherwise ignore.
    return "other_letter" if ch.isalpha() else None


def _script_profile(text: str, sample_chars: int = 20_000) -> dict:
    """Profile the script composition of a text sample.

    Returns:
      {
        "letters": int,                 # total letter chars considered
        "by_script": {script: count},   # includes "latin", "latin_ext", named scripts
        "replacement": int,             # count of U+FFFD
        "replacement_ratio": float,     # U+FFFD / (letters + U+FFFD)
        "latin_ext_ratio": float,       # latin_ext / letters
        "dominant": str | None,         # script with the most letters (excl. latin_ext)
        "dominant_ratio": float,        # dominant count / letters
        "nonlatin_letters": int,        # letters in named non-Latin scripts
      }
    """
    sample = text[:sample_chars] if text else ""
    by_script: dict[str, int] = {}
    replacement = 0
    for ch in sample:
        if ch == "�":
            replacement += 1
            continue
        s = _script_of(ch)
        if s is not None:
            by_script[s] = by_script.get(s, 0) + 1

    letters = sum(by_script.values())
    latin_ext = by_script.get("latin_ext", 0)
    # "Real" scripts = everything except the latin_ext dump-zone bucket.
    real = {k: v for k, v in by_script.items() if k != "latin_ext"}
    dominant, dominant_n = (None, 0)
    for k, v in real.items():
        if v > dominant_n:
            dominant, dominant_n = k, v
    nonlatin_letters = sum(
        v for k, v in by_script.items()
        if k not in ("latin", "latin_ext")
    )
    denom = letters + replacement
    return {
        "letters": letters,
        "by_script": by_script,
        "replacement": replacement,
        "replacement_ratio": (replacement / denom) if denom else 0.0,
        "latin_ext_ratio": (latin_ext / letters) if letters else 0.0,
        "dominant": dominant,
        "dominant_ratio": (dominant_n / letters) if letters else 0.0,
        "nonlatin_letters": nonlatin_letters,
    }


def _is_garbled_by_script(profile: dict) -> tuple[bool, str]:
    """Language-agnostic garble signal from a script profile.

    A text layer is "garbled" when it shows broken-CMap fingerprints:
      - many U+FFFD replacement chars (font has no ToUnicode for these glyphs), or
      - a large share of letters in the Latin-Extended dump-zone with no coherent
        dominant script (the deterministic-but-wrong mojibake case), or
      - no single script accounts for even ~45% of letters while there is
        meaningful dump-zone / replacement noise (incoherent soup), or
      - a real non-Latin script is present but is heavily contaminated by
        Latin-Extended dump-zone chars (partial broken-CMap — same font, some
        spans correct, some declared WinAnsi; this is the original Devanagari
        FIR-PDF failure mode, now generalised to Kannada/Tamil/Telugu/...).

    Returns (is_garbled, reason). Conservative on purpose — a clean bilingual
    English+Kannada legal PDF has low U+FFFD, low latin_ext, and a clear
    dominant script, so it is *not* flagged.
    """
    letters = profile["letters"]
    repl_ratio = profile["replacement_ratio"]
    ext_ratio = profile["latin_ext_ratio"]
    dom_ratio = profile["dominant_ratio"]
    nonlatin = profile["nonlatin_letters"]
    latin_ext_n = profile["by_script"].get("latin_ext", 0)

    if repl_ratio >= 0.05:
        return True, f"replacement_chars={repl_ratio:.2%}"
    # Partial broken-CMap on a real non-Latin script (correct spans + mojibake
    # spans of the same font). Mirrors the legacy `garbled > clean_deva*0.2`
    # Devanagari check, generalised to all non-Latin scripts. The extra absolute
    # + total-ratio gates keep a few accented Latin names (Müller, François) in a
    # doc that happens to contain a short non-Latin quote from being flagged.
    if (nonlatin >= 50 and latin_ext_n >= 20
            and latin_ext_n >= nonlatin * 0.15 and ext_ratio >= 0.05):
        return True, f"nonlatin_contaminated latin_ext={latin_ext_n}/nonlatin={nonlatin}"
    # Need enough signal to judge coherence at all.
    if letters >= 200:
        if ext_ratio >= 0.25 and dom_ratio < 0.45:
            return True, f"latin_ext_dump={ext_ratio:.2%},dominant={dom_ratio:.2%}"
        if ext_ratio >= 0.10 and (ext_ratio + repl_ratio) >= 0.20 and dom_ratio < 0.45:
            return True, f"incoherent latin_ext={ext_ratio:.2%}+repl={repl_ratio:.2%}"
    return False, "clean"


def _score_text_quality(text: str, sample_chars: int = 20_000) -> dict:
    """Score a single block of extracted text for grounding-quality.

    Returns {"verdict": str, "score": int, "metrics": dict}. Verdicts:
      - "garbled":   text-layer is unreliable, prefer Vision OCR
      - "clean":     usable as grounding anchor
      - "non_latin": dominated by a coherent non-Latin script (looks fine —
                     deferred to the language-aware downstream handling)
      - "empty"/"too_short": insufficient signal to decide
    """
    if not text:
        return {"verdict": "empty", "score": 0, "metrics": {}}

    sample = text[:sample_chars]
    raw_tokens = sample.split()
    if not raw_tokens:
        return {"verdict": "empty", "score": 0, "metrics": {}}

    # Token-repetition-loop check. Gemini Vision on handwritten Indic
    # scripts occasionally enters a degenerate loop where a single 1-3-char
    # abbreviation (e.g. Devanagari `ज.`) is emitted thousands of times.
    # The Latin-script word-statistics below cannot see this; the broken-
    # CMap check below cannot see it either (the script profile looks
    # perfectly Devanagari). Real prose never has one token > 15% of
    # tokens; we flag > 30% as a clear loop signature. Runs *before* the
    # script check so a loop in ANY script is caught. See the WhatsApp
    # Scan 2026-07-20 incident.
    if len(raw_tokens) >= 50:
        from collections import Counter
        top_tok, top_n = Counter(raw_tokens).most_common(1)[0]
        top_ratio = top_n / len(raw_tokens)
        if top_ratio > 0.30:
            return {
                "verdict": "garbled",
                "score": 100,
                "metrics": {"reason": "token_loop",
                            "top_token": top_tok[:20],
                            "top_ratio": round(top_ratio, 3),
                            "total_tokens": len(raw_tokens)},
            }

    # A language-agnostic broken-CMap check (U+FFFD soup, Latin-Extended
    # dump zone, no coherent dominant script). This catches garbled Kannada /
    # Hindi / Tamil / etc. text layers that the Latin word-statistics below
    # can't see. Runs for *every* script, including Latin.
    profile = _script_profile(sample, sample_chars=sample_chars)
    garbled_by_script, gb_reason = _is_garbled_by_script(profile)
    if garbled_by_script:
        return {
            "verdict": "garbled",
            "score": 98,
            "metrics": {"reason": gb_reason,
                        "replacement_ratio": round(profile["replacement_ratio"], 3),
                        "latin_ext_ratio": round(profile["latin_ext_ratio"], 3),
                        "dominant": profile["dominant"],
                        "dominant_ratio": round(profile["dominant_ratio"], 3)},
        }

    # If the text is dominated by a *coherent* non-Latin script, the Latin
    # word-statistics below don't apply — the text looks fine. Defer.
    non_latin = profile["nonlatin_letters"]
    latin_alpha = profile["by_script"].get("latin", 0)
    if non_latin > 0 and non_latin > latin_alpha * 0.5:
        return {
            "verdict": "non_latin",
            "score": 0,
            "metrics": {"non_latin_chars": non_latin, "latin_chars": latin_alpha,
                        "dominant": profile["dominant"],
                        "dominant_ratio": round(profile["dominant_ratio"], 3)},
        }

    alpha_tokens = _GARBLE_TOKEN_RE.findall(sample)
    long_tokens = [t for t in alpha_tokens if len(t) >= 4]
    alpha_coverage = len(alpha_tokens) / len(raw_tokens) if raw_tokens else 0.0

    # Strong-noise short-circuit — text is dominated by numbers, single chars,
    # or non-alphabetic fragments. Real legal docs have alpha_coverage > 0.5.
    if len(raw_tokens) >= 50 and alpha_coverage < 0.30:
        return {
            "verdict": "garbled",
            "score": 99,
            "metrics": {"alpha_coverage": round(alpha_coverage, 3),
                        "raw_tokens": len(raw_tokens),
                        "alpha_tokens": len(alpha_tokens),
                        "reason": "low_alpha_coverage"},
        }

    if len(long_tokens) < 50:
        return {"verdict": "too_short", "score": 0,
                "metrics": {"long_tokens": len(long_tokens),
                            "alpha_coverage": round(alpha_coverage, 3)}}

    no_vowel = sum(1 for t in long_tokens if not any(c in _GARBLE_VOWELS for c in t))
    no_vowel_ratio = no_vowel / len(long_tokens)
    cons_run = sum(1 for t in long_tokens if _GARBLE_CONS_RUN_RE.search(t))
    cons_run_ratio = cons_run / len(long_tokens)
    repeat_heavy = sum(1 for t in long_tokens if _GARBLE_REPEAT_RE.search(t))
    repeat_ratio = repeat_heavy / len(long_tokens)
    avg_len = sum(len(t) for t in long_tokens) / len(long_tokens)

    score = 0
    score += int(no_vowel_ratio > 0.20)   # real English: ~2-5%; legal acronyms allowed
    score += int(cons_run_ratio > 0.08)   # 5+ consonants in a row is rare
    score += int(cons_run_ratio > 0.15)   # severe — broken-CMap signature
    score += int(repeat_ratio > 0.08)     # "iiii", "1111" patterns
    score += int(avg_len < 3.5 or avg_len > 9.0)
    score += int(alpha_coverage < 0.50)

    return {
        "verdict": "garbled" if score >= 2 else "clean",
        "score": score,
        "metrics": {"long_tokens": len(long_tokens),
                    "alpha_coverage": round(alpha_coverage, 3),
                    "no_vowel_ratio": round(no_vowel_ratio, 3),
                    "cons_run_ratio": round(cons_run_ratio, 3),
                    "repeat_ratio": round(repeat_ratio, 3),
                    "avg_token_len": round(avg_len, 2)},
    }


def _detect_garbled_pdf(per_page_texts: list[str]) -> dict:
    """Decide whether the PDF's text-layer is unreliable enough to warrant
    falling back to Vision OCR.

    A PDF is flagged "garbled" when either:
      (a) the aggregate full-text score is >=2, OR
      (b) >=10% of pages individually score as garbled

    Returns:
      {
        "garbled": bool,
        "garbled_pages": list[int],      # 0-indexed page numbers needing re-OCR
        "garbled_pct": float,            # percentage of bad pages
        "page_count": int,
        "full_score": int,
      }
    """
    page_count = len(per_page_texts)
    if page_count == 0:
        return {"garbled": False, "garbled_pages": [], "garbled_pct": 0.0,
                "page_count": 0, "full_score": 0}

    bad_pages: list[int] = []
    for i, ptext in enumerate(per_page_texts):
        if not ptext or not ptext.strip():
            continue
        page_score = _score_text_quality(ptext, sample_chars=10_000)
        if page_score["verdict"] == "garbled":
            bad_pages.append(i)

    full_text = "\n\n".join(per_page_texts)
    full = _score_text_quality(full_text, sample_chars=20_000)
    garbled_pct = (len(bad_pages) / page_count) * 100

    is_garbled = (full["verdict"] == "garbled") or (garbled_pct >= 10.0)
    return {
        "garbled": is_garbled,
        "garbled_pages": bad_pages,
        "garbled_pct": round(garbled_pct, 1),
        "page_count": page_count,
        "full_score": full["score"],
    }


# --- Scanner-app OCR layers ------------------------------------------------
#
# 2026-10-29: a lawyer uploaded a 3-page handwritten Hindi client statement
# saved through a phone scanner app (producer iLovePDF). Each page was one
# full-page JPEG plus an OCR text layer of Devanagari word-salad:
#
#     जा ऐ सिर e IR सि मा सवार निवासी चन्युवसी 7 T लागा की चिता BT ATt~y
#
# Every garble check above passed it. `_is_garbled_by_script` looks for
# broken-CMap fingerprints (U+FFFD, the Latin-Extended dump zone, no
# dominant script) and this layer has none: 72% coherent Devanagari letters,
# no replacement characters. `_score_text_quality` therefore returned
# `non_latin`, the layer was kept as the document's content, Vision OCR
# never ran, and the drafting agent built a placeholder petition from junk
# "case facts" — while Vision OCR on the same pages reads the handwriting
# cleanly (names, dates, every ground).
#
# The layer is not mojibake; it is a weak OCR engine's honest output on
# handwriting. What separates it from a usable OCR layer is its SHAPE, not
# its script. Measured on the incident file against every scanned control
# we had (an Adobe-Scan Hindi deposition form, five English scanned filings,
# two more junk pages from other scanner-app uploads), per page:
#
#                               junk pages     clean scanned pages
#     tokens of <= 2 chars      0.60 - 0.71    <= 0.30
#     single Latin letters      0.15 - 0.18    <= 0.06
#     tokens per text line      1.7  - 2.5     >= 2.9
#     Latin share of letters    0.36 - 0.74    0.01 - 1.00   (NOT usable:
#                                               a bilingual Hindi form
#                                               scored 0.31)
#
# A page is junk when two of the three shape signals fire. Born-digital pages
# with a low tokens-per-line figure (tables of contents, cause lists) are
# never judged because the check runs only on pages that are placed raster
# images (`_page_image_coverage`). The cost of a false positive is one
# Vision OCR pass over a scan that already had a passable layer — the same
# path a scan with no layer takes, hash-cached, and at worst quality-neutral.
# The cost of a false negative is the incident above.
#
# 2026-11-10: a second shape. A scanned TYPED Gujarati document carried a
# layer in which an English-only OCR engine had read the Gujarati letters as
# Latin soup with digits and punctuation glued in. Illustrative tokens of
# the same shape (invented, not from the file):
#
#     Kvobta-rr  u27,83,  Pmmeka ) )4(  zuvkqoR,  hn..37.tKOOM  q58-2
#
# Its tokens are long, so the shape signals above stay quiet (one of three on
# any page), and the Latin garble check calls every page "too short" because
# fewer than 50 tokens are pure letters. The layer went to the drafter as the
# case facts; the draft was a cheque-dishonour complaint built on placeholders
# and two invented cheque particulars. What separates this layer is CONTENT,
# not shape: almost nothing in it is a word. Measured on the 231
# image-backed, Latin-dominant pages of 79 local PDFs:
#
#                                  this file     junk elsewhere  clean text
#     word-like tokens (below)     0.11 - 0.22   <= 0.25         >= 0.40 *
#     English / Roman-Hindi        0.01 - 0.04   <= 0.05
#       function words
#
#     * when function words are under 0.06. Every kept page between 0.28 and
#       0.40 was itself part-junk: handwritten Hindi chargesheet pages read
#       as Latin around a few printed English labels.
#
# A word-like token is, after splitting on "/" and trimming edge punctuation,
# two or more ASCII letters with a vowel and no lower-to-upper case flip
# inside ("zuvkqoR"). A Latin-dominant page (>= 60% of its letters ASCII) is
# junk when BOTH ratios are under their limits, whatever the shape score
# says. Devanagari layers never reach this rule; the bilingual deposition
# form above does (its letters are mostly Latin) and stays on its real
# English words. Across the 79 files the rule
# changed four: this one (6 of 6 pages), a Hindi notice read as symbol soup
# (2 of 2), eight more handwritten pages of that chargesheet, and one
# broken-font Marathi FIR page. No clean page was flagged.

_SCANNER_LAYER_MIN_COVERAGE = 0.75      # page is a placed raster image
_SCANNER_LAYER_MIN_TOKENS = 60          # below this we cannot tell (stamps, cover pages)
_SCANNER_LAYER_SHORT_TOKEN_RATIO = 0.45  # junk 0.60-0.71, clean <= 0.30
_SCANNER_LAYER_SINGLE_LATIN_RATIO = 0.10  # junk 0.15-0.18, clean <= 0.06
_SCANNER_LAYER_TOKENS_PER_LINE = 2.6    # junk 1.7-2.5, clean >= 2.9
_SCANNER_LAYER_WHOLE_DOC_PCT = 50.0     # this share of junk pages -> re-OCR the whole file
# Content rule for Latin-dominant layers (2026-11-10, see above).
_SCANNER_LAYER_LATIN_DOMINANT = 0.60    # share of letters that are ASCII
_SCANNER_LAYER_MAX_WORDLIKE = 0.28      # junk <= 0.25, real >= 0.32
_SCANNER_LAYER_MAX_FUNCTION_WORDS = 0.06  # junk 0.00-0.04, real >= 0.08
_SCANNER_EDGE_PUNCT = ".,;:!?()[]{}<>'\"`~-—–_/\\|*&%$#@^+=“”‘’"
_SCANNER_VOWEL_RE = re.compile(r"[aeiouyAEIOUY]")
_SCANNER_CASE_FLIP_RE = re.compile(r"[a-z][A-Z]")
# Small and closed on purpose: the commonest English function words plus the
# Roman-Hindi ones a transliterated statement or chat print-out would carry.
_SCANNER_FUNCTION_WORDS = frozenset("""
the of and to in a an is are was were be been by for on with as at or from
that this which it its under said shall has have had not no his her he she
they their them we our us you your any all such into upon if than then there
these those who whom whose being do does did per vide sir
ki ka ke hai se me mein ko aur nahi ne par bhi tha thi
""".split())


def _latin_content_metrics(tokens: list[str], text: str) -> dict:
    """Latin share of letters, word-like token ratio and function-word ratio.

    Tokens are split on "/" first, so slash-joined real words ("and/or",
    "S/o", "UPI/412345678901/RAMESH" in a scanned statement) are judged one
    by one rather than as a single non-word.
    """
    letters = [c for c in text if c.isalpha()]
    latin_share = (sum(1 for c in letters if c.isascii()) / len(letters)) if letters else 0.0
    parts = [p for tok in tokens for p in tok.split("/") if p]
    n = len(parts) or 1
    wordlike = function = 0
    for tok in parts:
        t = tok.strip(_SCANNER_EDGE_PUNCT)
        if t.lower() in _SCANNER_FUNCTION_WORDS:
            function += 1
        if (len(t) >= 2 and t.isascii() and t.isalpha()
                and _SCANNER_VOWEL_RE.search(t)
                and not _SCANNER_CASE_FLIP_RE.search(t)):
            wordlike += 1
    return {
        "latin_share": latin_share,
        "wordlike_ratio": wordlike / n,
        "function_word_ratio": function / n,
    }


def _score_scanner_layer(text: str) -> dict:
    """Score one page's text layer: is it a scanner app's junk OCR?

    Returns {"verdict": "junk" | "ok" | "too_short", "score": int,
    "rule": "shape" | "latin_content" | None, "metrics": {...}}.

    Two independent rules; either one makes the page junk:
      - shape (script-agnostic): two of the three token-shape and
        line-fragmentation signals fire. Catches Devanagari word-salad and
        short-token Latin soup from handwriting.
      - latin_content: a Latin-dominant layer in which almost no token is a
        word and function words are all but absent. Catches long-token soup,
        such as typed Gujarati read by an English-only OCR engine.
    """
    tokens = (text or "").split()
    if len(tokens) < _SCANNER_LAYER_MIN_TOKENS:
        return {"verdict": "too_short", "score": 0, "rule": None,
                "metrics": {"tokens": len(tokens)}}

    lines = [ln for ln in text.splitlines() if ln.strip()]
    short = sum(1 for t in tokens if len(t) <= 2) / len(tokens)
    single_latin = sum(
        1 for t in tokens if len(t) == 1 and t.isascii() and t.isalpha()
    ) / len(tokens)
    tokens_per_line = len(tokens) / max(1, len(lines))

    score = 0
    score += int(short >= _SCANNER_LAYER_SHORT_TOKEN_RATIO)
    score += int(single_latin >= _SCANNER_LAYER_SINGLE_LATIN_RATIO)
    score += int(tokens_per_line <= _SCANNER_LAYER_TOKENS_PER_LINE)

    content = _latin_content_metrics(tokens, text)
    latin_junk = (
        content["latin_share"] >= _SCANNER_LAYER_LATIN_DOMINANT
        and content["wordlike_ratio"] < _SCANNER_LAYER_MAX_WORDLIKE
        and content["function_word_ratio"] < _SCANNER_LAYER_MAX_FUNCTION_WORDS
    )

    rule = "shape" if score >= 2 else ("latin_content" if latin_junk else None)
    return {
        "verdict": "junk" if rule else "ok",
        "score": score,
        "rule": rule,
        "metrics": {
            "tokens": len(tokens),
            "short_token_ratio": round(short, 3),
            "single_latin_ratio": round(single_latin, 3),
            "tokens_per_line": round(tokens_per_line, 2),
            "latin_share": round(content["latin_share"], 3),
            "wordlike_ratio": round(content["wordlike_ratio"], 3),
            "function_word_ratio": round(content["function_word_ratio"], 3),
        },
    }


def _detect_junk_ocr_layer(
    per_page_texts: list[str], per_page_coverage: list[float],
) -> dict:
    """Find the pages whose text layer is a scanner app's junk OCR.

    Only pages that are placed raster images (coverage >=
    `_SCANNER_LAYER_MIN_COVERAGE`) and carry enough text to judge are
    scored. Every junk page is re-read on its own by the upload path
    (`_vision_ocr_pdf_pages`), so the cost is proportional to the bad pages:
    a 115-page chargesheet with 18 handwritten pages re-reads 18 pages, not
    115. When junk pages are at least `_SCANNER_LAYER_WHOLE_DOC_PCT` of the
    file (the 3-page handwritten statement: 100%) the whole-document Vision
    OCR path is cheaper and simpler, and `whole_doc` says so.

    Returns {"junk": bool (any junk page), "whole_doc": bool,
    "junk_pages": [0-indexed], "checked_pages": int, "junk_pct": float,
    "page_count": int}.
    """
    page_count = len(per_page_texts)
    junk_pages: list[int] = []
    checked = 0
    for i, ptext in enumerate(per_page_texts):
        cov = per_page_coverage[i] if i < len(per_page_coverage) else 0.0
        if cov < _SCANNER_LAYER_MIN_COVERAGE or not (ptext or "").strip():
            continue
        verdict = _score_scanner_layer(ptext)
        if verdict["verdict"] == "too_short":
            continue
        checked += 1
        if verdict["verdict"] == "junk":
            junk_pages.append(i)

    junk_pct = (len(junk_pages) / page_count * 100.0) if page_count else 0.0
    return {
        "junk": bool(junk_pages),
        "whole_doc": bool(junk_pages) and junk_pct >= _SCANNER_LAYER_WHOLE_DOC_PCT,
        "junk_pages": junk_pages,
        "checked_pages": checked,
        "junk_pct": round(junk_pct, 1),
        "page_count": page_count,
    }


def _detect_unread_scanned_pages(
    per_page_texts: list[str], per_page_coverage: list[float],
) -> list[int]:
    """Scanned pages of a text-bearing PDF that have no usable text layer.

    A court bundle mixes typed pages with scans. PyMuPDF returns "" (or a
    page number and a stamp) for a scan nobody ran OCR on, and because the
    file as a whole has text, the scanned-PDF branch never ran: on a
    390-page writ petition 109 pages were invisible to every agent, with no
    warning (2026-11-20).

    Returned, 0-indexed:
      - pages with no text at all and an image over at least
        `_UNREAD_PAGE_MIN_COVERAGE` of the page, and
      - pages that are a placed raster image (coverage >=
        `_SCANNER_LAYER_MIN_COVERAGE`) with fewer than
        `_SCANNER_LAYER_MIN_TOKENS` tokens of text. That is exactly the set
        `_detect_junk_ocr_layer` cannot judge, so every image-backed page
        is either scored there or re-read here.
    A page with no image behind it (a blank or a typed page) is never
    returned.
    """
    out: list[int] = []
    for i, ptext in enumerate(per_page_texts):
        cov = per_page_coverage[i] if i < len(per_page_coverage) else 0.0
        tokens = len((ptext or "").split())
        if tokens == 0:
            if cov >= _UNREAD_PAGE_MIN_COVERAGE:
                out.append(i)
        elif cov >= _SCANNER_LAYER_MIN_COVERAGE and tokens < _SCANNER_LAYER_MIN_TOKENS:
            out.append(i)
    return out


def _extract_pdf_text(file_path: str) -> tuple[str, int]:
    """Extract text from PDF with PyMuPDF. Returns (text, page_count)."""
    import fitz

    doc = fitz.open(file_path)
    page_count = doc.page_count

    if doc.is_encrypted:
        doc.close()
        raise ValueError("PDF is encrypted/password-protected")

    if page_count == 0:
        doc.close()
        raise ValueError("PDF has no pages")

    all_text = []
    for page_num, page in enumerate(doc):
        text = page.get_text("text")
        if text and text.strip():
            all_text.append(f"--- Page {page_num + 1} ---\n{text.strip()}")

    doc.close()
    return "\n\n".join(all_text), page_count


def _extract_pdf_text_per_page(file_path: str) -> tuple[list[str], int]:
    """Extract text per page (without page-marker headers) for garble scoring.

    Mirrors `_extract_pdf_text` but returns the raw per-page list so callers
    can score each page individually for selective re-OCR. Kept for callers
    that only want the text; the upload path uses `_extract_pdf_layer_profile`
    so it also learns which pages are placed raster images.
    """
    pages, _coverages, page_count = _extract_pdf_layer_profile(file_path)
    return pages, page_count


def _page_image_coverage(page) -> float:
    """Share of a page's area covered by placed raster images, 0.0 to 1.0.

    A scanner app (CamScanner, Adobe Scan, iLovePDF, the phone gallery's
    "save as PDF") writes each page as ONE full-page JPEG and, optionally,
    an invisible OCR text layer on top. Coverage near 1.0 is therefore the
    structural tell that whatever text layer exists was produced by that
    app's OCR engine and is of unknown quality. A born-digital page
    (Word export, court e-filing, bare Act) sits at 0.0 even when it carries
    a logo or a small seal. Overlapping images are clipped to the page and
    the sum is clamped. Never raises: 0.0 on any failure means "treat as
    born-digital", which is the previous behaviour.
    """
    try:
        import fitz

        area = float(page.rect.width * page.rect.height)
        if area <= 0:
            return 0.0
        covered = 0.0
        for info in page.get_image_info():
            bbox = info.get("bbox")
            if not bbox:
                continue
            r = fitz.Rect(*bbox) & page.rect
            if r.is_empty:
                continue
            covered += float(r.width * r.height)
        return max(0.0, min(covered / area, 1.0))
    except Exception:
        return 0.0


def _extract_pdf_layer_profile(
    file_path: str,
) -> tuple[list[str], list[float], int]:
    """Per-page text layer AND per-page raster coverage in one pass.

    Returns (per_page_texts, per_page_image_coverage, page_count). The
    coverage list feeds `_detect_junk_ocr_layer`, which only judges pages
    that are placed images; see that function for why.
    """
    import fitz

    doc = fitz.open(file_path)
    page_count = doc.page_count

    if doc.is_encrypted:
        doc.close()
        raise ValueError("PDF is encrypted/password-protected")

    if page_count == 0:
        doc.close()
        raise ValueError("PDF has no pages")

    pages: list[str] = []
    coverages: list[float] = []
    for page in doc:
        pages.append(page.get_text("text") or "")
        coverages.append(_page_image_coverage(page))

    doc.close()
    return pages, coverages, page_count


def _pdf_page_count(file_path: str) -> int:
    """Page count for a stored PDF, 0 when the file cannot be opened."""
    try:
        import fitz

        doc = fitz.open(file_path)
        try:
            return int(doc.page_count)
        finally:
            doc.close()
    except Exception:
        return 0


def _file_hash(file_path: str) -> str:
    """SHA256 hash of a file for OCR cache keying."""
    h = hashlib.sha256()
    with open(file_path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _ocr_cache_path(file_hash: str) -> str:
    """Cache filename includes OCR_CACHE_VERSION so a prompt/model fix
    invalidates every previously-cached result at once."""
    return os.path.join(OCR_CACHE_DIR, f"{file_hash}_{OCR_CACHE_VERSION}.txt")


def _load_ocr_cache(file_hash: str) -> str | None:
    """Return cached OCR text if available, else None.

    Only reads entries produced by the current OCR_CACHE_VERSION — older
    entries (potentially garbage from the pre-fix pipeline) are ignored.
    """
    cache_file = _ocr_cache_path(file_hash)
    if os.path.exists(cache_file):
        try:
            with open(cache_file, "r", encoding="utf-8") as f:
                text = f.read()
            if text.strip():
                log.info("OCR cache hit",
                         hash=file_hash[:12], version=OCR_CACHE_VERSION)
                return text
        except Exception as e:
            log.warning("OCR cache read failed; will re-OCR",
                        hash=file_hash[:12], error=str(e)[:200])
    return None


def _save_ocr_cache(file_hash: str, text: str) -> None:
    """Persist OCR text to disk cache under the current version key."""
    try:
        os.makedirs(OCR_CACHE_DIR, exist_ok=True)
        cache_file = _ocr_cache_path(file_hash)
        with open(cache_file, "w", encoding="utf-8") as f:
            f.write(text)
        log.info("OCR result cached",
                 hash=file_hash[:12], chars=len(text), version=OCR_CACHE_VERSION)
    except Exception as e:
        log.warning("Failed to cache OCR result", error=str(e))


def _render_pdf_pages(
    file_path: str, page_count: int, dpi: int | None = None,
) -> list[tuple[int, str]]:
    """Render all PDF pages to base64 JPEG images. Returns [(page_start, b64), ...]

    Uses JPEG (not PNG) for ~2x smaller payloads on scanned documents.
    DPI defaults to VISION_DPI (96 — V1 baseline). Callers can pass DPI
    explicitly to request the high-DPI path (200) when low-DPI OCR
    produced very thin text (the adaptive-DPI second pass).
    Groups pages into batches of VISION_BATCH_SIZE.
    """
    import base64
    import fitz

    use_dpi = dpi if dpi is not None else VISION_DPI

    doc = fitz.open(file_path)
    batches: list[tuple[int, list[str]]] = []
    current_batch: list[str] = []
    batch_start = 0

    for i in range(page_count):
        page = doc[i]
        pix = page.get_pixmap(dpi=use_dpi)
        # JPEG at quality 85 — ~2x smaller than PNG for scanned docs
        img_bytes = pix.tobytes("jpeg", jpg_quality=85)
        b64 = base64.b64encode(img_bytes).decode("utf-8")
        current_batch.append(b64)

        if len(current_batch) == VISION_BATCH_SIZE:
            batches.append((batch_start, current_batch))
            batch_start = i + 1
            current_batch = []

    if current_batch:
        batches.append((batch_start, current_batch))

    doc.close()
    return batches


# Shared OCR system prompt. Extracted so _ocr_batch (PDF pages) and
# _vision_ocr_image (single image) stay in sync — one prompt, one place to
# edit. The anti-repetition + handwriting-hint clauses were added on
# 2026-07-22 after the WhatsApp Devanagari-scan repetition-loop incident
# (see project memory + audit notes). Prompt-first defense per the
# `feedback_no_mechanical_patterns` rule.
_OCR_PROMPT_BODY = (
    "You are an OCR engine for legal documents. Transcribe ALL visible text "
    "from the image(s) EXACTLY as written.\n"
    "- The document may be in English or any Indian language (Hindi, Kannada, "
    "Tamil, Telugu, Malayalam, Bengali, Marathi, Gujarati, Punjabi, Odia, "
    "Assamese, Urdu, etc.) and may be printed OR handwritten. Transcribe "
    "text in its ORIGINAL script. Do NOT translate. Do NOT transliterate to "
    "the Latin/Roman alphabet. If the page mixes scripts, keep each part in "
    "its own script.\n"
    "- Preserve formatting, paragraph breaks, headings, lists, and the "
    "natural reading order. For tables, use markdown pipe-tables so columns "
    "stay readable downstream (date / UTR / amount / bank / etc.).\n"
    "- Transcribe party names, case numbers, dates, section numbers, court "
    "names, statutory provisions, amounts, and bank/account/UTR references "
    "EXACTLY as written.\n"
    "- If a word or passage is genuinely illegible (blurred, cut off, glare, "
    "unclear handwriting), write [illegible] in its place and continue with "
    "the next word. Do NOT guess, fill in, or invent text.\n"
    "- CRITICAL: Do NOT repeat the same word, character, or abbreviation "
    "more than a few times in a row. If a section of the image is unreadable "
    "or you find yourself repeating output, stop and write [illegible] once, "
    "then move on to the next legible section. Never fill space by echoing "
    "the same short token over and over.\n"
    "Output only the transcribed text, nothing else."
)


def _extract_ai_text(resp) -> str:
    """Best-effort text extraction from a LangChain AIMessage.

    Prefers explicit text-typed content blocks (guards against future
    thinking-budget changes that would put reasoning into `resp.text`).
    Falls back to `resp.text` for the common case where content is already
    a flat string.
    """
    content = getattr(resp, "content", None)
    if isinstance(content, list):
        parts = []
        for b in content:
            if isinstance(b, dict) and b.get("type") == "text":
                t = b.get("text")
                if isinstance(t, str):
                    parts.append(t)
            elif isinstance(b, str):
                parts.append(b)
        if parts:
            return "".join(parts)
    return (getattr(resp, "text", None) or "") if not isinstance(content, str) else content


def _ocr_batch(llm, batch_b64: list[str], batch_start: int) -> str:
    """Send a batch of page images to Gemini for OCR. Returns extracted text.

    Retries up to 3 times with exponential backoff (1s, 2s) on transient
    errors (rate limits, connection resets — literally what the 2026-07-22
    WhatsApp local repro hit on the low-DPI pass). A whole-batch failure
    that gets swallowed silently at the pass level is the mask that hides
    the underlying issue from users — retrying inside `_ocr_batch` keeps
    the outer contract ("returns text, empty on failure") intact but
    absorbs the common transient class before it bubbles up.
    """
    content = [
        {
            "role": "user",
            "content": [
                {
                    "type": "text",
                    "text": (
                        f"{_OCR_PROMPT_BODY}\n\n"
                        f"(These are pages {batch_start + 1} to "
                        f"{batch_start + len(batch_b64)} of a legal document.)"
                    ),
                },
                *[
                    {
                        "type": "image_url",
                        "image_url": {"url": f"data:image/jpeg;base64,{b64}"},
                    }
                    for b64 in batch_b64
                ],
            ],
        }
    ]

    from core.token_tracker import record as _record_tokens

    last_exc: Exception | None = None
    for attempt in range(1, 4):
        try:
            resp = llm.invoke(content)
            _record_tokens(
                "FileProcessor",
                f"ocr_pdf_pages_{batch_start + 1}_{batch_start + len(batch_b64)}",
                resp,
                model=MODELS["pdf_vision_ocr"],
            )
            text = _extract_ai_text(resp).strip()
            return (
                f"--- Pages {batch_start + 1}-{batch_start + len(batch_b64)} ---\n{text}"
                if text else ""
            )
        except Exception as e:
            last_exc = e
            if attempt < 3:
                backoff = 2 ** (attempt - 1)  # 1s, 2s
                log.warning("OCR batch attempt failed; retrying",
                            batch_start=batch_start, attempt=attempt,
                            backoff_s=backoff, error=str(e)[:200])
                time.sleep(backoff)
    log.error("OCR batch failed after retries",
              batch_start=batch_start, error=str(last_exc)[:200])
    raise last_exc if last_exc else RuntimeError("OCR batch failed with no exception recorded")


def _vision_ocr_image(file_path: str, filename: str = "") -> str:
    """Run Gemini Vision OCR on a single image file.

    Hash-cached by file content (mirrors `_vision_ocr_pdf`) so repeat uploads
    of the same image are zero-cost. Uses the SAME shared OCR prompt as the
    PDF path (`_OCR_PROMPT_BODY`) and the SAME Gemini 2.5 Flash model
    (`get_gemini_flash_full`, not Flash Lite) so transcription quality is
    identical whether the user uploaded a PDF-of-scans or a raw JPEG.

    3-attempt retry with exponential backoff on transient errors (rate
    limits, connection resets — mirrors _ocr_batch). Cached result must
    pass the same quality check as the PDF path — degenerate-loop output
    is NOT cached, so a re-upload of a problem image gets a real re-run.

    RETURN CONTRACT (changed 2026-08-10 — callers depend on the distinction):
        returns ""   the model ran and transcribed nothing. This is a
                     statement ABOUT THE IMAGE and is legitimate grounds to
                     tell the user it could not be read.
        raises       the call itself failed — bad credentials, quota, network,
                     all 3 attempts exhausted. This says nothing about the
                     image and MUST NOT surface as an image-quality warning.

    Previously both cases returned "". On 2026-08-10 an invalid
    GOOGLE_API_KEY produced three 401s and the readability gate told the user
    their document was "too unclear to read" — blaming the customer's file for
    our outage. `_vision_ocr_pdf` had already learned this (see the
    `_ocr_pdf_at_dpi` docstring on separating "empty scan" from "every batch
    errored"); this brings the image path in line.

    Bug report 2026-06-19: user attached 3 JPEGs of a real apartment dispute
    + 1 scanned PDF and asked "Prepare a legal notice". Drafting produced an
    employment-dues notice with 40 [placeholders], zero references to the
    real facts. Root cause: images had no OCR branch at all, so inline_text
    was empty and the agent had no grounding. This function was added then;
    2026-07-22 upgraded model + prompt + added retry + quality gate to
    match the PDF path.
    """
    from core.clients import get_gemini_vision
    import base64

    img_hash = _file_hash(file_path)
    cached = _load_ocr_cache(img_hash)
    if cached:
        log.debug("Image OCR cache hit",
                  file=filename or os.path.basename(file_path))
        return cached

    try:
        with open(file_path, "rb") as f:
            img_bytes = f.read()
        b64 = base64.b64encode(img_bytes).decode("utf-8")
        # Best-effort mime sniff from extension; data: URLs accept image/jpeg
        # for jpg/jpeg, image/png for png, etc. Default to image/jpeg
        # because Gemini Vision treats all common raster formats uniformly.
        ext = os.path.splitext(file_path)[1].lower()
        mime_for_data_url = {
            ".png": "image/png",
            ".webp": "image/webp",
            ".gif": "image/gif",
            ".bmp": "image/bmp",
        }.get(ext, "image/jpeg")

        llm = get_gemini_vision(temperature=0.0)
        content = [{
            "role": "user",
            "content": [
                {"type": "text", "text": _OCR_PROMPT_BODY},
                {
                    "type": "image_url",
                    "image_url": {"url": f"data:{mime_for_data_url};base64,{b64}"},
                },
            ],
        }]

        from core.token_tracker import record as _record_tokens

        last_exc: Exception | None = None
        text = ""
        for attempt in range(1, 4):
            try:
                with log_time(log, "Image Vision OCR",
                              file=filename or "image", attempt=attempt):
                    resp = llm.invoke(content)
                _record_tokens(
                    "FileProcessor",
                    f"ocr_image_{filename or os.path.basename(file_path)}",
                    resp,
                    model=MODELS["pdf_vision_ocr"],
                )
                text = _extract_ai_text(resp).strip()
                last_exc = None
                break
            except Exception as e:
                last_exc = e
                if attempt < 3:
                    backoff = 2 ** (attempt - 1)  # 1s, 2s
                    log.warning("Image OCR attempt failed; retrying",
                                file=filename or os.path.basename(file_path),
                                attempt=attempt, backoff_s=backoff,
                                error=str(e)[:200])
                    time.sleep(backoff)
        if last_exc:
            raise last_exc

        # Only cache usable output — same discipline as the PDF path.
        # Bad output (loop, gibberish) returns to the caller but doesn't
        # poison the cache; a re-upload gets a real re-run.
        usable, reason = _ocr_result_is_usable(text)
        if text and usable:
            _save_ocr_cache(img_hash, text)
        elif text:
            log.warning("Image OCR produced unusable text — NOT caching",
                        file=filename or os.path.basename(file_path),
                        reason=reason, chars=len(text))
        return text

    except Exception as e:
        # RAISE, don't return "". Swallowing the exception made an
        # infrastructure failure indistinguishable from an unreadable image:
        # on 2026-08-10 an invalid GOOGLE_API_KEY produced three 401s, this
        # handler returned "", and the readability gate told the user their
        # document was "too unclear to read" — blaming the customer's file
        # for our outage. In production a Gemini blip would do that to every
        # upload at once.
        #
        # `_vision_ocr_pdf` already learned this lesson; see the
        # `_ocr_pdf_at_dpi` docstring on distinguishing "empty scan" from
        # "every batch errored". This brings the image path in line.
        #
        # Callers must treat an exception as "we could not read it" and an
        # empty return as "the model read nothing" — only the second is
        # grounds to warn the user about image quality.
        log.error("Image Vision OCR failed",
                  file=filename or os.path.basename(file_path),
                  error=str(e)[:200])
        raise


def _ocr_pdf_at_dpi(
    file_path: str, page_count: int, dpi: int,
    emit: Optional[Callable[[dict], None]] = None,
    pass_label: str = "",
) -> tuple[str, int, int]:
    """Run Vision OCR over a PDF at a specific DPI.

    Returns (joined_text, failed_batch_count, total_batches). The caller
    (currently _vision_ocr_pdf) can then distinguish "empty scan" from
    "every batch errored" — the older API returned "" identically for
    both, which masked hard failures behind the adaptive-DPI retry.

    Uses `get_gemini_flash_full` (Gemini 2.5 Flash) — NOT Flash Lite. Lite
    was the default before 2026-07-22 and was the direct trigger of the
    Devanagari repetition-loop on handwritten Indic scripts. Flash has
    demonstrably better multilingual + handwriting OCR at ~2x the cost per
    call; single-page batching (VISION_BATCH_SIZE = 1) keeps total spend
    reasonable.

    Optional ``emit`` callback streams per-batch progress events for the
    SSE channel — useful for 100+ page scanned PDFs where OCR alone takes
    1-3 minutes and the user would otherwise see dead silence.
    """
    from core.clients import get_gemini_vision

    with log_time(log, "PDF page rendering", pages=page_count, dpi=dpi):
        batches = _render_pdf_pages(file_path, page_count, dpi=dpi)

    total = len(batches)
    llm = get_gemini_vision(temperature=0.0)
    log.info("Starting parallel OCR",
             batches=total, pages=page_count, dpi=dpi,
             batch_size=VISION_BATCH_SIZE, max_concurrent=VISION_MAX_CONCURRENT,
             model=MODELS["pdf_vision_ocr"])

    if emit and total:
        emit({
            "type": "file_processing",
            "stage": "ocr_render_done",
            "message": (
                f"Rendered {page_count} pages at {dpi} DPI"
                f"{(' ' + pass_label) if pass_label else ''}; "
                f"running OCR across {total} batch(es) of {VISION_BATCH_SIZE}..."
            ),
            "pages": page_count,
            "batches": total,
            "dpi": dpi,
            "pass": pass_label or "single",
        })

    failed_batches = 0
    # ThreadPoolExecutor threads do NOT inherit ContextVars by default —
    # the request-scoped token tracker set by /pyapi/chat would be invisible
    # inside `_ocr_batch`, so OCR usage would silently drop out of the
    # `token_usage.by_agent["FileProcessor"]` roll-up.
    #
    # `Context.run` cannot be entered concurrently by multiple threads
    # (it raises "cannot enter context: <Context> is already entered"),
    # so we must give EACH submit its OWN copy of the caller context —
    # not share a single copy across all workers. The TokenUsage object
    # referenced by the ContextVar is shared and its record() is
    # threading.Lock-guarded, so concurrent accumulation is still safe.
    import contextvars as _ctxvars
    with log_time(log, "Parallel Vision OCR", batches=total):
        with ThreadPoolExecutor(max_workers=VISION_MAX_CONCURRENT) as executor:
            future_batch = {
                executor.submit(
                    _ctxvars.copy_context().run,
                    _ocr_batch, llm, batch_images, batch_start,
                ): (batch_start, len(batch_images))
                for batch_start, batch_images in batches
            }
            results: list[str] = []
            done = 0
            for future in future_batch:
                batch_start, batch_len = future_batch[future]
                # Timeout scales with batch size: 45s base + 40s per page at
                # single-page batching (85s cap) is comfortably above the
                # observed 200-DPI Devanagari p95 (~55s) but tight enough
                # that a wedged call fails fast.
                batch_timeout = 45 + 40 * batch_len
                try:
                    result = future.result(timeout=batch_timeout)
                    if result:
                        results.append(result)
                    else:
                        # Batch returned empty (image was blank / all illegible).
                        # Not a failure — just no text.
                        pass
                except Exception as e:
                    failed_batches += 1
                    log.warning("OCR batch failed after retries",
                                batch_start=batch_start,
                                timeout_s=batch_timeout,
                                error=str(e)[:200])
                done += 1
                if emit:
                    pages_done = min(done * VISION_BATCH_SIZE, page_count)
                    emit({
                        "type": "file_processing",
                        "stage": "ocr_progress",
                        "message": (
                            f"OCR batch {done}/{total} done "
                            f"({pages_done} of {page_count} pages)"
                            + (f" [{pass_label}]" if pass_label else "")
                            + (f", {failed_batches} failed" if failed_batches else "")
                        ),
                        "done": done,
                        "total": total,
                        "pages_done": pages_done,
                        "pages": page_count,
                        "failed_batches": failed_batches,
                        "dpi": dpi,
                        "pass": pass_label or "single",
                    })

    return "\n\n".join(results), failed_batches, total


# Minimum chars-per-page floor for the low-DPI pass. Below this the low-DPI
# OCR clearly under-read the doc (faded scan, tiny handwriting, thin
# strokes) and we escalate to high DPI regardless of quality verdict.
# Retained from the pre-fix pipeline as the *lower* of two triggers; the
# *upper* trigger is a quality-verdict check (see _vision_ocr_pdf) which
# now catches repetition-loops and CMap-style garble that length-based
# checks miss entirely.
LOW_DPI_TEXT_PER_PAGE_FLOOR = 200


def _ocr_result_is_usable(text: str) -> tuple[bool, str]:
    """Judge whether an OCR result is safe to return / cache.

    Runs _score_text_quality (which now includes token-loop detection) and
    returns (usable, reason). "usable" means the text is likely real
    content, not the degenerate-loop garbage the 2026-07-22 WhatsApp scan
    produced. Empty / too-short results are treated as unusable so the
    high-DPI retry fires — a short page can escalate for free, and a
    genuinely blank page just costs one extra call.
    """
    if not text or not text.strip():
        return False, "empty"
    score = _score_text_quality(text, sample_chars=20_000)
    verdict = score["verdict"]
    if verdict == "garbled":
        return False, f"garbled:{score['metrics'].get('reason', 'score')}"
    if verdict in ("empty", "too_short"):
        return False, verdict
    # "clean" and "non_latin" are both acceptable (non_latin = coherent
    # Indic/CJK script, deferred to language-aware downstream handling).
    return True, verdict


def _page_text_cacheable(text: str) -> bool:
    """Whether one page's OCR text may go into the per-page cache.

    Looser than `_ocr_result_is_usable`, which also rejects `too_short`
    to trigger the high-DPI retry: a short page (a cover sheet, a stamp,
    one paragraph, a blank back read as `[illegible]`) is still the right
    answer for that page, and not caching it made every resend of a
    bundle read those pages again. Empty and garbled text are never cached.
    """
    if not text or not text.strip():
        return False
    _usable, reason = _ocr_result_is_usable(text)
    return not reason.startswith("garbled")


def _page_ocr_budget(fp_deadline: Optional[float], pages: int) -> tuple[Optional[float], float]:
    """(budget_s for `_vision_ocr_pdf_pages`, asyncio wait timeout) for a
    page-by-page OCR run inside `process_files`.

    With a deadline (the chat endpoint's file envelope) the OCR gets what is
    left of it minus `_POST_OCR_RESERVE_S`, never less than
    `_PAGE_OCR_MIN_BUDGET_S`. The wait is a little longer so the reader's
    own clock, not the wait, ends the run, but never reaches past the
    deadline (minus `_STEP_MARGIN_S`). Without one (direct callers, tests)
    there is no budget and the historical wait applies.
    """
    if fp_deadline is not None:
        left = fp_deadline - time.monotonic()
        budget = max(_PAGE_OCR_MIN_BUDGET_S, left - _POST_OCR_RESERVE_S)
        wait = max(0.5, min(budget + 15, left - _STEP_MARGIN_S))
        return budget, wait
    return None, float(min(900, 90 + 60 * max(1, pages)))


def _assemble_ocr_pages(
    page_count: int,
    results: dict[int, str],
    failed: set,
    late: set = frozenset(),
) -> tuple[str, list[int]]:
    """Join page-by-page OCR results into the `--- Page N ---` text.

    A page with text uses it. A page that errored gets `UNREAD_PAGE_NOTE`, a
    page the time ran out on gets `LATE_PAGE_NOTE`; both are returned in the
    unread list. A page OCR read as empty is a blank sheet and is left out.
    Returns (text, unread_pages), pages 0-based.
    """
    parts: list[str] = []
    unread: list[int] = []
    for i in range(page_count):
        t = (results.get(i) or "").strip()
        if t:
            parts.append(f"--- Page {i + 1} ---\n{t}")
        elif i in late:
            unread.append(i)
            parts.append(f"--- Page {i + 1} ---\n{LATE_PAGE_NOTE}")
        elif i in failed:
            unread.append(i)
            parts.append(f"--- Page {i + 1} ---\n{UNREAD_PAGE_NOTE}")
    return "\n\n".join(parts), unread


def _page_ranges(pages: list[int]) -> str:
    """1-based page numbers as compact ranges: [3,4,5,9] -> '3-5, 9'."""
    return _status_page_ranges(pages)


_OCR_PAGE_HEADER_RE = re.compile(r"^--- Pages \d+-\d+ ---\n?")


def _render_pdf_selected_pages(
    file_path: str, pages: list[int], dpi: int | None = None,
) -> list[tuple[int, str]]:
    """Render only `pages` (0-indexed) to base64 JPEG: [(page_index, b64)].

    The per-page sibling of `_render_pdf_pages`, for the selective re-OCR
    path; out-of-range indexes are skipped."""
    import base64
    import fitz

    use_dpi = dpi if dpi is not None else VISION_DPI
    doc = fitz.open(file_path)
    out: list[tuple[int, str]] = []
    try:
        for i in pages:
            if i < 0 or i >= doc.page_count:
                continue
            pix = doc[i].get_pixmap(dpi=use_dpi)
            img_bytes = pix.tobytes("jpeg", jpg_quality=85)
            out.append((i, base64.b64encode(img_bytes).decode("utf-8")))
    finally:
        doc.close()
    return out


def _vision_ocr_pdf_pages(
    file_path: str, pages: list[int],
    emit: Optional[Callable[[dict], None]] = None,
    file_name: str = "",
    budget_s: Optional[float] = None,
    failed: Optional[set] = None,
    timed_out: Optional[set] = None,
    max_workers: Optional[int] = None,
) -> dict[int, str]:
    """Vision OCR for a SUBSET of a PDF's pages.

    Used when `_detect_junk_ocr_layer` finds that only some image-backed
    pages carry a junk text layer (handwritten panchnamas inside a typed
    chargesheet, a form page in an otherwise clean scan). Each page is
    rendered and read on its own through the same `_ocr_batch` call and
    the same low -> high DPI escalation `_vision_ocr_pdf` applies to a
    whole file, and is cached per (file hash, page) so a re-upload is free.

    Returns {page_index: text}; the text has the batch header stripped so
    the caller can splice it into its own per-page list, and is "" for a
    page that produced nothing. Never raises: a page that fails is "" and
    logged, which the caller reports as an unread page.

    `budget_s` bounds the wall clock: pages are read in the order given,
    and whatever is not back when the budget ends is given up on, so a
    large bundle costs the request its unread pages and not the whole file.
    `failed`, when passed, receives the pages that errored or ran out of
    time - "" alone cannot tell those from a page that is simply blank.
    `timed_out`, when passed, receives the pages the time ran out on instead
    (they are not in `failed` then): those can still be read later, the
    errored ones need a clearer copy. `max_workers` overrides the pages
    read at once (the background reader uses fewer than an upload).
    """
    import contextvars as _ctxvars
    from core.clients import get_gemini_vision

    label = file_name or os.path.basename(file_path)
    # Caller's order is kept: it is the priority when the budget runs short.
    wanted = list(dict.fromkeys(int(p) for p in pages))
    results: dict[int, str] = {}
    if not wanted:
        return results

    pdf_hash = _file_hash(file_path)
    todo: list[int] = []
    for i in wanted:
        cached = _load_ocr_cache(f"{pdf_hash}_p{i}")
        if cached:
            results[i] = cached
        else:
            todo.append(i)

    if emit:
        emit({
            "type": "file_processing",
            "stage": "ocr_start",
            "message": (
                f"{label}: reading {len(wanted)} scanned page(s) directly"
                + (f" ({len(results)} from cache)" if results else "")
                + "..."
            ),
            "file": label,
            "pages": len(wanted),
            "page_numbers": sorted(i + 1 for i in wanted),
            "dpi": VISION_DPI_LOW,
        })
    if not todo:
        return results

    try:
        llm = get_gemini_vision(temperature=0.0)

        def _one_page(i: int, dpi: int) -> str:
            rendered = _render_pdf_selected_pages(file_path, [i], dpi=dpi)
            if not rendered:
                return ""
            raw = _ocr_batch(llm, [rendered[0][1]], i)
            return _OCR_PAGE_HEADER_RE.sub("", raw or "", count=1).strip()

        def _read_and_cache(i: int) -> str:
            # Another request for the same file may have read this page
            # since `todo` was built (the user sent the file again while
            # the first request was still reading it).
            cached_now = _load_ocr_cache(f"{pdf_hash}_p{i}")
            if cached_now:
                return cached_now
            txt = _page_with_escalation(i)
            # Saved here, in the worker, so a page still in flight when the
            # budget ends is kept for the next request instead of lost.
            if _page_text_cacheable(txt):
                _save_ocr_cache(f"{pdf_hash}_p{i}", txt)
            return txt

        def _page_with_escalation(i: int) -> str:
            low = _one_page(i, VISION_DPI_LOW)
            low_usable, _ = _ocr_result_is_usable(low)
            if (low_usable and len(low) >= LOW_DPI_TEXT_PER_PAGE_FLOOR) \
                    or VISION_DPI_HIGH <= VISION_DPI_LOW:
                return low
            high = _one_page(i, VISION_DPI_HIGH)
            high_usable, _ = _ocr_result_is_usable(high)
            if high_usable and not low_usable:
                return high
            if low_usable and not high_usable:
                return low
            return high if len(high) > len(low) else low

        done = 0
        deadline = (time.monotonic() + budget_s) if budget_s is not None else None
        with log_time(log, "Selective Vision OCR", pages=len(todo)):
            executor = ThreadPoolExecutor(
                max_workers=max_workers or VISION_PAGE_MAX_CONCURRENT)
            try:
                futures = {
                    executor.submit(
                        _ctxvars.copy_context().run, _read_and_cache, i,
                    ): i
                    for i in todo
                }
                pending = set(futures)
                while pending:
                    # Two passes at most per page, each bounded like a
                    # single-page batch in `_ocr_pdf_at_dpi` (45s + 40s):
                    # nothing coming back for that long means a stall.
                    wait_s = 2 * 85.0
                    if deadline is not None:
                        wait_s = min(wait_s, deadline - time.monotonic())
                    if wait_s <= 0:
                        break
                    finished, pending = _futures_wait(
                        pending, timeout=wait_s, return_when=FIRST_COMPLETED)
                    if not finished:
                        break
                    for future in finished:
                        i = futures[future]
                        try:
                            txt = future.result()
                        except Exception as e:
                            log.warning("Selective OCR page failed",
                                        file=label, page=i + 1, error=str(e)[:200])
                            txt = ""
                            if failed is not None:
                                failed.add(i)
                        results[i] = txt
                        done += 1
                        if emit:
                            emit({
                                "type": "file_processing",
                                "stage": "ocr_progress",
                                "message": (
                                    f"{label}: read page {i + 1} "
                                    f"({done} of {len(todo)})"
                                ),
                                "file": label,
                                "done": done,
                                "total": len(todo),
                                "pages_done": done + (len(wanted) - len(todo)),
                                "pages": len(wanted),
                            })
                if pending:
                    _left = sorted(futures[f] for f in pending)
                    log.warning("Selective Vision OCR ran out of time",
                                file=label, unread=len(_left), read=done,
                                budget_s=budget_s,
                                page_numbers=[i + 1 for i in _left][:40])
                    for future in pending:
                        future.cancel()
                    if timed_out is not None:
                        timed_out.update(_left)
                    elif failed is not None:
                        failed.update(_left)
            finally:
                # Never wait here for calls already in flight: the caller's
                # clock is what the budget protects.
                executor.shutdown(wait=False, cancel_futures=True)
    except Exception as e:
        log.error("Selective Vision OCR failed", file=label, error=str(e)[:200])
        # Nothing read these pages (the reader could not start, or broke
        # mid-run): they are failures, not blank sheets.
        if failed is not None:
            _out = timed_out if timed_out is not None else set()
            failed.update(i for i in todo if i not in results and i not in _out)
        if emit:
            emit({
                "type": "file_processing",
                "stage": "ocr_failed",
                "message": f"{label}: OCR failed ({str(e)[:120]})",
                "file": label,
            })

    for i in wanted:
        results.setdefault(i, "")
    read = sum(1 for i in wanted if results[i].strip())
    if emit:
        emit({
            "type": "file_processing",
            "stage": "ocr_done",
            "message": f"{label}: read {read} of {len(wanted)} scanned page(s)",
            "file": label,
            "pages": len(wanted),
            "read": read,
        })
    return results


def _vision_ocr_pdf(
    file_path: str, page_count: int,
    emit: Optional[Callable[[dict], None]] = None,
    file_name: str = "",
) -> str:
    """Run Gemini Vision OCR on PDF pages with parallel batch processing.

    Adaptive DPI:
      1. First pass at VISION_DPI_LOW (96) — fast baseline.
      2. Escalate to VISION_DPI_HIGH (200) when EITHER
         (a) the low-DPI text is unusably thin (< page_count × 200 chars), OR
         (b) the low-DPI output fails the quality check
             (`_ocr_result_is_usable` — catches token-loops and CMap-style
             garble the length gate cannot see; added 2026-07-22).
      3. Compare the two passes by quality VERDICT first, then length —
         a clean short result beats a longer garbled one.
      4. Only cache when the result is usable (bad results never poison
         the cache; a re-upload of the same file triggers a real re-run).

    Uses Gemini 2.5 Flash (not Flash Lite) via `get_gemini_flash_full`.
    Model + batch size + prompt were all changed on 2026-07-22 after the
    WhatsApp Devanagari-scan incident where Flash Lite entered a
    repetition loop on handwritten Hindi.
    """
    pdf_hash = _file_hash(file_path)
    cached = _load_ocr_cache(pdf_hash)
    if cached:
        if emit:
            emit({
                "type": "file_processing",
                "stage": "ocr_cache_hit",
                "message": (
                    f"{file_name or os.path.basename(file_path)}: "
                    f"OCR result reused from cache ({len(cached)} chars)"
                ),
                "file": file_name or os.path.basename(file_path),
                "chars": len(cached),
            })
        return cached

    label = file_name or os.path.basename(file_path)
    try:
        if emit:
            emit({
                "type": "file_processing",
                "stage": "ocr_start",
                "message": (
                    f"{label}: starting Vision OCR on {page_count} scanned "
                    f"page(s) — this may take 1-3 minutes for large documents"
                ),
                "file": label,
                "pages": page_count,
                "dpi": VISION_DPI_LOW,
            })

        low_text, low_failed, low_total = _ocr_pdf_at_dpi(
            file_path, page_count, VISION_DPI_LOW,
            emit=emit, pass_label=f"low-DPI {VISION_DPI_LOW}",
        )
        low_usable, low_reason = _ocr_result_is_usable(low_text)

        text = low_text
        chosen_pass = "low-DPI"
        chosen_reason = low_reason

        # Escalate on either length floor OR quality failure. The length
        # floor catches faded scans; the quality check catches token-loops
        # and CMap noise that length alone cannot see.
        thin_by_length = (
            len(low_text.strip())
            < max(LOW_DPI_TEXT_PER_PAGE_FLOOR,
                  page_count * LOW_DPI_TEXT_PER_PAGE_FLOOR)
        )
        should_escalate = (
            (thin_by_length or not low_usable)
            and VISION_DPI_HIGH > VISION_DPI_LOW
        )
        if should_escalate:
            escalation_reason = (
                "thin_text" if thin_by_length
                else f"quality_check_failed:{low_reason}"
            )
            log.info("Escalating Vision OCR to high DPI",
                     file=label,
                     pages=page_count,
                     low_dpi_chars=len(low_text.strip()),
                     low_dpi=VISION_DPI_LOW,
                     high_dpi=VISION_DPI_HIGH,
                     reason=escalation_reason)
            if emit:
                emit({
                    "type": "file_processing",
                    "stage": "ocr_dpi_escalation",
                    "message": (
                        f"{label}: low-DPI OCR unusable "
                        f"({escalation_reason}, {len(low_text.strip())} chars) — "
                        f"retrying at {VISION_DPI_HIGH} DPI"
                    ),
                    "file": label,
                    "low_dpi_chars": len(low_text.strip()),
                    "low_dpi": VISION_DPI_LOW,
                    "high_dpi": VISION_DPI_HIGH,
                    "reason": escalation_reason,
                })
            high_text, high_failed, high_total = _ocr_pdf_at_dpi(
                file_path, page_count, VISION_DPI_HIGH,
                emit=emit, pass_label=f"high-DPI {VISION_DPI_HIGH}",
            )
            high_usable, high_reason = _ocr_result_is_usable(high_text)

            # Prefer the pass that produced USABLE text. If both are usable,
            # keep whichever is longer (more content extracted). If both are
            # unusable, still pick the longer non-empty one so the user at
            # least sees partial output — but we WON'T cache it (below).
            if high_usable and not low_usable:
                text, chosen_pass, chosen_reason = high_text, "high-DPI", high_reason
            elif low_usable and not high_usable:
                text, chosen_pass, chosen_reason = low_text, "low-DPI", low_reason
            elif high_usable and low_usable:
                if len(high_text.strip()) > len(low_text.strip()):
                    text, chosen_pass, chosen_reason = high_text, "high-DPI", high_reason
            else:
                # Both unusable — return the longer one, marked unusable.
                if len(high_text.strip()) > len(low_text.strip()):
                    text, chosen_pass, chosen_reason = high_text, "high-DPI", high_reason

        chosen_usable, _ = _ocr_result_is_usable(text)
        # Cache ONLY when the winning pass is usable. Prevents poisoning the
        # cache with repetition-loop garbage — a re-upload of the same file
        # will trigger a real re-OCR (potentially at high DPI) instead of
        # instantly serving the cached bad text.
        if text.strip() and chosen_usable:
            _save_ocr_cache(pdf_hash, text)
        elif text.strip():
            log.warning("OCR produced unusable text — NOT caching",
                        file=label, pass_chosen=chosen_pass,
                        reason=chosen_reason, chars=len(text))

        if emit:
            emit({
                "type": "file_processing",
                "stage": "ocr_done" if chosen_usable else "ocr_low_quality",
                "message": (
                    f"{label}: OCR complete — extracted {len(text)} chars "
                    f"from {page_count} pages "
                    f"({chosen_pass}, {chosen_reason})"
                    + (" [low quality: not cached]" if not chosen_usable else "")
                ),
                "file": label,
                "chars": len(text),
                "pages": page_count,
                "pass": chosen_pass,
                "usable": chosen_usable,
            })

        return text

    except Exception as e:
        log.error("Vision OCR failed", error=str(e))
        if emit:
            emit({
                "type": "file_processing",
                "stage": "ocr_failed",
                "message": f"{label}: OCR failed ({str(e)[:120]})",
                "file": label,
            })
        return ""


def _compress_pdf(input_path: str) -> tuple[str, dict]:
    """Compress a PDF using PikePDF lossless re-streaming + optional
    Ghostscript lossy fallback. Returns the path to USE for downstream
    processing (compressed when smaller; original otherwise) and a stats
    dict for logging.

    Ported from V1 (mainqa_test.py + utils/pdf_utils.py at
    C:\\lawtech_backup) where this ran as the first step of every PDF
    processing flow. V2 dropped it; the resulting larger payloads
    contributed to the silent-hang regression on large bundles
    (see Buglist/v2_file_processing_regression_2026-06-23.md).

    Strategy:
      1. PikePDF stream-compression (lossless). Always available.
      2. Ghostscript /ebook preset (lossy). Skipped silently when the
         `gs` binary is not on PATH — we don't ship Ghostscript as a
         hard dependency.
      3. Return whichever output is smallest. If neither compressed
         beats `original × 0.97`, return the original (no point shipping
         a basically-identical re-encoded file downstream).

    Side effects: writes one or two sibling files
    (`<base>_pike.pdf`, `<base>_gs.pdf`). The temp dir is the same as
    `input_path`'s parent; callers should expect those files until the
    request completes. Files that lose are cleaned up before return;
    the chosen file (if not the original) is the caller's responsibility.
    """
    import shutil as _shutil
    import subprocess as _subprocess

    original_size = os.path.getsize(input_path)
    stats = {
        "original": original_size,
        "pike": None,
        "gs": None,
        "chosen": "original",
        "saved_bytes": 0,
    }

    base, ext = os.path.splitext(input_path)
    pike_out: str | None = f"{base}_pike{ext}"
    gs_out: str | None = f"{base}_gs{ext}"

    # ---------- PikePDF lossless ----------
    try:
        import pikepdf
        with pikepdf.open(input_path) as pdf:
            pdf.save(pike_out, compress_streams=True)
        stats["pike"] = os.path.getsize(pike_out)
    except Exception as e:
        log.warning("PikePDF compression failed (continuing with Ghostscript / original)",
                    file=os.path.basename(input_path), error=str(e)[:200])
        if pike_out and os.path.exists(pike_out):
            try: os.remove(pike_out)
            except OSError: pass
        pike_out = None

    # ---------- Ghostscript lossy (optional) ----------
    gs_bin = _shutil.which("gs") or _shutil.which("gswin64c") or _shutil.which("gswin32c")
    if gs_bin:
        try:
            _subprocess.run(
                [
                    gs_bin,
                    "-sDEVICE=pdfwrite",
                    "-dCompatibilityLevel=1.4",
                    "-dPDFSETTINGS=/ebook",
                    "-dNOPAUSE",
                    "-dQUIET",
                    "-dBATCH",
                    f"-sOutputFile={gs_out}",
                    input_path,
                ],
                check=True,
                # Hard cap subprocess time so a bad GS install can't hang.
                # Re-using the same budget the async caller gives us.
                timeout=PDF_COMPRESS_TIMEOUT_S,
            )
            stats["gs"] = os.path.getsize(gs_out)
        except (_subprocess.SubprocessError, _subprocess.TimeoutExpired, OSError) as e:
            log.warning("Ghostscript compression failed (continuing with PikePDF / original)",
                        file=os.path.basename(input_path), error=str(e)[:200])
            if gs_out and os.path.exists(gs_out):
                try: os.remove(gs_out)
                except OSError: pass
            gs_out = None
    else:
        # GS not installed — that's fine, PikePDF alone is enough on
        # most inputs. Don't log a warning per file; this is the
        # expected baseline on most dev / container images.
        gs_out = None

    # ---------- Pick the smallest winner ----------
    threshold = int(original_size * 0.97)
    candidates: list[tuple[int, str, str]] = []
    if pike_out and stats["pike"] is not None:
        candidates.append((stats["pike"], pike_out, "pike"))
    if gs_out and stats["gs"] is not None:
        candidates.append((stats["gs"], gs_out, "gs"))

    if candidates:
        candidates.sort()
        winner_size, winner_path, winner_kind = candidates[0]
        # Only switch away from the original when we save at least 3%.
        if winner_size < threshold:
            stats["chosen"] = winner_kind
            stats["saved_bytes"] = original_size - winner_size
            # Clean up the loser(s).
            for _sz, _p, _k in candidates[1:]:
                if _p and os.path.exists(_p):
                    try: os.remove(_p)
                    except OSError: pass
            return winner_path, stats

    # No worthwhile compression — drop both compressed files.
    for _p in (pike_out, gs_out):
        if _p and os.path.exists(_p):
            try: os.remove(_p)
            except OSError: pass
    return input_path, stats


def _is_pool_timeout(err: Exception) -> bool:
    """Detect chromadb's underlying SQLAlchemy pool-exhaustion exception
    by message shape (the exception class lives inside chromadb's vendored
    SQLAlchemy and is awkward to import). Used to widen retry backoff so
    we don't burn the whole CHROMA_STORE_TIMEOUT_S budget on rapid retries
    that hit the same exhausted pool."""
    msg = str(err).lower()
    return (
        "pool timed out" in msg
        or "pool timeout" in msg
        or "queuepool limit" in msg
        or "timed out while waiting for an open connection" in msg
    )


def _store_in_chromadb(text: str, collection_id: str, filename: str) -> None:
    """Chunk text and store in ChromaDB collection.

    Retries up to 3 times with exponential backoff (1s, 2s) on transient
    chromadb errors — most commonly SQLAlchemy "pool timed out while
    waiting for an open connection" when concurrent writes exhaust
    chromadb's default 5-connection pool. Each retry first deletes any
    partial collection from a prior attempt to avoid duplicate chunks
    on eventual success.

    2026-06-29: gated by `_CHROMA_WRITE_SEMAPHORE` so each worker can only
    have CHROMA_WRITE_CONCURRENCY (default 2) writes in flight at once.
    Without this, asyncio.to_thread's default executor parks many writes
    in parallel against a single worker, each holding a chromadb pool
    slot until it errors — making pool exhaustion self-reinforcing.
    """
    from langchain_text_splitters import RecursiveCharacterTextSplitter
    from langchain_community.vectorstores import Chroma
    from core.clients import get_qa_embeddings, get_chroma_client

    splitter = RecursiveCharacterTextSplitter(
        chunk_size=CHROMA_CHUNK_SIZE,
        chunk_overlap=CHROMA_CHUNK_OVERLAP,
        separators=["\n\n", "\n", ". ", " "],
    )
    chunks = splitter.split_text(text)

    if not chunks:
        raise ValueError("No text chunks produced")

    embeddings = get_qa_embeddings()
    client = get_chroma_client()
    metadatas = [{"source": filename, "chunk": i} for i in range(len(chunks))]

    # Bounded acquire — block this thread until a slot frees, but cap the
    # wait so wedged threads don't pile up. asyncio.wait_for cancels the
    # awaitable but cannot cancel a Python thread already running here, so
    # an unbounded blocking acquire could leave threads stuck indefinitely
    # behind a hung semaphore holder. The acquire timeout matches the
    # outer CHROMA_STORE_TIMEOUT_S — if we can't even get a slot in that
    # window, the surrounding asyncio.wait_for has already given up.
    acquired = _CHROMA_WRITE_SEMAPHORE.acquire(
        blocking=True, timeout=CHROMA_STORE_TIMEOUT_S,
    )
    if not acquired:
        raise TimeoutError(
            "ChromaDB write semaphore: no slot free within "
            f"{CHROMA_STORE_TIMEOUT_S}s ({CHROMA_WRITE_CONCURRENCY} concurrent writers)"
        )
    try:
        last_exc: Exception | None = None
        for attempt in range(1, 4):  # 3 attempts: 1, 2, 3
            try:
                # On retry, drop any partial collection from a prior failed
                # attempt so we don't accumulate duplicate chunks if attempt
                # N-1 wrote some chunks before erroring.
                if attempt > 1:
                    try:
                        client.delete_collection(name=collection_id)
                    except Exception:
                        pass  # collection may not exist; that's fine
                Chroma.from_texts(
                    texts=chunks,
                    embedding=embeddings,
                    collection_name=collection_id,
                    client=client,
                    metadatas=metadatas,
                )
                log.info("Stored in ChromaDB", collection=collection_id,
                         chunks=len(chunks), attempt=attempt)
                return
            except Exception as e:
                last_exc = e
                err_msg = str(e)[:200]
                pool_timeout = _is_pool_timeout(e)
                if attempt < 3:
                    # Pool-timeout errors: the pool is saturated *right now*,
                    # so a 1s wait will likely hit the same condition. Use a
                    # longer backoff to let in-flight writes drain.
                    backoff_s = (2 ** attempt) if pool_timeout else (2 ** (attempt - 1))
                    log.warning(
                        "ChromaDB write failed; retrying",
                        collection=collection_id, attempt=attempt,
                        max_attempts=3, backoff_s=backoff_s,
                        pool_timeout=pool_timeout, error=err_msg,
                    )
                    time.sleep(backoff_s)
                else:
                    log.error(
                        "ChromaDB write failed after retries",
                        collection=collection_id, attempts=attempt,
                        pool_timeout=pool_timeout, error=err_msg,
                    )
    finally:
        _CHROMA_WRITE_SEMAPHORE.release()

    # All retries exhausted; surface the last exception to the caller
    # (which logs + emits the chroma_store_timeout event and continues
    # with pf.extracted_text as grounding).
    if last_exc is not None:
        raise last_exc


async def _background_ocr_and_store(
    local_path: str, page_count: int, collection_id: str,
    filename: str, thread_id: str, file_id: str,
) -> None:
    """Background task: OCR a scanned PDF and store in ChromaDB.

    Runs after the initial response is already sent (using Gemini URI).
    Populates ChromaDB so follow-up questions can use chunk retrieval.
    Updates ocr_status in SQLite so clients can poll for completion.
    """
    from core.chat_store import chat_store

    try:
        await chat_store.update_ocr_status(thread_id, file_id, "pending")
        log.info("Background OCR started", file=filename, pages=page_count,
                 collection=collection_id)
        text = await asyncio.to_thread(_vision_ocr_pdf, local_path, page_count)
        if text.strip():
            await asyncio.to_thread(_store_in_chromadb, text, collection_id, filename)
            await chat_store.update_ocr_status(thread_id, file_id, "complete")
            log.info("Background OCR+ChromaDB complete",
                     file=filename, chars=len(text), collection=collection_id)
        else:
            await chat_store.update_ocr_status(
                thread_id, file_id, "failed", "OCR produced no text",
            )
            log.warning("Background OCR produced no text", file=filename)
    except Exception as e:
        try:
            await chat_store.update_ocr_status(
                thread_id, file_id, "failed", str(e)[:500],
            )
        except Exception as status_err:
            # Don't mask the original error — but record that status write failed.
            log.debug("update_ocr_status failed after OCR failure",
                      file=filename, status_error=str(status_err)[:200])
        log.error("Background OCR failed", file=filename, error=str(e))


# Resolution floor for reliable text recognition.
#
# Unlike blur, resolution IS reliably measurable and IS the dominant cause of
# misread text. The OCR literature is consistent: 300 DPI is the standard,
# accuracy degrades measurably below 200, and below 150 character accuracy
# drops under 90% because distinct glyphs collapse into the same few-pixel
# blob ("e" and "c" become identical).
#
# Measured case (2026-08-10): a 467x401 scan of a full memorandum page —
# roughly 55 DPI — produced fluent, confident, and WRONG output. The surname
# "Kanayan" was transcribed as "KHACHATAN". Nothing downstream could have
# caught that: the text was clean, well-formed and plausible. The only honest
# signal was that the image never contained enough pixels to be read.
#
# THE DECISION IS MADE ON PIXELS, NOT ESTIMATED DPI — and that distinction
# was learned the hard way. An earlier cut estimated DPI by assuming every
# image spanned an 11in page, then warned below 150 DPI. Measured against
# real uploads it flagged 3 of 5 GOOD files, including an Aadhaar card and a
# PAN card that both OCR'd perfectly:
#
#   Aadhaar  1200x1600  ->  "145 DPI"  ->  warned   (actually ~350 DPI:
#                                                    a card is 3.4in, not 11)
#   PAN      1040x780   ->   "95 DPI"  ->  warned   (same mistake)
#
# We cannot know the physical size of the thing photographed, so DPI is
# genuinely unknowable from the file alone. Absolute pixel count is not.
#
# 800px is calibrated against the observed split:
#   FAILED (wrong name):  467px long edge
#   FAILED (unreadable):  566px
#   WORKED:              1040px, 1599px, 1600px
# It sits in the empty gap between them, biased low so ordinary phone photos
# and card scans never nag. Raising it re-creates the false positives above.
_MIN_LONG_EDGE_PX = 800

# Used ONLY for the telemetry field, never for the decision or the user
# message — see above for why it cannot be trusted as an absolute number.
_ASSUMED_PAGE_LONG_EDGE_IN = 11.0


def estimate_dpi(width: int, height: int) -> float:
    """Rough DPI, assuming the long edge spans a portrait page."""
    if width <= 0 or height <= 0:
        return 0.0
    return max(width, height) / _ASSUMED_PAGE_LONG_EDGE_IN


def _resolution_warning(width: int, height: int) -> tuple[bool, float]:
    """(too_low, estimated_dpi). Zero dimensions → no warning (fail open)."""
    if width <= 0 or height <= 0:
        return False, 0.0
    return max(width, height) < _MIN_LONG_EDGE_PX, estimate_dpi(width, height)


def low_resolution_user_message(filename: str, width: int, height: int) -> str:
    """Actionable, honest, and specific about WHY the text may be wrong.

    Two deliberate choices:

    - Never says "blurry". The image may be perfectly in focus and still lack
      the pixels to resolve individual characters. Saying "blurry" would send
      the user chasing the wrong fix.
    - Quotes the PIXEL dimensions, not an estimated DPI. We cannot know the
      physical size of what was photographed, so any DPI figure would be a
      guess dressed up as a measurement.

    It names the fields most likely to be wrong, because in a legal document
    a misread party name or case number is the error that actually costs
    something.
    """
    return (
        f"\"{filename}\" is a small image ({width}x{height} pixels). I can "
        f"still read it, but at this size individual letters are only a few "
        f"pixels tall, so names, numbers and dates may be transcribed "
        f"incorrectly — please double-check them against the original. For "
        f"reliable results, rescan or rephotograph the document at 300 DPI "
        f"or higher."
    )


# `[illegible]` is what the OCR prompt instructs the model to write where it
# cannot read a word. Counting them costs nothing and tells us how much of the
# page the model itself gave up on.
_ILLEGIBLE_RE = re.compile(r"\[illegible\]", re.IGNORECASE)


def count_illegible_markers(text: str) -> int:
    return len(_ILLEGIBLE_RE.findall(text or ""))


# One or two markers on a long page is normal (a smudged word, a stamp over
# text) and not worth interrupting the user for. Three means the model gave up
# repeatedly and the answer will have real holes in it.
_ILLEGIBLE_WARN_THRESHOLD = 3


def _ocr_output_is_unreadable(text: str) -> tuple[bool, str]:
    """Should we WARN THE USER that we could not read this image?

    Deliberately stricter than `_ocr_result_is_usable`, because the two have
    opposite cost functions:

      `_ocr_result_is_usable`  drives the PDF high-DPI retry. A false
                               "unusable" costs one extra OCR call, so it is
                               tuned to fire readily — it treats `too_short`
                               ("insufficient signal to decide", <50 long
                               tokens) as unusable.

      this function            drives a user-visible warning that withholds
                               the text. A false "unreadable" tells someone
                               their perfectly good document is bad. An
                               Aadhaar card, a PAN card, a one-paragraph
                               notice and a receipt ALL sit under 50 tokens.

    So `too_short` is explicitly NOT grounds to warn: it means we cannot
    tell, and when we cannot tell we say nothing. Only genuine failures
    qualify — nothing came out (`empty`) or what came out is gibberish
    (`garbled`).

    Returns (should_warn, reason).
    """
    usable, reason = _ocr_result_is_usable(text)
    if usable:
        return False, reason
    if reason.startswith("garbled") or reason == "empty":
        return True, reason
    # too_short and anything else new: not confident enough to accuse the
    # user's document of being bad.
    return False, reason


def _image_ocr_telemetry(local_path: str, text: str, quality_reason: str) -> dict:
    """Per-image OCR-quality fields, logged for EVERY image upload.

    `chars_per_megapixel` is the partial-blur tell and the reason this exists.
    The readability gate below catches a page that is WHOLLY unreadable, but a
    page that is half readable returns valid text for its good half and sails
    through — the user then gets a confident answer built on half a document,
    silently. A dense page yielding sparse text is what that looks like from
    the OCR side.

    Nothing consumes this yet by design: it is here so the failure mode can be
    measured on real traffic before anyone decides whether it needs solving.
    Never raises — telemetry must not be able to fail an upload.
    """
    chars = len(text or "")
    fields = {
        "ocr_char_count": chars,
        "ocr_quality_verdict": quality_reason,
        "chars_per_megapixel": 0.0,
        "illegible_markers": count_illegible_markers(text),
        "estimated_dpi": 0.0,
        "width": 0,
        "height": 0,
    }
    try:
        from PIL import Image
        with Image.open(local_path) as im:
            w, h = im.size
        fields["width"], fields["height"] = w, h
        fields["estimated_dpi"] = round(estimate_dpi(w, h), 1)
        mp = (w * h) / 1_000_000.0
        if mp > 0:
            fields["chars_per_megapixel"] = round(chars / mp, 1)
    except Exception as e:
        log.debug("OCR telemetry: could not read image dimensions",
                  file=os.path.basename(local_path or "?"), error=str(e)[:120])
    return fields


def unreadable_user_message(filename: str, kind: str = "image") -> str:
    """User-facing text when OCR output was not usable. Plain and actionable —
    no scores, no jargon, and it names the file so a multi-upload turn is
    unambiguous. `kind` is "image" (a photo) or "scan" (a scanned PDF); only
    the advice on how to fix it differs."""
    if kind == "scan":
        return (
            f"I couldn't reliably read the text in \"{filename}\" — the scan is "
            f"too unclear for accurate recognition, so I've set its contents "
            f"aside rather than work from text I don't trust. "
            f"For best results, rescan it at a higher resolution with the pages "
            f"flat and well lit, then upload again. "
            f"If you'd rather I work with what I could make out, say \"use it anyway\"."
        )
    return (
        f"I couldn't reliably read the text in \"{filename}\" — the image is "
        f"too unclear for accurate recognition, so I've set its contents aside "
        f"rather than work from text I don't trust. "
        f"For best results, retake it in good light with the document flat and "
        f"the camera steady, then upload again. "
        f"If you'd rather I work with what I could make out, say \"use it anyway\"."
    )


async def ocr_retry_unreadable_files(
    thread_id: str,
    writer: Optional[Callable[[dict], None]] = None,
) -> list[str]:
    """OCR the images this thread previously skipped as blurry.

    The user's "use it anyway" path. Images rejected by the blur gate are
    still written to disk and to `thread_files`, so this can read them back
    and run the Vision call that was deferred — no re-upload needed.

    Returns the ChromaDB collection ids created, so the caller can merge
    them into the turn's FileContext and make the text available to agents
    on this same turn rather than the next one.

    Never raises: a failure here degrades to "the image still has no text",
    which is the state the user was already in.
    """
    from core.chat_store import chat_store

    def emit(evt: dict) -> None:
        if writer:
            try:
                writer(evt)
            except Exception:
                pass

    try:
        rows = await chat_store.load_thread_files(thread_id)
    except Exception as e:
        log.warning("Could not load thread files for OCR retry",
                    thread_id=thread_id[:8], error=str(e)[:200])
        return []

    pending = [
        r for r in rows
        if (r.get("ocr_status") or "") == OCR_STATUS_UNREADABLE
        and (r.get("local_path") or "")
    ]
    if not pending:
        log.info("OCR retry requested but nothing is pending",
                 thread_id=thread_id[:8])
        return []

    log.info("OCR retry starting", thread_id=thread_id[:8], files=len(pending))
    collections: list[str] = []

    for row in pending:
        filename = row.get("filename") or "image"
        local_path = row["local_path"]
        file_id = row.get("file_id") or ""

        if not os.path.exists(local_path):
            # Upload dirs are cleaned by the daily prod cron; an old thread
            # can lose its file. Say so rather than failing silently.
            log.warning("OCR retry: stored file is gone",
                        file=filename, path=local_path)
            await _safe_status(thread_id, file_id, "failed",
                               "stored image no longer available")
            emit({
                "type": "file_processing",
                "stage": "ocr_retry_failed",
                "message": f"\"{filename}\" is no longer available — please upload it again.",
                "file": filename,
            })
            continue

        emit({
            "type": "file_processing",
            "stage": "image_ocr_start",
            "message": f"Reading {filename} as requested...",
            "file": filename,
        })

        # Scanned PDFs land here too since the PDF branch gained the
        # readability gate (2026-10-29). They need the PDF OCR path (render
        # pages, batch, DPI escalation) and its longer budget.
        _is_pdf = (
            filename.lower().endswith(".pdf")
            or (row.get("mime_type") or "").lower() == "application/pdf"
        )
        try:
            if _is_pdf:
                _pages = int(row.get("page_count") or 0) or _pdf_page_count(local_path)
                text = await asyncio.wait_for(
                    asyncio.to_thread(
                        _vision_ocr_pdf, local_path, max(1, _pages), emit, filename,
                    ),
                    timeout=900,
                )
            else:
                text = await asyncio.wait_for(
                    asyncio.to_thread(_vision_ocr_image, local_path, filename),
                    timeout=120,
                )
        except Exception as e:
            log.error("OCR retry failed", file=filename, error=str(e)[:200])
            await _safe_status(thread_id, file_id, "failed", str(e)[:500])
            continue

        if not text.strip():
            # The expected outcome for a genuinely unreadable photo — this is
            # the gate having been right. Tell the user plainly.
            log.warning("OCR retry produced no text", file=filename)
            await _safe_status(thread_id, file_id, "failed", "OCR produced no text")
            emit({
                "type": "file_processing",
                "stage": "ocr_retry_empty",
                "message": (
                    f"I tried reading \"{filename}\" but couldn't make out any "
                    f"text — the image is too unclear. A sharper photo would help."
                ),
                "file": filename,
            })
            continue

        collection_id = f"inline_{thread_id}_{file_id[:8]}"
        try:
            await asyncio.wait_for(
                asyncio.to_thread(_store_in_chromadb, text, collection_id, filename),
                timeout=CHROMA_STORE_TIMEOUT_S,
            )
            collections.append(collection_id)
            await _safe_status(thread_id, file_id, "complete")
            log.info("OCR retry complete", file=filename,
                     chars=len(text), collection=collection_id)
            emit({
                "type": "file_processing",
                "stage": "ocr_retry_done",
                "message": f"Read {filename}.",
                "file": filename,
            })
        except Exception as e:
            log.error("OCR retry ChromaDB store failed",
                      file=filename, error=str(e)[:200])
            await _safe_status(thread_id, file_id, "failed", str(e)[:500])

    return collections


async def _safe_status(thread_id: str, file_id: str,
                       status: str, error: str = "") -> None:
    """update_ocr_status that never propagates — status writes are telemetry,
    not something worth failing a user's turn over."""
    if not file_id:
        return
    try:
        from core.chat_store import chat_store
        await chat_store.update_ocr_status(thread_id, file_id, status, error)
    except Exception as e:
        log.debug("update_ocr_status failed", file_id=file_id[:8],
                  status=status, error=str(e)[:200])


# --- Text-only extractors (for DOCX / XLSX that Gemini Files API can't handle) ---

def _extract_docx_text(file_path: str) -> str:
    """Extract text from a .docx, handling Krutidev / DV-TT legacy fonts.

    Sagar's bug #3 (2026-06-16): "Hindi mai krutidev word ki file attach
    karne ke baad usko read nahi kar paa Raha hai." Krutidev stores Latin
    codepoints that LOOK like Devanagari only when rendered with the
    Krutidev font — python-docx's `paragraph.text` returns the raw Latin,
    which is useless for retrieval and the LLM gets gibberish.

    Approach: walk run-by-run, detect runs whose font name is a known
    legacy-Hindi font (Krutidev, DV-TT, Shusha, Devlys, …), and run those
    runs through the lookup-table converter in core/krutidev. Unicode/
    English runs pass through unchanged.

    If a paragraph ends up with NO Devanagari after conversion (the
    `looks_like_unicode_devanagari` heuristic returns False) AND the
    paragraph contained legacy-font runs, log a warning so we know a
    vision-OCR fallback is needed for that document.
    """
    from docx import Document
    from core.krutidev import (
        is_legacy_hindi_font, krutidev_to_unicode, looks_like_unicode_devanagari,
    )

    doc = Document(file_path)

    def _para_text(paragraph) -> tuple[str, bool]:
        """Returns (text, had_legacy_font)."""
        chunks: list[str] = []
        had_legacy = False
        for run in paragraph.runs:
            run_text = run.text or ""
            if not run_text:
                continue
            font_name = run.font.name
            # Inherit font from style if not set explicitly on the run
            if not font_name:
                try:
                    font_name = run.style.font.name if run.style else None
                except Exception:
                    font_name = None
            if is_legacy_hindi_font(font_name):
                had_legacy = True
                chunks.append(krutidev_to_unicode(run_text))
            else:
                chunks.append(run_text)
        return "".join(chunks), had_legacy

    paragraphs: list[str] = []
    legacy_paragraphs_garbled = 0
    legacy_paragraphs_clean = 0
    for p in doc.paragraphs:
        text, had_legacy = _para_text(p)
        if not text.strip():
            continue
        if had_legacy:
            if looks_like_unicode_devanagari(text):
                legacy_paragraphs_clean += 1
            else:
                legacy_paragraphs_garbled += 1
        paragraphs.append(text)

    if legacy_paragraphs_clean or legacy_paragraphs_garbled:
        log.info("Legacy Hindi font runs detected in DOCX",
                 file=file_path,
                 paragraphs_converted_clean=legacy_paragraphs_clean,
                 paragraphs_still_garbled=legacy_paragraphs_garbled)
        if legacy_paragraphs_garbled > 0:
            log.warning("Some DOCX paragraphs failed Krutidev conversion; "
                        "vision-OCR fallback recommended",
                        file=file_path,
                        garbled_count=legacy_paragraphs_garbled)

    table_texts = []
    for table in doc.tables:
        rows = []
        for row in table.rows:
            cells: list[str] = []
            for cell in row.cells:
                # Cells may contain their own paragraphs with runs — walk
                # them so legacy-font conversion applies inside tables too.
                cell_parts: list[str] = []
                for cp in cell.paragraphs:
                    ctext, _ = _para_text(cp)
                    if ctext.strip():
                        cell_parts.append(ctext.strip())
                cells.append("\n".join(cell_parts))
            rows.append(" | ".join(cells))
        if rows:
            header = rows[0]
            sep = " | ".join(["---"] * len(table.rows[0].cells))
            table_texts.append("\n".join([header, sep] + rows[1:]))
    parts = paragraphs
    if table_texts:
        parts.append("\n\n--- Tables ---\n")
        parts.extend(table_texts)
    return "\n\n".join(parts)


def _extract_csv_text(file_path: str) -> str:
    """Extract CSV rows up to XLSX_CSV_MAX_ROWS (Gap #6, was hard-coded 100).

    On truncation, appends a loud marker row that surfaces to the LLM
    AND emits a WARN log line so the user's operator can see it in
    telemetry. Never silently drops data past the cap.
    """
    from core.settings import XLSX_CSV_MAX_ROWS
    cap = max(1, XLSX_CSV_MAX_ROWS)
    rows: list[list[str]] = []
    truncated_at: int | None = None
    total_scanned = 0
    with open(file_path, "r", encoding="utf-8", errors="replace") as f:
        reader = csv.reader(f)
        for i, row in enumerate(reader):
            total_scanned = i + 1
            if i >= cap:
                truncated_at = i
                # Peek a few more to estimate how much was dropped, then break
                overflow = 0
                for _ in reader:
                    overflow += 1
                    if overflow > 5000:
                        break
                total_scanned = i + overflow
                break
            rows.append(row)
    if not rows:
        return ""
    if truncated_at is not None:
        # Loud, unambiguous marker that survives into the LLM prompt.
        rows.append([
            f"[! TRUNCATED: showing first {cap} rows out of ~{total_scanned}+ "
            f"detected in this file. Raise XLSX_CSV_MAX_ROWS env var to see "
            f"more rows, or ask the user to slice / summarise the file first.]"
        ])
        log.warning("CSV truncated at row cap",
                    file=file_path, cap_rows=cap, scanned_rows=total_scanned)
    header = " | ".join(rows[0])
    sep = " | ".join(["---"] * len(rows[0])) if rows[0] else ""
    body = "\n".join(" | ".join(r) for r in rows[1:])
    return f"{header}\n{sep}\n{body}" if sep else header + "\n" + body


def _extract_xlsx_text(file_path: str) -> str:
    """Extract every worksheet, up to XLSX_CSV_MAX_ROWS PER SHEET (Gap #6).

    Per-sheet cap so one giant sheet doesn't starve the others of
    context budget. On truncation, appends a loud marker row per
    affected sheet + emits a WARN log line.
    """
    from core.settings import XLSX_CSV_MAX_ROWS
    from openpyxl import load_workbook
    cap = max(1, XLSX_CSV_MAX_ROWS)
    wb = load_workbook(file_path, read_only=True, data_only=True)
    sheets_text: list[str] = []
    try:
        for sheet_name in wb.sheetnames:
            ws = wb[sheet_name]
            rows: list[list[str]] = []
            truncated_at: int | None = None
            total_scanned = 0
            for i, row in enumerate(ws.iter_rows(values_only=True)):
                total_scanned = i + 1
                if i >= cap:
                    truncated_at = i
                    # Estimate overflow (bounded to keep the walk cheap)
                    overflow = 0
                    for _ in ws.iter_rows(min_row=i + 2, values_only=True):
                        overflow += 1
                        if overflow > 5000:
                            break
                    total_scanned = i + overflow
                    break
                rows.append([str(c) if c is not None else "" for c in row])
            if not rows:
                continue
            if truncated_at is not None:
                rows.append([
                    f"[! TRUNCATED: sheet '{sheet_name}' has ~{total_scanned}+ "
                    f"rows; showing first {cap}. Raise XLSX_CSV_MAX_ROWS env "
                    f"var to see more, or slice the sheet first.]"
                ])
                log.warning("XLSX sheet truncated at row cap",
                            file=file_path, sheet=sheet_name,
                            cap_rows=cap, scanned_rows=total_scanned)
            header = " | ".join(rows[0])
            sep = " | ".join(["---"] * len(rows[0])) if rows[0] else ""
            body = "\n".join(" | ".join(r) for r in rows[1:])
            sheet_body = (f"{header}\n{sep}\n{body}" if sep
                          else f"{header}\n{body}")
            sheets_text.append(f"### Sheet: {sheet_name}\n\n{sheet_body}")
    finally:
        wb.close()
    return "\n\n".join(sheets_text)


# --- Main Processing Function ---


def _noop_writer(_evt: dict) -> None:
    """Default writer when no SSE channel is wired — silently drops events."""
    return


async def process_files(
    files: list[tuple[str, str, int]],
    thread_id: str,
    writer: Optional[Callable[[dict], None]] = None,
    force_ocr: bool = False,
    batch_id: str = "",
    page_counts: Optional[dict[str, int]] = None,
    time_budget_s: Optional[float] = None,
) -> FileContext:
    """Process uploaded files with local storage + Gemini Files API persistence.

    Args:
        files: List of (temp_file_path, original_filename, size_bytes) tuples.
        thread_id: Used for upload dir, ChromaDB collection naming, and DB record.
        writer: Optional callback that receives in-flight progress events.
            Each call is `writer({"type": "file_processing", "stage": ..., ...})`.
            The gateway wires this to the SSE stream so users see progress
            instead of dead silence during 60-180s extraction / upload / embed
            stages. Defaults to a no-op so callers that don't care (tests,
            background OCR) still work.
        time_budget_s: Wall clock the caller allows for the whole call (the
            chat endpoint drops every file when it is exceeded). When set,
            the page-by-page OCR of scanned pages stops in time to leave
            the rest of the work its share; unread pages are reported.

    Returns:
        FileContext with gemini_file_parts, inline_text, and chromadb_collections.
    """
    from core.chat_store import chat_store

    # Default to a no-op so every emit call can be unconditional.
    emit = writer or _noop_writer
    _fp_deadline = (time.monotonic() + time_budget_s) if time_budget_s else None

    def _cap(default_s: float) -> float:
        """A step's wait, cut to what is left of the caller's time budget
        minus `_STEP_MARGIN_S`, never under 1 s. The gateway drops EVERY
        file when its envelope runs out, so a step that would overrun it is
        better failed on its own: a big scan read up to its budget, then a
        second file's compression or embedding at its fixed 30-120 s, used
        to push the whole upload past 240 s (2026-12-01)."""
        if _fp_deadline is None:
            return default_s
        # No 1 s floor: past the margin a step gives up at once. Several
        # 1 s floors in a row (embedding, classifier, a third file) carried
        # a three-file upload past the envelope in a live run.
        return max(0.05, min(float(default_s),
                             _fp_deadline - time.monotonic() - _STEP_MARGIN_S))

    ctx = FileContext()

    if len(files) > MAX_FILES_PER_REQUEST:
        log.warning("Too many files in request", count=len(files), max=MAX_FILES_PER_REQUEST)
        files = files[:MAX_FILES_PER_REQUEST]

    # Check current thread storage
    existing_count, existing_bytes = await chat_store.get_thread_storage(thread_id)
    max_thread_bytes = MAX_THREAD_STORAGE_MB * 1024 * 1024

    # Ensure uploads directory for this thread
    thread_upload_dir = os.path.join(UPLOADS_ROOT, thread_id)
    os.makedirs(thread_upload_dir, exist_ok=True)

    # --- Phase 1: Validate, copy, and prepare all files ---
    prepared: list[tuple[ProcessedFile, str, str, str, bool]] = []  # (pf, local_path, ext, mime, gemini_ok)

    for file_path, filename, size_bytes in files:
        ext = Path(filename).suffix.lower()
        ctx.file_names.append(filename)

        # --- Thread-level limit checks ---
        if existing_count >= MAX_FILES_PER_THREAD:
            pf = ProcessedFile(
                original_name=filename, file_type=ext.lstrip("."),
                mime_type="", size_bytes=size_bytes,
                error=f"Thread file limit ({MAX_FILES_PER_THREAD} files) reached",
            )
            ctx.files.append(pf)
            log.warning("Thread file limit reached", thread=thread_id[:12], file=filename)
            continue

        if existing_bytes + size_bytes > max_thread_bytes:
            pf = ProcessedFile(
                original_name=filename, file_type=ext.lstrip("."),
                mime_type="", size_bytes=size_bytes,
                error=f"Thread storage limit ({MAX_THREAD_STORAGE_MB} MB) reached",
            )
            ctx.files.append(pf)
            log.warning("Thread storage limit reached", thread=thread_id[:12], file=filename)
            continue

        # --- Basic validation ---
        err = validate_upload(filename, size_bytes)
        if err:
            pf = ProcessedFile(
                original_name=filename, file_type=ext.lstrip("."),
                mime_type="", size_bytes=size_bytes, error=err,
            )
            ctx.files.append(pf)
            log.warning("File rejected", file=filename, reason=err)
            continue

        mime = get_mime_type(ext)
        gemini_ok = is_gemini_supported(ext)
        file_id = uuid.uuid4().hex

        # Copy to permanent local storage
        safe_name = Path(filename).name.replace(" ", "_")
        local_filename = f"{file_id}_{safe_name}"
        local_path = os.path.join(thread_upload_dir, local_filename)
        try:
            shutil.copy2(file_path, local_path)
        except Exception as e:
            pf = ProcessedFile(
                original_name=filename, file_type=ext.lstrip("."),
                mime_type=mime, size_bytes=size_bytes,
                error=f"Failed to save file: {e}",
            )
            ctx.files.append(pf)
            continue

        # Legacy binary .doc: convert to .docx with LibreOffice, then let the
        # .docx extraction path below handle it. On any failure (LibreOffice
        # missing, timeout, unreadable file) mark the attachment unreadable so
        # the caller warns the user instead of drafting from nothing — prod
        # run 73ae700e (2026-12-02) rejected a .doc and produced a blank
        # placeholder complaint anyway.
        if ext == ".doc":
            _converted = await convert_doc_to_docx(local_path, thread_upload_dir)
            if _converted:
                try:
                    os.unlink(local_path)
                except OSError:
                    pass
                local_path = _converted
                ext = ".docx"
                mime = get_mime_type(ext)
                gemini_ok = is_gemini_supported(ext)
            else:
                pf = ProcessedFile(
                    original_name=filename, file_type="doc",
                    mime_type=mime, size_bytes=size_bytes,
                    error=("Could not read this .doc file. Please save it as "
                           ".docx or PDF and upload again."),
                )
                ctx.files.append(pf)
                log.warning("Legacy .doc could not be converted", file=filename)
                continue

        pf = ProcessedFile(
            original_name=filename,
            file_type=ext.lstrip("."),
            mime_type=mime,
            size_bytes=size_bytes,
            file_id=file_id,
            local_path=local_path,
            gemini_supported=gemini_ok,
            batch_id=batch_id,   # Gap #8: identify all files uploaded in this request
            # Pages the gateway measured for the per-plan page budget, keyed
            # by temp path. PDF extraction below overwrites it with the same
            # number; Word files, images and text keep it so the thread's
            # page usage can be summed on later turns.
            page_count=(page_counts or {}).get(file_path, 0),
        )

        prepared.append((pf, local_path, ext, mime, gemini_ok))
        existing_count += 1
        existing_bytes += size_bytes

    # --- Phase 2 (Gemini Files API uploads) removed in RAG attachment
    # routing plan Phase F (2026-06-28). All file content now flows through
    # the single text pipeline → ChromaDB. ---

    # --- Phase 3: Process each file (text extraction, OCR, ChromaDB) ---
    # Smallest files first when there is a time budget (2026-12-01). A big
    # scan is read page by page up to the budget and degrades to "pages not
    # read"; a typed PDF or a short scan behind it used to be left with no
    # time at all and dropped. Upload order is restored after the loop.
    _upload_pos = {id(t[0]): i for i, t in enumerate(prepared)}
    _reordered = _fp_deadline is not None and len(prepared) > 1
    if _reordered:
        prepared.sort(key=lambda t: t[0].size_bytes or 0)

    for pf, local_path, ext, mime, gemini_ok in prepared:
        # --- PDF-specific handling ---
        if ext == ".pdf":
            # --- Gap #7 (2026-09-02): early encrypted-PDF detection ---
            # PyMuPDF flags password-protected PDFs via `doc.is_encrypted`.
            # We can't decrypt without the password (and accepting
            # passwords over the chat channel is a policy question we're
            # not tackling here). Detect early -> emit a clean, friendly
            # rejection SSE event and skip the entire compression /
            # extraction / OCR / Chroma-embed pipeline. Without this
            # early check the pipeline runs `_extract_pdf_text_per_page`
            # which raises ValueError deep in the try/except at the
            # bottom of this branch, surfacing an awkward "PDF processing
            # failed: PDF is encrypted/password-protected" error string
            # instead of a UX-friendly next-step.
            _is_encrypted = False
            try:
                import fitz as _fitz_check
                _probe = _fitz_check.open(local_path)
                _is_encrypted = bool(_probe.is_encrypted)
                _probe.close()
            except Exception as _enc_err:
                # If we can't even open the file to check, downstream
                # extraction will fail cleanly with its own error — no
                # need to duplicate that path.
                log.debug("PDF encryption pre-check failed",
                          file=pf.original_name, error=str(_enc_err)[:120])
            if _is_encrypted:
                _msg = (
                    "This PDF is password-protected. Please unlock it "
                    "(remove the password in your PDF viewer or export as "
                    "an unlocked copy) and re-upload."
                )
                pf.error = _msg
                emit({
                    "type": "file_processing",
                    "stage": "pdf_encrypted_rejected",
                    "message": f"{pf.original_name}: {_msg}",
                    "file": pf.original_name,
                    "rejected": [{"name": pf.original_name, "reason": _msg}],
                })
                log.warning("Rejected encrypted PDF — no further processing",
                            file=pf.original_name)
                ctx.files.append(pf)
                continue

            # --- Step 3.0: Optional PDF compression (V1 port) ---
            # PikePDF lossless re-streaming reduces file size for downstream
            # fitz extraction and Vision OCR rendering. Ghostscript /ebook
            # adds further lossy reduction when available. We swap
            # local_path to the smaller file when compression saves at
            # least 3% — otherwise we proceed with the original. NEVER
            # blocks: if compression times out or both engines fail, we
            # log and continue with the uncompressed file.
            emit({
                "type": "file_processing",
                "stage": "pdf_compress_start",
                "message": f"Compressing {pf.original_name}...",
                "file": pf.original_name,
            })
            try:
                new_path, comp_stats = await asyncio.wait_for(
                    asyncio.to_thread(_compress_pdf, local_path),
                    timeout=_cap(PDF_COMPRESS_TIMEOUT_S),
                )
                if new_path != local_path:
                    log.info("PDF compressed",
                             file=pf.original_name,
                             original_bytes=comp_stats["original"],
                             chosen=comp_stats["chosen"],
                             saved_bytes=comp_stats["saved_bytes"])
                    emit({
                        "type": "file_processing",
                        "stage": "pdf_compress_done",
                        "message": (
                            f"{pf.original_name}: compressed "
                            f"({comp_stats['saved_bytes'] // 1024} KB saved, "
                            f"engine={comp_stats['chosen']})"
                        ),
                        "file": pf.original_name,
                        "saved_bytes": comp_stats["saved_bytes"],
                        "engine": comp_stats["chosen"],
                    })
                    local_path = new_path  # use compressed file downstream
                else:
                    log.debug("PDF compression skipped (no worthwhile saving)",
                              file=pf.original_name, original_bytes=comp_stats["original"])
            except asyncio.TimeoutError:
                log.warning("PDF compression timed out — using original",
                            file=pf.original_name, timeout_s=PDF_COMPRESS_TIMEOUT_S)
            except Exception as e:
                log.warning("PDF compression error — using original",
                            file=pf.original_name, error=str(e)[:200])

            emit({
                "type": "file_processing",
                "stage": "pdf_extract_start",
                "message": f"Extracting text from {pf.original_name}...",
                "file": pf.original_name,
            })
            try:
                # Per-page extraction so we can score each page for garbled
                # text-layer (broken Identity-H fonts, bad embedded OCR).
                # Joined text reproduces the legacy `_extract_pdf_text`
                # output format with "--- Page N ---" markers.
                # Wrapped in wait_for: PyMuPDF can rarely hang on damaged
                # PDFs; the timeout converts that into a clean per-file fail.
                per_page_texts, page_coverages, page_count = await asyncio.wait_for(
                    asyncio.to_thread(_extract_pdf_layer_profile, local_path),
                    timeout=_cap(PDF_EXTRACT_TIMEOUT_S),
                )
                emit({
                    "type": "file_processing",
                    "stage": "pdf_extract_done",
                    "message": f"{pf.original_name}: {page_count} pages",
                    "file": pf.original_name,
                    "pages": page_count,
                })
                text = "\n\n".join(
                    f"--- Page {i + 1} ---\n{t.strip()}"
                    for i, t in enumerate(per_page_texts) if t.strip()
                )
                pf.page_count = page_count
                is_scanned = not text.strip()

                # Script-aware garbled-text-layer check (Kannada / Hindi / Tamil
                # / Telugu / Bengali / Marathi / Gujarati / Punjabi / Odia / ...
                # PDFs with broken Identity-H CMaps, missing ToUnicode tables, or
                # glyphs mislabelled WinAnsiEncoding). PyMuPDF returns U+FFFD soup
                # or a Latin-Extended mojibake dump for these.
                if text.strip() and not is_scanned:
                    _profile = _script_profile(text)
                    _gb, _gb_reason = _is_garbled_by_script(_profile)
                    # Non-Latin text layer (Kannada/Hindi/Tamil/Telugu/...) that
                    # is garbled: the embedded glyph encoding is broken, so the
                    # Gemini native PDF read sees the same bad bytes and tends to
                    # confabulate (original Devanagari FIR-PDF failure mode). Drop
                    # the text + invalidate the Gemini URI and force Vision OCR
                    # below. Pure-Latin garble is left for the next block, which
                    # preserves the URI and only re-OCRs the grounding anchor.
                    if _gb and _profile["nonlatin_letters"] >= 50:
                        log.warning("Garbled non-Latin text layer detected - forcing "
                                    "Vision OCR, invalidating Gemini URI",
                                    file=pf.original_name, reason=_gb_reason,
                                    dominant=_profile["dominant"],
                                    nonlatin=_profile["nonlatin_letters"],
                                    latin_ext=_profile["by_script"].get("latin_ext", 0),
                                    replacement=_profile["replacement"])
                        is_scanned = True   # routes to the Vision OCR path below
                        text = ""           # discard the unreliable text layer
                        pf.gemini_uri = None
                        pf.gemini_name = None

                # Scanner-app junk OCR layer (2026-10-29). Script-valid but
                # meaningless text on full-page images — the handwritten
                # Hindi statement case. Passes both garble checks because
                # nothing about its encoding is broken; see the comment on
                # `_score_scanner_layer`. Same remedy as the non-Latin
                # garble above: drop the layer, invalidate the Gemini URI
                # (the native PDF reader would see the same junk bytes) and
                # let the scanned branch below run Vision OCR.
                _targets: list[int] = []
                _ocr_read: set[int] = set()   # pages now holding Vision OCR text
                _skip_store = False           # set when no scanned page was read in time
                if text.strip() and not is_scanned:
                    _junk = _detect_junk_ocr_layer(per_page_texts, page_coverages)
                    if _junk["junk"] and _junk["whole_doc"]:
                        log.warning("Junk OCR text layer on most image-backed pages "
                                    "- forcing Vision OCR, invalidating Gemini URI",
                                    file=pf.original_name,
                                    junk_pages=len(_junk["junk_pages"]),
                                    checked_pages=_junk["checked_pages"],
                                    page_count=_junk["page_count"],
                                    junk_pct=_junk["junk_pct"])
                        emit({
                            "type": "file_processing",
                            "stage": "pdf_layer_rejected",
                            "scope": "document",
                            "message": (
                                f"{pf.original_name}: the file's built-in text is "
                                f"unreliable, so I'm reading the scanned pages "
                                f"directly instead..."
                            ),
                            "file": pf.original_name,
                            "junk_pages": len(_junk["junk_pages"]),
                            "page_count": _junk["page_count"],
                        })
                        is_scanned = True
                        text = ""
                        pf.gemini_uri = None
                        pf.gemini_name = None
                    else:
                        # Page-by-page repair. Two kinds of page are read
                        # directly and spliced into the text layer; the
                        # clean pages and the Gemini URI are kept:
                        #   - junk pages (a minority, or the branch above
                        #     would have taken the whole file), and
                        #   - scanned pages with no usable text layer at
                        #     all (`_detect_unread_scanned_pages`), which
                        #     used to be left out without a word.
                        _bad = list(_junk["junk_pages"])
                        _bad_set = set(_bad)
                        _blank = [i for i in _detect_unread_scanned_pages(
                            per_page_texts, page_coverages) if i not in _bad_set]
                        # Junk first: its text is dropped whether or not the
                        # re-read succeeds, so it has the most to lose when
                        # the time budget runs short.
                        _targets = _bad + _blank
                    if text.strip() and not is_scanned and _targets:
                        log.warning("Scanned pages need Vision OCR "
                                    "- reading those pages directly",
                                    file=pf.original_name, junk_pages=len(_bad),
                                    no_text_pages=len(_blank),
                                    checked_pages=_junk["checked_pages"],
                                    page_count=_junk["page_count"],
                                    junk_pct=_junk["junk_pct"],
                                    page_numbers=sorted(i + 1 for i in _targets)[:40])
                        if _bad:
                            emit({
                                "type": "file_processing",
                                "stage": "pdf_layer_rejected",
                                "scope": "pages",
                                "message": (
                                    f"{pf.original_name}: the built-in text on "
                                    f"{len(_bad)} of {page_count} page(s) is "
                                    f"unreliable, so I'm reading those pages "
                                    f"directly..."
                                ),
                                "file": pf.original_name,
                                "junk_pages": len(_bad),
                                "page_numbers": [i + 1 for i in _bad],
                                "page_count": _junk["page_count"],
                            })
                        if _blank:
                            emit({
                                "type": "file_processing",
                                "stage": "pdf_scanned_pages",
                                "message": (
                                    f"{pf.original_name}: {len(_blank)} of "
                                    f"{page_count} page(s) are scans with no "
                                    f"built-in text, so I'm reading those "
                                    f"pages directly..."
                                ),
                                "file": pf.original_name,
                                "scanned_pages": len(_blank),
                                "page_numbers": [i + 1 for i in _blank],
                                "page_count": page_count,
                            })
                        _ocr_budget, _ocr_wait = _page_ocr_budget(_fp_deadline, len(_targets))
                        _failed: set = set()
                        _late: set = set()
                        pf.ocr_path = local_path
                        try:
                            _fixed = await asyncio.wait_for(
                                asyncio.to_thread(
                                    _vision_ocr_pdf_pages, local_path, _targets,
                                    emit, pf.original_name,
                                    budget_s=_ocr_budget, failed=_failed,
                                    timed_out=_late,
                                ),
                                timeout=_ocr_wait,
                            )
                        except asyncio.TimeoutError:
                            log.error("Selective Vision OCR timed out",
                                      file=pf.original_name, pages=len(_targets))
                            _fixed = {}
                            _failed = set()
                            _late = set(_targets)
                        _unread: list[int] = []
                        for _i in _bad:
                            _t = (_fixed.get(_i) or "").strip()
                            per_page_texts[_i] = _t   # junk never reaches the agents
                            if not _t:
                                _unread.append(_i)
                            else:
                                _ocr_read.add(_i)
                        for _i in _blank:
                            _t = (_fixed.get(_i) or "").strip()
                            _had = per_page_texts[_i].strip()
                            if (_i in _failed or _i in _late) and not _t:
                                # Not read. A page that had nothing is
                                # reported; a thin layer (page number,
                                # stamp) is kept as it was.
                                if not _had:
                                    _unread.append(_i)
                            elif len(_t) > len(_had):
                                per_page_texts[_i] = _t
                                _ocr_read.add(_i)
                            # else: a blank page, or the layer already
                            # held all there is to read.
                        _unread_set = set(_unread)
                        # A junk page whose reader returned nothing without
                        # an error was read as blank; it is still reported
                        # (its text is gone), as could-not-be-read.
                        _late_unread = {i for i in _unread_set if i in _late}
                        text = "\n\n".join(
                            f"--- Page {i + 1} ---\n"
                            + ((LATE_PAGE_NOTE if i in _late_unread
                                else UNREAD_PAGE_NOTE)
                               if i in _unread_set else t.strip())
                            for i, t in enumerate(per_page_texts)
                            if t.strip() or i in _unread_set
                        )
                        pf.pages_late = sorted(i + 1 for i in _late_unread)
                        pf.pages_failed = sorted(
                            i + 1 for i in _unread_set - _late_unread)
                        text = await asyncio.to_thread(
                            _queue_late_pages, pf, thread_id, text)
                        _ill = sum(count_illegible_markers(per_page_texts[_i])
                                   for _i in _targets)
                        log.info("Selective OCR spliced into text layer",
                                 file=pf.original_name, pages=len(_targets),
                                 junk_pages=len(_bad), no_text_pages=len(_blank),
                                 unread=len(_unread), illegible_markers=_ill,
                                 chars=len(text))
                        if _unread or _ill >= _ILLEGIBLE_WARN_THRESHOLD * len(_targets):
                            _unread.sort()
                            _msg = _unread_pages_message(
                                pf.original_name, page_count,
                                pf.pages_failed, pf.pages_late,
                                pf.pages_pending)
                            if _ill >= _ILLEGIBLE_WARN_THRESHOLD * len(_targets):
                                _msg = (_msg + " " if _msg else "") + (
                                    f"{_ill} passages on the pages read are "
                                    f"illegible; a clearer scan would fill "
                                    f"the gaps.")
                            emit({
                                "type": "file_processing",
                                "stage": "partial_read_warning",
                                "message": _msg,
                                "file": pf.original_name,
                                "unread_pages": [i + 1 for i in _unread],
                                "pages_failed": list(pf.pages_failed),
                                "pages_late": list(pf.pages_late),
                                "pages_pending": list(pf.pages_pending),
                                "illegible_markers": _ill,
                                "page_count": page_count,
                            })

                # Detect garbled Latin-script text (broken Identity-H CMap,
                # noisy embedded OCR, vector-outlined glyphs). Symptoms include
                # consonant pile-ups ("vvm111"), random Latin substitutions
                # ("PUHJAE Aim HARYAIIA" for "PUNJAB AND HARYANA"), or numeric
                # noise ("1121111 11"). Without this check, the bad text-layer
                # pollutes the Document agent's grounding anchor and triggers
                # small hallucinations like "IIT Roorkee" when the doc actually
                # says "IIT Ropar". Re-OCR via Gemini Vision (cached by file
                # hash) replaces the bad text. Gemini URI is preserved —
                # multimodal vision still works on the native PDF; OCR is the
                # grounding anchor for inline_text + ChromaDB.
                if text.strip() and not is_scanned:
                    # Pages just read by Vision OCR are left out: this check
                    # judges the file's own text layer, and its remedy is
                    # the same OCR. Scoring OCR output here (tables, form
                    # pages, `[illegible]` runs) sent a 390-page bundle
                    # through a second, whole-file OCR of 437 s (2026-11-20).
                    garble = _detect_garbled_pdf(
                        ["" if i in _ocr_read else t
                         for i, t in enumerate(per_page_texts)]
                        if _ocr_read else per_page_texts
                    )
                    if garble["garbled"]:
                        log.warning(
                            "Garbled Latin text-layer detected — re-OCR via "
                            "Vision (Gemini URI preserved)",
                            file=pf.original_name,
                            garbled_pages=len(garble["garbled_pages"]),
                            page_count=garble["page_count"],
                            garbled_pct=garble["garbled_pct"],
                            full_score=garble["full_score"],
                        )
                        try:
                            # Page by page inside the file budget, garbled
                            # pages first (this used to be a whole-file OCR
                            # with a 900 s wait inside the 240 s envelope, so
                            # a large garbled file lost everything). A page
                            # not read in time keeps its own text layer:
                            # degraded, as before, but never missing. Pages
                            # already read by the selective OCR above are
                            # not read twice.
                            _g_first = [i for i in garble["garbled_pages"]
                                        if i not in _ocr_read]
                            _g_rest = [i for i in range(page_count)
                                       if i not in _ocr_read and i not in set(_g_first)]
                            _g_budget, _g_wait = _page_ocr_budget(
                                _fp_deadline, len(_g_first) + len(_g_rest))
                            _g_failed: set = set()
                            pf.ocr_path = local_path
                            _g_pages = await asyncio.wait_for(
                                asyncio.to_thread(
                                    _vision_ocr_pdf_pages, local_path,
                                    _g_first + _g_rest, emit, pf.original_name,
                                    budget_s=_g_budget, failed=_g_failed,
                                    # Not read in time or not read at all:
                                    # either way the page keeps its layer.
                                    timed_out=_g_failed,
                                ),
                                timeout=_g_wait,
                            )
                            for _i in _ocr_read:
                                _g_pages.setdefault(_i, per_page_texts[_i])
                            _g_read = sum(1 for _i, _t in _g_pages.items()
                                          if _i not in _ocr_read and (_t or "").strip())
                            if _g_read:
                                # Only a page that was NOT read falls back to
                                # its layer; a page OCR read as blank stays out.
                                for _i in _g_failed:
                                    if not (_g_pages.get(_i) or "").strip():
                                        _g_pages[_i] = per_page_texts[_i]
                                text, _ = _assemble_ocr_pages(
                                    page_count, _g_pages, set())
                                log.info(
                                    "Garble-triggered Vision OCR succeeded",
                                    file=pf.original_name, ocr_chars=len(text),
                                    pages_read=_g_read,
                                    kept_layer=len(_g_failed),
                                )
                            else:
                                log.warning(
                                    "Garble-triggered Vision OCR returned no "
                                    "text — keeping existing text-layer",
                                    file=pf.original_name,
                                )
                        except asyncio.TimeoutError:
                            log.error(
                                "Garble-triggered Vision OCR timed out — "
                                "keeping existing text-layer (degraded)",
                                file=pf.original_name, page_count=page_count,
                            )
                        except Exception as e:
                            log.error(
                                "Garble-triggered Vision OCR failed",
                                file=pf.original_name, error=str(e),
                            )

                if is_scanned and pf.gemini_uri and page_count > MAX_INLINE_PDF_PAGES:
                    # Large scanned PDF with Gemini URI — schedule background OCR
                    # for ChromaDB. First answer uses Gemini URI (fast), follow-up
                    # questions will use ChromaDB once OCR completes.
                    collection_id = f"inline_{thread_id}_{pf.file_id[:8]}"
                    pf.chromadb_collection = collection_id
                    ctx.chromadb_collections.append(collection_id)
                    log.info("Large scanned PDF: scheduling background OCR for ChromaDB",
                             file=pf.original_name, pages=page_count,
                             collection=collection_id)
                    _task = asyncio.create_task(
                        _background_ocr_and_store(
                            local_path, page_count, collection_id,
                            pf.original_name, thread_id, pf.file_id,
                        )
                    )
                    _task.add_done_callback(
                        lambda t: t.exception() and log.error(
                            "Background OCR task exception", error=str(t.exception()))
                    )

                elif is_scanned:
                    # Scanned PDF (or a garbled non-Latin text layer we just
                    # invalidated). Run Vision OCR REGARDLESS of whether a
                    # Gemini URI is available — the Document agent can use
                    # the Gemini URI multimodally, but Drafting / Scenario /
                    # Legislation read fc.inline_text exclusively and need
                    # OCR text to ground on. Skipping OCR when Gemini URI is
                    # available (the old optimization) was the root cause of
                    # the 2026-06-19 bug where a 25-page scanned PDF + 3
                    # JPEGs produced an employment-dues template-with-
                    # placeholders notice instead of a notice grounded on
                    # the actual apartment dispute. Hash-cached so repeat
                    # uploads of the same file are zero-cost.
                    log.info("Scanned/garbled PDF: running Vision OCR for inline_text",
                             file=pf.original_name, pages=page_count,
                             has_gemini_uri=bool(pf.gemini_uri))
                    # Page by page, 12 calls wide, each page cached as it is
                    # read, inside the chat endpoint's time budget. The
                    # whole-file reader (`_vision_ocr_pdf`) ran 4 wide with
                    # no budget: a 266-page scan needed 363 s against the
                    # 240 s file envelope, the gateway gave up at page 143,
                    # threw the 143 pages away and told the user the file
                    # could not be read (2026-12-01). Now the pages read in
                    # time are kept, the rest are marked, and a resend
                    # reads only what is missing.
                    _scan_budget, _scan_wait = _page_ocr_budget(_fp_deadline, page_count)
                    _scan_failed: set = set()
                    _scan_late: set = set()
                    pf.ocr_path = local_path
                    try:
                        _scan_pages = await asyncio.wait_for(
                            asyncio.to_thread(
                                _vision_ocr_pdf_pages, local_path,
                                list(range(page_count)), emit, pf.original_name,
                                budget_s=_scan_budget, failed=_scan_failed,
                                timed_out=_scan_late,
                            ),
                            timeout=_scan_wait,
                        )
                    except asyncio.TimeoutError:
                        log.error("Vision OCR timed out for scanned/garbled PDF",
                                  file=pf.original_name, page_count=page_count)
                        _scan_pages = {}
                        _scan_failed = set()
                        _scan_late = set(range(page_count))
                    text, _scan_unread = _assemble_ocr_pages(
                        page_count, _scan_pages, _scan_failed, _scan_late)
                    pf.pages_late = sorted(i + 1 for i in _scan_unread
                                           if i in _scan_late)
                    pf.pages_failed = sorted(i + 1 for i in _scan_unread
                                             if i not in _scan_late)
                    text = await asyncio.to_thread(
                        _queue_late_pages, pf, thread_id, text)
                    _scan_read = sum(1 for _t in _scan_pages.values() if (_t or "").strip())
                    log.info("Scanned PDF read page by page",
                             file=pf.original_name, pages=page_count,
                             read=_scan_read, unread=len(_scan_unread),
                             budget_s=(round(_scan_budget, 1)
                                       if _scan_budget is not None else None),
                             chars=len(text))
                    # Out of time (or every call failed) is not a bad scan:
                    # the readability gate below must not tell the user the
                    # document is unclear and offer "use it anyway".
                    _scan_timed_out = not _scan_read and bool(_scan_unread)
                    # Pages being read in the background: store the marked
                    # text anyway, so a follow-up question finds the file
                    # (and says it is still being read) before they are in.
                    _skip_store = _scan_timed_out and not pf.pages_pending
                    if not _scan_read:
                        # Nothing came back. Out of time: keep the marked
                        # pages, so the file still reaches the agents and the
                        # answer says it was not read rather than leaving it
                        # out. Otherwise (OCR ran and found nothing) leave the
                        # text empty for the readability gate below, as before.
                        if not _scan_timed_out:
                            text = ""
                        if _scan_unread and pf.pages_pending:
                            emit({
                                "type": "file_processing",
                                "stage": "partial_read_warning",
                                "message": _unread_pages_message(
                                    pf.original_name, page_count,
                                    pf.pages_failed, pf.pages_late,
                                    pf.pages_pending),
                                "file": pf.original_name,
                                "unread_pages": [i + 1 for i in _scan_unread],
                                "pages_failed": list(pf.pages_failed),
                                "pages_late": list(pf.pages_late),
                                "pages_pending": list(pf.pages_pending),
                                "page_count": page_count,
                            })
                        elif _scan_unread:
                            emit({
                                "type": "file_processing",
                                "stage": "ocr_failed",
                                "message": (
                                    f"Could not read \"{pf.original_name}\" in time. "
                                    f"Please send it again."
                                ),
                                "file": pf.original_name,
                                "unread_pages": [i + 1 for i in _scan_unread],
                                "page_count": page_count,
                            })
                    elif _scan_unread:
                        emit({
                            "type": "file_processing",
                            "stage": "partial_read_warning",
                            "message": _unread_pages_message(
                                pf.original_name, page_count,
                                pf.pages_failed, pf.pages_late,
                                pf.pages_pending),
                            "file": pf.original_name,
                            "unread_pages": [i + 1 for i in _scan_unread],
                            "pages_failed": list(pf.pages_failed),
                            "pages_late": list(pf.pages_late),
                            "pages_pending": list(pf.pages_pending),
                            "page_count": page_count,
                        })

                    # --- Readability gate (post-OCR) ------------------------
                    # The image branch has had this since the OCR-readability
                    # work; the PDF branch did not, so a scanned PDF whose
                    # OCR came back empty or as gibberish went to the agents
                    # silently and the user saw a confident answer built on
                    # nothing (2026-10-29: placeholder divorce petition, no
                    # hint the file was unread). Same contract as images:
                    # `[illegible]` markers -> partial-read warning; empty or
                    # garbled output -> withhold the text, mark the file
                    # unreadable, offer "use it anyway". `force_ocr` is that
                    # override and accepts whatever came out.
                    _pdf_unreadable, _pdf_reason = _ocr_output_is_unreadable(text)
                    _pdf_illegible = count_illegible_markers(text)
                    log.info("PDF OCR quality", file=pf.original_name,
                             ocr_chars=len(text or ""), verdict=_pdf_reason,
                             illegible_markers=_pdf_illegible,
                             pages=page_count)

                    if (text.strip() and not _pdf_unreadable
                            and _pdf_illegible
                            >= _ILLEGIBLE_WARN_THRESHOLD * max(1, page_count)):
                        log.warning("PDF OCR left illegible markers",
                                    file=pf.original_name,
                                    count=_pdf_illegible, pages=page_count)
                        emit({
                            "type": "file_processing",
                            "stage": "partial_read_warning",
                            "message": (
                                f"Parts of \"{pf.original_name}\" could not be "
                                f"read ({_pdf_illegible} passages across "
                                f"{page_count} page(s)). My answer will be based "
                                f"on the rest — a clearer scan would fill the gaps."
                            ),
                            "file": pf.original_name,
                            "illegible_markers": _pdf_illegible,
                            "page_count": page_count,
                        })

                    if _pdf_unreadable and not force_ocr and not _scan_timed_out:
                        pf.ocr_status = OCR_STATUS_UNREADABLE
                        log.warning("PDF OCR unusable — withholding text",
                                    file=pf.original_name, reason=_pdf_reason)
                        emit({
                            "type": "file_processing",
                            "stage": "unreadable_warning",
                            "message": unreadable_user_message(
                                pf.original_name, kind="scan"),
                            "file": pf.original_name,
                            "reason": _pdf_reason,
                            "can_force_ocr": True,
                        })
                        text = ""   # nothing reaches ChromaDB / the agents
                    elif _pdf_unreadable and force_ocr:
                        log.info("Unreadable PDF OCR accepted on user override",
                                 file=pf.original_name, reason=_pdf_reason)

                # Store large PDFs in ChromaDB for retrieval (even if Gemini has it,
                # ChromaDB enables targeted chunk retrieval for follow-up questions).
                # Also populate inline_text as a grounding anchor — Gemini's
                # multimodal PDF reader can silently under-sample scanned-but-
                # text-layered legal PDFs and confabulate from training memory
                # (BUG-04 large-PDF branch: J&K hallucination on a Chandigarh
                # DPR matter triggered by case-number string match). The
                # Document agent's Gemini-files path appends fc.inline_text as
                # "Additional document text" to anchor the model in real
                # content. Mirrors the small-PDF branch fix (BUG-02).
                if text.strip() and _skip_store:
                    # Only "could not be read" markers (no page read in
                    # time): nothing worth embedding, and the time is better
                    # left to the other files. The agents get the markers
                    # from extracted_text and say the file was not read.
                    pf.extracted_text = text
                elif text.strip():
                    # Phase B: every PDF with text goes to ChromaDB. Agents
                    # read content via get_full_attachment(collection_id)
                    # rather than fc.inline_text. Size threshold removed.
                    collection_id = f"inline_{thread_id}_{pf.file_id[:8]}"
                    emit({
                        "type": "file_processing",
                        "stage": "chroma_store_start",
                        "message": f"Embedding {pf.original_name} into vector store...",
                        "file": pf.original_name,
                    })
                    try:
                        await asyncio.wait_for(
                            asyncio.to_thread(_store_in_chromadb, text, collection_id, pf.original_name),
                            timeout=_cap(CHROMA_STORE_TIMEOUT_S),
                        )
                        pf.chromadb_collection = collection_id
                        ctx.chromadb_collections.append(collection_id)
                        log.info("PDF stored in ChromaDB",
                                 file=pf.original_name, pages=page_count,
                                 chars=len(text), collection=collection_id)
                    except asyncio.TimeoutError:
                        log.error("ChromaDB storage timed out",
                                  file=pf.original_name, pages=page_count,
                                  timeout_s=CHROMA_STORE_TIMEOUT_S)
                        emit({
                            "type": "file_processing",
                            "stage": "chroma_store_timeout",
                            "message": f"{pf.original_name}: vector embedding timed out",
                            "file": pf.original_name,
                        })
                    except Exception as e:
                        log.error("ChromaDB storage failed", error=str(e))
                    pf.extracted_text = text  # retained for failure detection only

            except asyncio.TimeoutError:
                # PyMuPDF extract timed out (or any inner wait_for not handled
                # specifically). Record per-file failure but DO NOT abort
                # the whole upload — other files still get processed.
                log.error("PDF processing timed out", file=pf.original_name,
                          timeout_s=PDF_EXTRACT_TIMEOUT_S)
                emit({
                    "type": "file_processing",
                    "stage": "pdf_extract_timeout",
                    "message": f"{pf.original_name}: text extraction timed out",
                    "file": pf.original_name,
                })
                if not pf.gemini_uri:
                    pf.error = f"PDF text extraction timed out after {PDF_EXTRACT_TIMEOUT_S}s"
            except Exception as e:
                if not pf.gemini_uri:
                    pf.error = f"PDF processing failed: {e}"

        # --- Step 4: Text extraction for DOCX / XLSX (Gemini Files API not supported) ---
        elif ext == ".docx":
            emit({
                "type": "file_processing",
                "stage": "docx_extract_start",
                "message": f"Extracting text from {pf.original_name}...",
                "file": pf.original_name,
            })
            try:
                text = await asyncio.wait_for(
                    asyncio.to_thread(_extract_docx_text, local_path),
                    timeout=_cap(DOCX_EXTRACT_TIMEOUT_S),
                )
                log.debug("DOCX text extracted",
                          file=pf.original_name, chars=len(text))
                if text.strip():
                    # Phase B: every DOCX goes to ChromaDB. Size threshold removed.
                    collection_id = f"inline_{thread_id}_{pf.file_id[:8]}"
                    try:
                        await asyncio.wait_for(
                            asyncio.to_thread(
                                _store_in_chromadb, text, collection_id, pf.original_name),
                            timeout=_cap(CHROMA_STORE_TIMEOUT_S),
                        )
                        pf.chromadb_collection = collection_id
                        ctx.chromadb_collections.append(collection_id)
                        log.info("DOCX stored in ChromaDB",
                                 file=pf.original_name, chars=len(text),
                                 collection=collection_id)
                    except asyncio.TimeoutError:
                        log.error("ChromaDB storage timed out for DOCX",
                                  file=pf.original_name, timeout_s=CHROMA_STORE_TIMEOUT_S)
                    except Exception as e:
                        log.error("ChromaDB storage failed for DOCX", error=str(e))
                    pf.extracted_text = text  # retained for failure detection only
            except asyncio.TimeoutError:
                log.error("DOCX extraction timed out", file=pf.original_name,
                          timeout_s=DOCX_EXTRACT_TIMEOUT_S)
                pf.error = f"DOCX extraction timed out after {DOCX_EXTRACT_TIMEOUT_S}s"
            except Exception as e:
                pf.error = f"Failed to read DOCX: {e}"

        elif ext == ".xlsx":
            emit({
                "type": "file_processing",
                "stage": "xlsx_extract_start",
                "message": f"Extracting text from {pf.original_name}...",
                "file": pf.original_name,
            })
            try:
                text = await asyncio.wait_for(
                    asyncio.to_thread(_extract_xlsx_text, local_path),
                    timeout=_cap(XLSX_EXTRACT_TIMEOUT_S),
                )
                log.debug("XLSX text extracted",
                          file=pf.original_name, chars=len(text))
                if text.strip():
                    # Phase B: every XLSX goes to ChromaDB. Size threshold removed.
                    collection_id = f"inline_{thread_id}_{pf.file_id[:8]}"
                    try:
                        await asyncio.wait_for(
                            asyncio.to_thread(
                                _store_in_chromadb, text, collection_id, pf.original_name),
                            timeout=_cap(CHROMA_STORE_TIMEOUT_S),
                        )
                        pf.chromadb_collection = collection_id
                        ctx.chromadb_collections.append(collection_id)
                        log.info("XLSX stored in ChromaDB",
                                 file=pf.original_name, chars=len(text),
                                 collection=collection_id)
                    except asyncio.TimeoutError:
                        log.error("ChromaDB storage timed out for XLSX",
                                  file=pf.original_name, timeout_s=CHROMA_STORE_TIMEOUT_S)
                    except Exception as e:
                        log.error("ChromaDB storage failed for XLSX", error=str(e))
                    pf.extracted_text = text  # retained for failure detection only
            except asyncio.TimeoutError:
                log.error("XLSX extraction timed out", file=pf.original_name,
                          timeout_s=XLSX_EXTRACT_TIMEOUT_S)
                pf.error = f"XLSX extraction timed out after {XLSX_EXTRACT_TIMEOUT_S}s"
            except Exception as e:
                pf.error = f"Failed to read XLSX: {e}"

        # Image branch — JPEG / PNG / WebP. Vision OCR extracts text and
        # routes it through the single ChromaDB pipeline. Phase B: no more
        # inline_text population; agents read via get_full_attachment.
        elif ext in (".jpg", ".jpeg", ".png", ".webp"):
            emit({
                "type": "file_processing",
                "stage": "image_ocr_start",
                "message": f"OCR-ing {pf.original_name}...",
                "file": pf.original_name,
            })
            try:
                text = await asyncio.wait_for(
                    asyncio.to_thread(_vision_ocr_image, local_path, pf.original_name),
                    timeout=_cap(120),
                )

                # --- Readability gate (post-OCR) --------------------------
                # Ask the OCR output whether it is usable, rather than asking
                # the pixels whether they look sharp. See the comment on
                # OCR_STATUS_UNREADABLE for why the pre-OCR version was
                # removed. `force_ocr` is the user's explicit override and
                # bypasses the gate entirely.
                unreadable, quality_reason = _ocr_output_is_unreadable(text)
                _tel = _image_ocr_telemetry(local_path, text, quality_reason)
                log.info("Image OCR quality", file=pf.original_name, **_tel)

                # Resolution caveat — fires even when the text reads as
                # "clean", because that is exactly the dangerous case: at
                # ~55 DPI the model produces fluent, confident, WRONG output
                # (measured: "Kanayan" -> "KHACHATAN"). No downstream check
                # can catch a plausible misread; only the pixel count can.
                _low_res, _dpi = _resolution_warning(_tel["width"], _tel["height"])
                if _low_res and not unreadable and text.strip():
                    log.warning("Low-resolution image — text may be misread",
                                file=pf.original_name, estimated_dpi=_dpi,
                                width=_tel["width"], height=_tel["height"])
                    emit({
                        "type": "file_processing",
                        "stage": "low_resolution_warning",
                        "message": low_resolution_user_message(
                            pf.original_name, _tel["width"], _tel["height"]),
                        "file": pf.original_name,
                        "width": _tel["width"],
                        "height": _tel["height"],
                    })

                # The model's own admission of defeat. It is instructed to
                # write [illegible] rather than guess; when it does, say so,
                # because the answer will be built on a page with holes.
                if _tel["illegible_markers"] >= _ILLEGIBLE_WARN_THRESHOLD:
                    log.warning("OCR left illegible markers",
                                file=pf.original_name,
                                count=_tel["illegible_markers"])
                    emit({
                        "type": "file_processing",
                        "stage": "partial_read_warning",
                        "message": (
                            f"Parts of \"{pf.original_name}\" could not be read "
                            f"({_tel['illegible_markers']} passages). My answer "
                            f"will be based on the rest of the page — a clearer "
                            f"copy would fill the gaps."
                        ),
                        "file": pf.original_name,
                        "illegible_markers": _tel["illegible_markers"],
                    })

                if not force_ocr and unreadable:
                    # OCR ran and produced nothing trustworthy. Withhold the
                    # output rather than feeding garbage to the agents, and
                    # tell the user why in terms they can act on.
                    pf.ocr_status = OCR_STATUS_UNREADABLE
                    log.warning("Image OCR unusable — withholding text",
                                file=pf.original_name, reason=quality_reason)
                    emit({
                        "type": "file_processing",
                        "stage": "unreadable_warning",
                        "message": unreadable_user_message(pf.original_name),
                        "file": pf.original_name,
                        "reason": quality_reason,
                        # The frontend renders a "Use it anyway" action from this.
                        "can_force_ocr": True,
                    })
                    # Deliberately NOT `continue` — the loop tail appends to
                    # ctx.files and writes the thread_files row, and both are
                    # required for `ocr_retry_unreadable_files` to find this
                    # file when the user confirms.

                elif text.strip():
                    if force_ocr and unreadable:
                        log.info("Unreadable OCR accepted on user override",
                                 file=pf.original_name, reason=quality_reason)
                    # Phase B: every image's OCR text goes to ChromaDB.
                    collection_id = f"inline_{thread_id}_{pf.file_id[:8]}"
                    try:
                        await asyncio.wait_for(
                            asyncio.to_thread(
                                _store_in_chromadb, text, collection_id, pf.original_name),
                            timeout=_cap(CHROMA_STORE_TIMEOUT_S),
                        )
                        pf.chromadb_collection = collection_id
                        ctx.chromadb_collections.append(collection_id)
                        log.info("Image OCR stored in ChromaDB",
                                 file=pf.original_name, chars=len(text),
                                 collection=collection_id)
                    except asyncio.TimeoutError:
                        log.error("ChromaDB storage timed out for image OCR text",
                                  file=pf.original_name, timeout_s=CHROMA_STORE_TIMEOUT_S)
                    except Exception as e:
                        log.error("ChromaDB storage failed for image OCR text",
                                  file=pf.original_name, error=str(e))
                    pf.extracted_text = text  # retained for failure detection only
                else:
                    log.warning("Image OCR returned no text",
                                file=pf.original_name)
            except asyncio.TimeoutError:
                # Infrastructure, not image quality — say so, and do NOT
                # emit a readability warning.
                log.error("Image OCR timed out", file=pf.original_name)
                pf.error = "Image OCR timed out"
                emit({
                    "type": "file_processing",
                    "stage": "ocr_unavailable",
                    "message": (
                        f"Reading \"{pf.original_name}\" took too long and was "
                        f"stopped. This is a problem on our side, not with your "
                        f"file — please try again."
                    ),
                    "file": pf.original_name,
                })
            except Exception as e:
                # Same: a failed CALL is ours to own. The readability gate is
                # never reached here, so the user is never told their image is
                # unclear because of an outage (the 2026-08-10 401 incident).
                pf.error = f"Image OCR failed: {short_err(e)}"
                log.error("Image OCR call failed — not a quality verdict",
                          file=pf.original_name, error=short_err(e))
                emit({
                    "type": "file_processing",
                    "stage": "ocr_unavailable",
                    "message": (
                        f"I couldn't process \"{pf.original_name}\" just now — "
                        f"the text-recognition service didn't respond. This is "
                        f"a problem on our side, not with your file. Please try "
                        f"again in a moment."
                    ),
                    "file": pf.original_name,
                })

        # CSV: extract → ChromaDB (Phase B: no more dependence on Gemini URI).
        elif ext == ".csv":
            try:
                text = await asyncio.wait_for(
                    asyncio.to_thread(_extract_csv_text, local_path),
                    timeout=_cap(CSV_EXTRACT_TIMEOUT_S),
                )
                if text.strip():
                    collection_id = f"inline_{thread_id}_{pf.file_id[:8]}"
                    try:
                        await asyncio.wait_for(
                            asyncio.to_thread(
                                _store_in_chromadb, text, collection_id, pf.original_name),
                            timeout=_cap(CHROMA_STORE_TIMEOUT_S),
                        )
                        pf.chromadb_collection = collection_id
                        ctx.chromadb_collections.append(collection_id)
                        log.info("CSV stored in ChromaDB",
                                 file=pf.original_name, chars=len(text),
                                 collection=collection_id)
                    except asyncio.TimeoutError:
                        log.error("ChromaDB storage timed out for CSV",
                                  file=pf.original_name, timeout_s=CHROMA_STORE_TIMEOUT_S)
                    except Exception as e:
                        log.error("ChromaDB storage failed for CSV", error=str(e))
                    pf.extracted_text = text
            except asyncio.TimeoutError:
                log.warning("CSV extraction timed out",
                            file=pf.original_name, timeout_s=CSV_EXTRACT_TIMEOUT_S)
            except Exception as e:
                log.warning("CSV extraction failed",
                            file=pf.original_name, error=str(e)[:200])

        elif ext in (".txt", ".md"):
            # Phase B: txt/md content goes to ChromaDB. No truncation; users'
            # no-info-loss principle applies — read the full file.
            try:
                with open(local_path, "r", encoding="utf-8", errors="replace") as f:
                    text = f.read()
                if text.strip():
                    collection_id = f"inline_{thread_id}_{pf.file_id[:8]}"
                    try:
                        await asyncio.wait_for(
                            asyncio.to_thread(
                                _store_in_chromadb, text, collection_id, pf.original_name),
                            timeout=_cap(CHROMA_STORE_TIMEOUT_S),
                        )
                        pf.chromadb_collection = collection_id
                        ctx.chromadb_collections.append(collection_id)
                        log.info("txt/md stored in ChromaDB",
                                 file=pf.original_name, chars=len(text),
                                 collection=collection_id)
                    except asyncio.TimeoutError:
                        log.error("ChromaDB storage timed out for txt/md",
                                  file=pf.original_name, timeout_s=CHROMA_STORE_TIMEOUT_S)
                    except Exception as e:
                        log.error("ChromaDB storage failed for txt/md", error=str(e))
                    pf.extracted_text = text
            except Exception as e:
                log.warning("txt/md read failed",
                            file=pf.original_name, error=str(e)[:200])

        # If Gemini upload failed and no text was extracted, mark as error.
        # A blur-skipped image legitimately has no content YET — that is a
        # deliberate deferral awaiting the user's "use it anyway", not an
        # extraction failure, and labelling it as one would both mislead the
        # user and mask the real blur message.
        if (not pf.gemini_uri and not pf.extracted_text
                and not pf.chromadb_collection and not pf.error
                and pf.ocr_status != OCR_STATUS_UNREADABLE):
            pf.error = "No content could be extracted from this file"

        # --- Gap #3: file-nature classifier ---
        # Runs one Gemini Flash Lite call per file BEFORE the SQLite save so
        # the file_kind is persisted alongside the rest of the metadata.
        # Skips silently on:
        #   * extraction failure (pf.error set) — nothing to classify
        #   * blur-skipped image (ocr_status UNREADABLE) — content is
        #     deferred, not available yet
        #   * no extracted_text — Chroma-only paths (rare; the current
        #     ingest always retains pf.extracted_text for text-based
        #     formats via `pf.extracted_text = text` above)
        # Fails open — any exception in the classifier leaves pf.file_kind
        # empty, which downstream treats as "unknown, skip specialised
        # handling".
        if (
            not pf.error
            and pf.ocr_status != OCR_STATUS_UNREADABLE
            and pf.extracted_text
            and pf.extracted_text.strip()
        ):
            try:
                from core.file_classifier import classify_file_kind
                # Run in a thread — the classifier does a blocking LLM call
                # (Flash Lite ~200ms). Bounded by an outer 15 s wall clock
                # so a hung classifier can't stall the ingest pipeline.
                _kind, _conf = await asyncio.wait_for(
                    asyncio.to_thread(
                        classify_file_kind, pf.extracted_text, pf.original_name,
                    ),
                    timeout=_cap(15.0),
                )
                pf.file_kind = _kind or ""
                pf.file_kind_confidence = float(_conf or 0.0)
                log.info("File-kind classifier ran",
                         file=pf.original_name,
                         kind=pf.file_kind,
                         confidence=round(pf.file_kind_confidence, 2))
            except asyncio.TimeoutError:
                log.warning("File-kind classifier timed out",
                            file=pf.original_name, timeout_s=15.0)
            except Exception as _fk_err:
                log.warning("File-kind classifier errored — proceeding without kind",
                            file=pf.original_name, error=str(_fk_err)[:200])

        ctx.files.append(pf)

        # --- Persist to SQLite thread_files ---
        # Wrapped in wait_for so a slow PostgreSQL connection cannot hang the
        # whole request after the heavy lifting (extract / OCR / embed) is
        # already done. SQLite save is normally < 10 ms; the 30 s ceiling
        # catches pathological cases (connection pool exhaustion etc).
        try:
            await asyncio.wait_for(
                chat_store.save_thread_file(thread_id, pf),
                timeout=SQLITE_SAVE_TIMEOUT_S,
            )
        except asyncio.TimeoutError:
            log.error("save_thread_file timed out — file processed but not persisted",
                      file=pf.original_name, timeout_s=SQLITE_SAVE_TIMEOUT_S)
        except Exception as e:
            log.error("Failed to save thread_file record", file=pf.original_name, error=str(e))

        # ocr_status is NOT part of save_thread_file's INSERT column list, so
        # it has to be written afterwards via its own UPDATE — which requires
        # the row to already exist. Hence this sits below the save, not above.
        if pf.ocr_status == OCR_STATUS_PENDING:
            try:
                await chat_store.update_ocr_status(
                    thread_id, pf.file_id, OCR_STATUS_PENDING,
                )
            except Exception as e:
                log.warning("Could not persist pending OCR status",
                            file=pf.original_name, error=str(e)[:200])
        if pf.ocr_status == OCR_STATUS_UNREADABLE:
            try:
                await chat_store.update_ocr_status(
                    thread_id, pf.file_id, OCR_STATUS_UNREADABLE,
                )
            except Exception as e:
                # Non-fatal: the user still sees the blur warning. They lose
                # the one-click "use it anyway" (the file won't be found by
                # ocr_retry_unreadable_files) and would need to re-upload.
                log.warning("Could not persist ocr_unreadable status",
                            file=pf.original_name, error=str(e)[:200])

        log.info("File processed",
                 file=pf.original_name, type=pf.file_type,
                 gemini=bool(pf.gemini_uri), chromadb=bool(pf.chromadb_collection),
                 text_len=len(pf.extracted_text))

    # Build summary
    if _reordered:
        # Back to upload order for everything downstream (document order in
        # the prompt, file lists). Files turned away before processing keep
        # their place in front, as before.
        _turned_away = [p for p in ctx.files if id(p) not in _upload_pos]
        _processed = sorted((p for p in ctx.files if id(p) in _upload_pos),
                            key=lambda p: _upload_pos[id(p)])
        ctx.files = _turned_away + _processed
        _coll_pos = {p.chromadb_collection: _upload_pos[id(p)]
                     for p in _processed if p.chromadb_collection}
        ctx.chromadb_collections = sorted(
            ctx.chromadb_collections,
            key=lambda c: _coll_pos.get(c, len(_upload_pos)))

    type_counts: dict[str, int] = {}
    for pf in ctx.files:
        if not pf.error:
            type_counts[pf.file_type] = type_counts.get(pf.file_type, 0) + 1
    parts = [f"{c} {t}{'s' if c > 1 else ''}" for t, c in type_counts.items()]
    ctx.summary = f"Processed {', '.join(parts)}" if parts else "No files processed"

    emit({
        "type": "file_processing",
        "stage": "all_files_done",
        "message": ctx.summary,
        "files": ctx.file_names,
        "errors": [{"name": pf.original_name, "error": pf.error}
                   for pf in ctx.files if pf.error],
    })

    log.info("File processing complete",
             total=len(files), summary=ctx.summary,
             chromadb=len(ctx.chromadb_collections))

    return ctx


# ---------------------------------------------------------------------------
# Public wrappers for the case workspace worker (docs/case_workspace_foundation.md,
# decision 12). Additive only: the worker imports these three names and never
# an underscored helper. They take a `log_name` (the caller passes a document
# id) so no filename reaches a log line, and they touch nothing but the file
# they are given: no uploads/, thread_files, Gemini Files or Chroma.
# ---------------------------------------------------------------------------

@dataclass
class PageText:
    """One page of a PDF or image. `source` is "layer" (embedded text) or "ocr"."""
    page: int                       # 1-based
    text: str
    source: str = "layer"
    confidence: float | None = None


class OCRUnavailable(RuntimeError):
    """Vision OCR was required and came back empty for every page it was asked
    to read: the call failed (credentials, quota, network) rather than the
    pages being blank. The caller treats it as transient and retries."""


# 2026-12-14: India Post's "Article Tracking Result" printout draws every
# table cell (event, date, office, the "Refused" remark) as its own small
# picture of text. The page keeps a thin real text layer (headings, 50-350
# characters), so neither the no-layer rule nor the junk-layer check fired,
# and the delivery events, which are the proof of service in a cheque case,
# never reached the case brief: it called the tables blank. Measured on
# 2,309 pages of 332 local PDFs: the 8 tracking pages carry 49-98 small
# images covering 17-33% of the page under at most 350 characters of layer;
# outside them the rule below matches 2 pages of one tiled scan whose layer
# is thin, where a Vision pass is the right call anyway.
_TEXT_IMAGE_SMALL_SHARE = 0.05       # an image under 5% of the page is "small"
_TEXT_IMAGE_MIN_COUNT = 20
_TEXT_IMAGE_MIN_COVERAGE = 0.10
_TEXT_IMAGE_MAX_LAYER_CHARS = 600


def _pages_with_text_as_images(path: str, layer: list[str]) -> list[int]:
    """0-based pages whose text is mostly small placed images over a thin
    layer. Never raises: [] on any failure (the previous behaviour)."""
    try:
        import fitz

        doc = fitz.open(path)
    except Exception:
        return []
    out: list[int] = []
    try:
        for i, page in enumerate(doc):
            if i >= len(layer) or len((layer[i] or "").strip()) > _TEXT_IMAGE_MAX_LAYER_CHARS:
                continue
            area = float(page.rect.width * page.rect.height)
            if area <= 0:
                continue
            n, covered = 0, 0.0
            for info in page.get_image_info():
                bbox = info.get("bbox")
                if not bbox:
                    continue
                r = fitz.Rect(*bbox) & page.rect
                if r.is_empty:
                    continue
                a = float(r.width * r.height)
                if a / area < _TEXT_IMAGE_SMALL_SHARE:
                    n += 1
                    covered += a
            if n >= _TEXT_IMAGE_MIN_COUNT and covered / area >= _TEXT_IMAGE_MIN_COVERAGE:
                out.append(i)
    except Exception:
        return out
    finally:
        try:
            doc.close()
        except Exception:
            pass
    return out


def extract_pdf_pages(path: str, log_name: str = "") -> tuple[list[PageText], str]:
    """Per-page text of a PDF with the chat upload path's layer-vs-OCR policy,
    minus the thread plumbing.

    1. PyMuPDF text layer and raster coverage per page (`_extract_pdf_layer_profile`).
    2. Pages whose layer is a scanner app's junk OCR (`_detect_junk_ocr_layer`),
       image-backed pages with no layer at all and pages whose text is drawn
       as many small images over a thin layer (`_pages_with_text_as_images`)
       are re-read with Vision OCR one page at a time (`_vision_ocr_pdf_pages`,
       cached per file hash + page).
    3. A garbled non-Latin layer (broken CMaps) or junk on most pages sends the
       whole file to OCR.

    Returns (pages, extractor), extractor in pdf_text | pdf_text+ocr_pages |
    pdf_ocr. Empty pages are returned with text "" so numbering is complete.
    Raises ValueError for an encrypted or empty PDF (callers map the message
    to encrypted_pdf / empty_pdf) and OCRUnavailable when OCR was needed for
    the whole file, or for three or more pages, and nothing came back.
    """
    label = log_name or os.path.basename(path)
    layer, coverage, page_count = _extract_pdf_layer_profile(path)
    joined = "\n".join(t for t in layer if t.strip())
    whole = not joined.strip()
    targets: set[int] = set()
    if not whole:
        profile = _script_profile(joined)
        garbled, reason = _is_garbled_by_script(profile)
        if garbled and profile.get("nonlatin_letters", 0) >= 50:
            log.warning("Garbled non-Latin text layer: whole-document OCR", file=label, reason=reason)
            whole = True
    if not whole:
        junk = _detect_junk_ocr_layer(layer, coverage)
        if junk["junk"] and junk["whole_doc"]:
            log.warning("Junk OCR layer on most pages: whole-document OCR", file=label,
                        junk_pages=len(junk["junk_pages"]), page_count=page_count)
            whole = True
        else:
            targets.update(junk["junk_pages"])
            targets.update(i for i, (t, c) in enumerate(zip(layer, coverage))
                           if not (t or "").strip() and c >= _SCANNER_LAYER_MIN_COVERAGE)
            pictured = [i for i in _pages_with_text_as_images(path, layer) if i not in targets]
            if pictured:
                log.info("Text drawn as images: OCR those pages", file=label, pages=len(pictured))
                targets.update(pictured)
    if whole:
        targets = set(range(page_count))
    ocr: dict[int, str] = {}
    if targets:
        ocr = _vision_ocr_pdf_pages(path, sorted(targets), emit=None, file_name=label)
        if (whole or len(targets) >= 3) and not any((ocr.get(i) or "").strip() for i in targets):
            raise OCRUnavailable(f"OCR returned nothing for {len(targets)} page(s)")
    pages = [
        PageText(i + 1, (ocr.get(i) or "").strip(), "ocr") if i in targets
        else PageText(i + 1, (layer[i] or "").strip(), "layer")
        for i in range(page_count)
    ]
    extractor = "pdf_ocr" if whole else ("pdf_text+ocr_pages" if targets else "pdf_text")
    log.info("PDF extracted", file=label, pages=page_count, ocr_pages=len(targets), extractor=extractor)
    return pages, extractor


def extract_image_page(path: str, log_name: str = "") -> PageText:
    """Vision OCR of one image as page 1. Raises when the OCR call itself
    fails; returns empty text when the model read nothing (`_vision_ocr_image`
    contract of 2026-08-10)."""
    text = _vision_ocr_image(path, filename=log_name or os.path.basename(path))
    return PageText(1, (text or "").strip(), "ocr")


def extract_office_text(path: str, ext: str, log_name: str = "") -> str:
    """Plain text of a DOCX (Krutidev-aware), XLSX (one `### Sheet:` block per
    worksheet), CSV, TXT or MD file. Row caps and truncation markers are the
    chat path's (`XLSX_CSV_MAX_ROWS`)."""
    ext = (ext or "").lower().lstrip(".")
    if ext == "docx":
        return _extract_docx_text(path)
    if ext == "xlsx":
        return _extract_xlsx_text(path)
    if ext == "csv":
        return _extract_csv_text(path)
    if ext in ("txt", "md"):
        return _read_text_file(path)
    raise ValueError(f"extract_office_text: unsupported extension {ext!r}")


def _read_text_file(path: str) -> str:
    raw = Path(path).read_bytes()
    if raw.startswith(b"\xef\xbb\xbf"):
        return raw.decode("utf-8-sig", errors="replace")
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        return raw.decode("utf-16", errors="replace")
    return raw.decode("utf-8", errors="replace")
