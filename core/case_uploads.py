"""One document on its way into a case: reserve, upload, verify, queue.

Two doors lead here: the lawyer's own upload (``core/case_routes.py``) and the
client's upload link (``core/case_client_upload.py``). Both run this code, so a
file is checked, stored and read the same way whoever sent it; only ``source``
and the name in the audit trail differ.

Uploads never pass through this process. ``start_upload`` reserves a row and
hands out a presigned PUT for an id-only key. ``finish_upload`` verifies the
object with a HEAD (size, server-side encryption), sniffs its first 8 KB, then
marks the row ``queued`` (plus an ``ingest`` job) or, for audio and video while
recordings are not read, ``unsupported`` (stored for later). A rejection marks the row ``failed`` with a code and
deletes the object.

Logging rule: ids, sizes, codes and outcomes only. Never a filename.
"""
from __future__ import annotations

import asyncio
import uuid
from typing import Optional

from fastapi import HTTPException

from core import settings as _settings
from core.case_models import DocumentPresignIn
from core.case_s3 import raw_key
from core.case_sniff import SNIFF_BYTES, SUPPORTED_TYPES, is_media_ext, matches, sanitise_filename
from core.case_store import (
    ACTION_DOC_COMPLETE, ACTION_DOC_PRESIGN, DOC_FAILED, DOC_QUEUED, DOC_UNSUPPORTED, DOC_UPLOADING,
    CaseLimitError, CaseStoreProtocol,
)
from core.case_transcribe import recordings_on
from core.logger import get_logger, short_err

log = get_logger("CaseUploads")

SOURCE_LAWYER, SOURCE_CLIENT = "lawyer", "client"


def cfg(name: str, default, cast=int):
    try:
        return cast(getattr(_settings, name, default))
    except (TypeError, ValueError):
        return default


def max_file_bytes() -> int:
    return int(cfg("CASE_MAX_FILE_MB", 1024, float) * 1024 * 1024)


def max_case_bytes() -> int:
    return int(cfg("CASE_MAX_BYTES_PER_CASE_GB", 5, float) * 1024 ** 3)


def max_docs() -> int:
    return max(1, cfg("CASE_MAX_DOCS_PER_CASE", 500))


def presign_ttl() -> int:
    return max(60, cfg("CASE_PRESIGN_TTL_SEC", 900))


def job_max_attempts() -> int:
    return max(1, cfg("CASE_JOB_MAX_ATTEMPTS", 4))


def expected_sse() -> str:
    return (getattr(_settings, "CASE_S3_SSE", "AES256") or "").strip()


async def start_upload(store: CaseStoreProtocol, s3, *, case_id: str, owner: str, body: DocumentPresignIn,
                       actor: str, request_id: str, source: str = SOURCE_LAWYER,
                       link_id: Optional[str] = None) -> Optional[dict]:
    """Reserve a row and return it with ``upload`` and ``duplicate_hint``.
    ``None`` when the case is not the owner's. ``CaseLimitError`` is left to the
    caller: the two doors word a limit differently."""
    safe_name, ext = sanitise_filename(body.filename)
    spec = SUPPORTED_TYPES.get(ext)
    if spec is None:
        raise HTTPException(status_code=422, detail={
            "code": "unsupported_type", "ext": ext, "allowed": sorted(SUPPORTED_TYPES)})
    if body.size_bytes > max_file_bytes():
        raise HTTPException(status_code=413, detail={"code": "file_too_large", "max_bytes": max_file_bytes()})

    doc_id = str(uuid.uuid4())
    key = raw_key(case_id, doc_id, ext)
    client_sha = body.client_sha256.lower() or None
    fields = {
        "filename": safe_name, "ext": ext, "declared_mime": body.content_type or spec[1],
        "size_bytes": body.size_bytes, "client_sha256": client_sha, "s3_key": key,
        "source": source, "link_id": link_id,
    }
    doc = await store.create_document(case_id, owner, doc_id, fields, max_docs=max_docs(), max_bytes=max_case_bytes())
    if doc is None:
        return None
    upload = await asyncio.to_thread(s3.presign_put, key, spec[1], presign_ttl())
    hint = None
    if client_sha:
        hint = await store.find_duplicate(case_id, sha256=client_sha, exclude_doc_id=doc_id)
    await store.record_audit(case_id, actor, ACTION_DOC_PRESIGN, object_id=doc_id, request_id=request_id)
    return {**doc, "upload": upload, "duplicate_hint": hint}


async def finish_upload(store: CaseStoreProtocol, s3, doc: dict, *, owner: str, actor: str, request_id: str) -> dict:
    """Verify what the browser put and queue it. Idempotent: a row that already
    left ``uploading`` is returned unchanged."""
    if doc["status"] != DOC_UPLOADING:
        return {**doc, "duplicate_hint": None}
    cid, did, key = doc["case_id"], doc["doc_id"], doc["s3_key"]

    async def reject(code: str, http: int, head=None, sniffed: str = ""):
        if head is not None and head.exists:
            try:
                await asyncio.to_thread(s3.delete, key, head.version_id or None)
            except Exception as e:
                log.warning("Delete of rejected object failed", case=cid[:8], doc=did[:8], error=short_err(e))
        await store.finish_complete(cid, did, owner, outcome=DOC_FAILED, error_code=code, sniffed_mime=sniffed)
        await store.record_audit(cid, actor, ACTION_DOC_COMPLETE, object_id=f"{did}:failed:{code}",
                                 request_id=request_id)
        log.info("Document complete rejected", case=cid[:8], doc=did[:8], code=code)
        raise HTTPException(status_code=http, detail={"code": code, "doc_id": did})

    try:
        head = await asyncio.to_thread(s3.head, key)
    except Exception as e:
        log.warning("HEAD failed at complete", case=cid[:8], doc=did[:8], error=short_err(e))
        raise HTTPException(status_code=503, detail={"code": "storage_error", "doc_id": did})
    if not head.exists:
        await reject("object_missing", 409)
    if head.size != int(doc["size_bytes"]) or head.size > max_file_bytes():
        await reject("size_mismatch", 422, head)
    expected = expected_sse()
    if not head.sse or (expected and head.sse != expected):
        await reject("sse_missing", 422, head)
    try:
        first = await asyncio.to_thread(s3.read_range, key, 0, SNIFF_BYTES - 1, head.version_id or None)
    except Exception as e:
        log.warning("Ranged read failed at complete", case=cid[:8], doc=did[:8], error=short_err(e))
        raise HTTPException(status_code=503, detail={"code": "storage_error", "doc_id": did})
    ok, sniffed = matches(first, doc["ext"])
    if not ok:
        await reject("mime_mismatch", 422, head, sniffed)

    outcome, enqueue, hint = DOC_QUEUED, True, None
    if is_media_ext(doc["ext"]) and not recordings_on():
        outcome, enqueue = DOC_UNSUPPORTED, False          # stored; read later with POST .../read
    else:
        # Same ETag and size as a stored sibling is a HINT for the UI. The
        # job is queued regardless: only the worker's sha256 can prove the
        # bytes are identical (same ETag + size, different bytes is possible).
        hint = await store.find_duplicate(cid, etag=head.etag, size=head.size, exclude_doc_id=did)
    out = await store.finish_complete(
        cid, did, owner, outcome=outcome, sniffed_mime=sniffed, sse=head.sse,
        version_id=head.version_id, etag=head.etag,
        enqueue_job=enqueue, max_attempts=job_max_attempts(),
    )
    await store.record_audit(cid, actor, ACTION_DOC_COMPLETE, object_id=f"{did}:{outcome}", request_id=request_id)
    return {**(out or doc), "duplicate_hint": hint}
