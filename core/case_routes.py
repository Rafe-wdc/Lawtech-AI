"""Case workspace HTTP API. Slice 1: cases. Slice 2: documents, status, soft
delete. Slice 4: brief generation and the suggestion approval queue.

Mounted by ``core/gateway.py`` only when ``CASE_WORKSPACE_ENABLED`` is on, so
with the flag off every path under ``/pyapi/cases`` is a plain 404.

Every route requires the service API key (``require_user_key``, like the rest
of the gateway) **and** the lawyer's JWT (``resolve_case_user``). Every store
call is scoped by ``owner_user_id``; a case or document that belongs to
someone else is indistinguishable from one that does not exist (404).

Uploads never pass through this process: ``presign`` hands the browser a
presigned PUT for an id-only key, ``complete`` verifies the object with a
HEAD (size, server-side encryption) and sniffs its first 8 KB, then marks the
row ``queued`` (plus an ``ingest`` job) or ``unsupported`` (audio and video,
stored for later). Rejections mark the row ``failed`` with a code and delete
the object. A sibling with the same ETag and size is reported as
``duplicate_hint`` only: extraction is never skipped on that signal, the
worker marks ``duplicate`` after confirming the sha256 (decision 30 Oct).

Logging rule: ids, sizes, codes and outcomes only. Never a filename.

Slice 4: ``POST /{case_id}/brief`` queues one brief (202; 409 while one is
in flight or when no document is ready), the worker fills it, ``GET
/{case_id}/brief`` returns the latest with its status. Suggestions (missing
documents, next steps, client questions) are ``pending`` until the case's
owner approves or rejects them, and ``reopen`` takes a decision back. A
``conflict`` (two papers disagree) is approved with the side the advocate
relies on; the brief's deadlines are then counted again from it, without
asking the model. There are no roles: a case is visible to its
owner only, so ownership is the whole check (product decision, 15 Dec 2026).

The router is built by a factory so the gateway can pass its slowapi limiter
(defined in ``core/gateway.py``; importing it here would be circular and would
pull the whole agent graph into tests). Tests build the router without one.
"""
from __future__ import annotations

import asyncio
import uuid
from datetime import datetime, timedelta, timezone
from typing import Callable, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status

from config.case_types import MATTER_TYPES, SIDES, STAGES, as_suggestions
from core import settings as _settings
from core.auth import require_user_key
from core.case_auth import resolve_case_user
from core.case_deadlines import CHOICES, india_today, refresh_days_left
from core.case_models import (
    CASE_NUMBER_MAX, CNR_MAX, FILENAME_MAX, LIST_MAX_LIMIT, OBJECTIVE_MAX, SHORT_MAX, SLUG_MAX, TITLE_MAX,
    BriefListOut, BriefOut, BriefRequestOut,
    CaseCreate, CaseDeleteOut, CaseListOut, CaseMetaOut, CaseOut, CaseSearchIn, CaseStatusOut, CaseUpdate,
    DocumentCompleteOut, DocumentDeleteOut, DocumentListOut, DocumentOut, DocumentPresignIn,
    DocumentPresignOut, DownloadOut, SuggestionDecisionIn, SuggestionListOut, SuggestionOut,
)
from core.case_playbook import load_playbook
from core.case_s3 import get_case_s3, raw_key
from core.case_sniff import SNIFF_BYTES, SUPPORTED_TYPES, canonical_mime, is_media_ext, matches, sanitise_filename
from core.case_store import (
    ACTION_BRIEF_REQUEST, ACTION_CASE_CREATE, ACTION_CASE_DELETE, ACTION_CASE_UPDATE,
    ACTION_DOC_COMPLETE, ACTION_DOC_DELETE, ACTION_DOC_DOWNLOAD, ACTION_DOC_PRESIGN,
    ACTION_SUGGESTION_APPROVE, ACTION_SUGGESTION_REJECT, ACTION_SUGGESTION_REOPEN, CASE_VIEWS,
    DOC_FAILED, DOC_QUEUED, DOC_UNSUPPORTED, DOC_UPLOADING, KIND_CONFLICT,
    SUGGESTION_APPROVED, SUGGESTION_PENDING, SUGGESTION_REJECTED, SUGGESTION_STATUSES,
    CaseLimitError, CaseStoreProtocol, get_case_store,
)
from core.logger import get_logger, get_request_id, short_err

log = get_logger("CaseRoutes")

DOC_LIST_MAX_LIMIT = 500


def _req_id(request: Request) -> str:
    rid = getattr(request.state, "request_id", "") or get_request_id()
    return rid if rid and rid != "-" else ""


def _cfg(name: str, default, cast=int):
    try:
        return cast(getattr(_settings, name, default))
    except (TypeError, ValueError):
        return default


def _view_window_sec() -> int:
    return max(0, _cfg("CASE_AUDIT_VIEW_WINDOW_SEC", 900))


def _max_file_bytes() -> int:
    return int(_cfg("CASE_MAX_FILE_MB", 1024, float) * 1024 * 1024)


def _max_case_bytes() -> int:
    return int(_cfg("CASE_MAX_BYTES_PER_CASE_GB", 5, float) * 1024 ** 3)


def _max_docs() -> int:
    return max(1, _cfg("CASE_MAX_DOCS_PER_CASE", 500))


def _presign_ttl() -> int:
    return max(60, _cfg("CASE_PRESIGN_TTL_SEC", 900))


def _download_ttl() -> int:
    return max(30, _cfg("CASE_DOWNLOAD_TTL_SEC", 300))


def _purge_grace_days() -> int:
    return max(0, _cfg("CASE_PURGE_GRACE_DAYS", 7))


def _brief_max_attempts() -> int:
    return _cfg("CASE_BRIEF_MAX_ATTEMPTS", 3)


def _job_max_attempts() -> int:
    return max(1, _cfg("CASE_JOB_MAX_ATTEMPTS", 4))


def _expected_sse() -> str:
    return (getattr(_settings, "CASE_S3_SSE", "AES256") or "").strip()


def _uuid_or_none(value: str) -> Optional[str]:
    try:
        return str(uuid.UUID(str(value)))
    except (ValueError, AttributeError, TypeError):
        return None


def _not_found(what: str = "Case") -> HTTPException:
    return HTTPException(status_code=404, detail=f"{what} not found")


def build_case_router(limiter=None, limit_value: Optional[Callable[[], str] | str] = None) -> APIRouter:
    router = APIRouter(prefix="/pyapi/cases", tags=["cases"],
                       dependencies=[Depends(require_user_key)])

    def _rl(fn):
        """Apply the gateway's rate limit when a limiter is provided."""
        if limiter is not None and limit_value is not None:
            return limiter.limit(limit_value)(fn)
        return fn

    # ---- meta (before /{case_id} so it is never captured as an id) --------

    @router.get("/meta", response_model=CaseMetaOut)
    @_rl
    async def case_meta(request: Request, user_id: str = Depends(resolve_case_user)):
        return CaseMetaOut(
            matter_types=[{**m, "has_checklist": load_playbook(m["value"]) is not None}
                          for m in as_suggestions(MATTER_TYPES)],
            stages=as_suggestions(STAGES),
            sides=as_suggestions(SIDES),
            limits={
                "title_max": TITLE_MAX, "short_max": SHORT_MAX, "slug_max": SLUG_MAX,
                "case_number_max": CASE_NUMBER_MAX, "cnr_max": CNR_MAX,
                "objective_max": OBJECTIVE_MAX, "list_max_limit": LIST_MAX_LIMIT,
                "filename_max": FILENAME_MAX, "max_file_bytes": _max_file_bytes(),
                "max_docs_per_case": _max_docs(), "max_bytes_per_case": _max_case_bytes(),
                "supported_extensions": sorted(SUPPORTED_TYPES),
            },
        )

    # ---- cases ---------------------------------------------------------------

    @router.post("", response_model=CaseOut, status_code=status.HTTP_201_CREATED)
    @_rl
    async def create_case(
        request: Request,
        body: CaseCreate,
        user_id: str = Depends(resolve_case_user),
        store: CaseStoreProtocol = Depends(get_case_store),
    ):
        case = await store.create_case(user_id, body.model_dump())
        await store.record_audit(case["case_id"], user_id, ACTION_CASE_CREATE,
                                 object_id=case["case_id"], request_id=_req_id(request))
        return case

    @router.get("", response_model=CaseListOut)
    @_rl
    async def list_cases(
        request: Request,
        limit: int = Query(50, ge=1, le=LIST_MAX_LIMIT),
        offset: int = Query(0, ge=0),
        view: Optional[str] = Query(None, max_length=20),
        matter_type: Optional[str] = Query(None, max_length=SLUG_MAX),
        user_id: str = Depends(resolve_case_user),
        store: CaseStoreProtocol = Depends(get_case_store),
    ):
        """``view`` is one tab of the list screen (omitted: every case that is
        not deleted). ``counts`` covers every tab. To search by words, POST
        ``/search``: names never go in the address, which servers log."""
        return await _list_page(store, user_id, limit=limit, offset=offset, view=view, q=None, matter_type=matter_type)

    @router.post("/search", response_model=CaseListOut)
    @_rl
    async def search_cases(
        request: Request,
        body: CaseSearchIn,
        user_id: str = Depends(resolve_case_user),
        store: CaseStoreProtocol = Depends(get_case_store),
    ):
        """The same list, narrowed by words in the title, client, opposite
        party, case number or CNR."""
        return await _list_page(store, user_id, **body.model_dump())

    async def _list_page(store, user_id: str, *, limit: int, offset: int, view: Optional[str], q: Optional[str],
                         matter_type: Optional[str]) -> CaseListOut:
        if view is not None and view not in CASE_VIEWS:
            raise HTTPException(status_code=422, detail={"code": "bad_view", "allowed": list(CASE_VIEWS)})
        items, total, counts = await store.list_cases(user_id, limit=limit, offset=offset, view=view, q=q,
                                                      matter_type=matter_type)
        for it in items:
            it["has_checklist"] = load_playbook(it["matter_type"]) is not None
        return CaseListOut(items=items, total=total, limit=limit, offset=offset, counts=counts)

    @router.get("/{case_id}", response_model=CaseOut)
    @_rl
    async def get_case(
        request: Request,
        case_id: str,
        user_id: str = Depends(resolve_case_user),
        store: CaseStoreProtocol = Depends(get_case_store),
    ):
        case = await store.get_case(case_id, user_id)
        if case is None:
            raise _not_found()
        await store.record_view(case["case_id"], user_id, _req_id(request), _view_window_sec())
        return case

    @router.patch("/{case_id}", response_model=CaseOut)
    @_rl
    async def update_case(
        request: Request,
        case_id: str,
        body: CaseUpdate,
        user_id: str = Depends(resolve_case_user),
        store: CaseStoreProtocol = Depends(get_case_store),
    ):
        changes = body.changes()
        case = await store.update_case(case_id, user_id, changes)
        if case is None:
            raise _not_found()
        if changes:
            await store.record_audit(case["case_id"], user_id, ACTION_CASE_UPDATE,
                                     object_id=",".join(sorted(changes)), request_id=_req_id(request))
        return case

    # ---- slice 2: status and soft delete of a case -----------------------------

    @router.get("/{case_id}/status", response_model=CaseStatusOut)
    @_rl
    async def case_status(
        request: Request,
        case_id: str,
        user_id: str = Depends(resolve_case_user),
        store: CaseStoreProtocol = Depends(get_case_store),
    ):
        """Polling endpoint: per-status document counts. Audited as a view, throttled."""
        st = await store.case_status(case_id, user_id)
        if st is None:
            raise _not_found()
        await store.record_view(st["case_id"], user_id, _req_id(request), _view_window_sec())
        return st

    @router.delete("/{case_id}", response_model=CaseDeleteOut)
    @_rl
    async def delete_case(
        request: Request,
        case_id: str,
        user_id: str = Depends(resolve_case_user),
        store: CaseStoreProtocol = Depends(get_case_store),
    ):
        """Soft delete: tombstones the case and its documents, cancels queued
        jobs and schedules the purge job after the grace period."""
        out = await store.soft_delete_case(case_id, user_id, _purge_grace_days())
        if out is None:
            raise _not_found()
        await store.record_audit(out["case_id"], user_id, ACTION_CASE_DELETE,
                                 object_id=out["case_id"], request_id=_req_id(request))
        return out

    # ---- slice 2: documents ----------------------------------------------------

    @router.post("/{case_id}/documents/presign", response_model=DocumentPresignOut,
                 status_code=status.HTTP_201_CREATED)
    @_rl
    async def presign_document(
        request: Request,
        case_id: str,
        body: DocumentPresignIn,
        user_id: str = Depends(resolve_case_user),
        store: CaseStoreProtocol = Depends(get_case_store),
        s3=Depends(get_case_s3),
    ):
        cid = _uuid_or_none(case_id)
        if cid is None:
            raise _not_found()
        safe_name, ext = sanitise_filename(body.filename)
        spec = SUPPORTED_TYPES.get(ext)
        if spec is None:
            raise HTTPException(status_code=422, detail={
                "code": "unsupported_type", "ext": ext, "allowed": sorted(SUPPORTED_TYPES)})
        max_file = _max_file_bytes()
        if body.size_bytes > max_file:
            raise HTTPException(status_code=413, detail={"code": "file_too_large", "max_bytes": max_file})

        doc_id = str(uuid.uuid4())
        key = raw_key(cid, doc_id, ext)
        client_sha = body.client_sha256.lower() or None
        fields = {
            "filename": safe_name, "ext": ext, "declared_mime": body.content_type or spec[1],
            "size_bytes": body.size_bytes, "client_sha256": client_sha, "s3_key": key, "source": "lawyer",
        }
        try:
            doc = await store.create_document(cid, user_id, doc_id, fields,
                                              max_docs=_max_docs(), max_bytes=_max_case_bytes())
        except CaseLimitError as e:
            http = 409 if e.code == "case_not_active" else 413
            raise HTTPException(status_code=http, detail={"code": e.code})
        if doc is None:
            raise _not_found()

        upload = await asyncio.to_thread(s3.presign_put, key, spec[1], _presign_ttl())
        hint = None
        if client_sha:
            hint = await store.find_duplicate(cid, sha256=client_sha, exclude_doc_id=doc_id)
        await store.record_audit(cid, user_id, ACTION_DOC_PRESIGN, object_id=doc_id, request_id=_req_id(request))
        return {**doc, "upload": upload, "duplicate_hint": hint}

    @router.post("/{case_id}/documents/{doc_id}/complete", response_model=DocumentCompleteOut)
    @_rl
    async def complete_document(
        request: Request,
        case_id: str,
        doc_id: str,
        user_id: str = Depends(resolve_case_user),
        store: CaseStoreProtocol = Depends(get_case_store),
        s3=Depends(get_case_s3),
    ):
        doc = await store.get_document(case_id, doc_id, user_id)
        if doc is None:
            raise _not_found("Document")
        if doc["status"] != DOC_UPLOADING:
            return {**doc, "duplicate_hint": None}         # idempotent: already completed
        cid, did, key = doc["case_id"], doc["doc_id"], doc["s3_key"]
        rid = _req_id(request)

        async def reject(code: str, http: int, head=None, sniffed: str = ""):
            if head is not None and head.exists:
                try:
                    await asyncio.to_thread(s3.delete, key, head.version_id or None)
                except Exception as e:
                    log.warning("Delete of rejected object failed", case=cid[:8], doc=did[:8], error=short_err(e))
            await store.finish_complete(cid, did, user_id, outcome=DOC_FAILED, error_code=code,
                                        sniffed_mime=sniffed)
            await store.record_audit(cid, user_id, ACTION_DOC_COMPLETE, object_id=f"{did}:failed:{code}",
                                     request_id=rid)
            log.info("Document complete rejected", case=cid[:8], doc=did[:8], code=code)
            raise HTTPException(status_code=http, detail={"code": code, "doc_id": did})

        try:
            head = await asyncio.to_thread(s3.head, key)
        except Exception as e:
            log.warning("HEAD failed at complete", case=cid[:8], doc=did[:8], error=short_err(e))
            raise HTTPException(status_code=503, detail={"code": "storage_error", "doc_id": did})
        if not head.exists:
            await reject("object_missing", 409)
        if head.size != int(doc["size_bytes"]) or head.size > _max_file_bytes():
            await reject("size_mismatch", 422, head)
        expected = _expected_sse()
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
        if is_media_ext(doc["ext"]):
            outcome, enqueue = DOC_UNSUPPORTED, False          # stored; transcription comes later
        else:
            # Same ETag and size as a stored sibling is a HINT for the UI. The
            # job is queued regardless: only the worker's sha256 can prove the
            # bytes are identical (same ETag + size, different bytes is possible).
            hint = await store.find_duplicate(cid, etag=head.etag, size=head.size, exclude_doc_id=did)
        out = await store.finish_complete(
            cid, did, user_id, outcome=outcome, sniffed_mime=sniffed, sse=head.sse,
            version_id=head.version_id, etag=head.etag,
            enqueue_job=enqueue, max_attempts=_job_max_attempts(),
        )
        await store.record_audit(cid, user_id, ACTION_DOC_COMPLETE, object_id=f"{did}:{outcome}", request_id=rid)
        return {**out, "duplicate_hint": hint}

    @router.get("/{case_id}/documents", response_model=DocumentListOut)
    @_rl
    async def list_documents(
        request: Request,
        case_id: str,
        limit: int = Query(100, ge=1, le=DOC_LIST_MAX_LIMIT),
        offset: int = Query(0, ge=0),
        status_filter: Optional[str] = Query(None, alias="status", max_length=20),
        user_id: str = Depends(resolve_case_user),
        store: CaseStoreProtocol = Depends(get_case_store),
    ):
        res = await store.list_documents(case_id, user_id, limit=limit, offset=offset, status=status_filter)
        if res is None:
            raise _not_found()
        items, total, counts = res
        return DocumentListOut(items=items, total=total, limit=limit, offset=offset, counts=counts)

    @router.get("/{case_id}/documents/{doc_id}", response_model=DocumentOut)
    @_rl
    async def get_document(
        request: Request,
        case_id: str,
        doc_id: str,
        user_id: str = Depends(resolve_case_user),
        store: CaseStoreProtocol = Depends(get_case_store),
    ):
        doc = await store.get_document(case_id, doc_id, user_id)
        if doc is None:
            raise _not_found("Document")
        return doc

    @router.get("/{case_id}/documents/{doc_id}/download", response_model=DownloadOut)
    @_rl
    async def download_document(
        request: Request,
        case_id: str,
        doc_id: str,
        user_id: str = Depends(resolve_case_user),
        store: CaseStoreProtocol = Depends(get_case_store),
        s3=Depends(get_case_s3),
    ):
        """Short-lived presigned GET. The filename travels only in the
        Content-Disposition S3 is asked to return, never in the key or logs."""
        doc = await store.get_document(case_id, doc_id, user_id)
        if doc is None:
            raise _not_found("Document")
        if not doc.get("stored"):
            raise HTTPException(status_code=409, detail={"code": "not_downloadable", "status": doc["status"]})
        ttl = _download_ttl()
        content_type = canonical_mime(doc["ext"])
        url = await asyncio.to_thread(s3.presign_get, doc["s3_key"], ttl, doc["filename"], content_type,
                                      doc.get("s3_version_id") or None)
        await store.record_audit(doc["case_id"], user_id, ACTION_DOC_DOWNLOAD, object_id=doc["doc_id"],
                                 request_id=_req_id(request))
        return DownloadOut(url=url, expires_at=datetime.now(timezone.utc) + timedelta(seconds=ttl),
                           filename=doc["filename"], size_bytes=int(doc["size_bytes"]), content_type=content_type)

    @router.delete("/{case_id}/documents/{doc_id}", response_model=DocumentDeleteOut)
    @_rl
    async def delete_document(
        request: Request,
        case_id: str,
        doc_id: str,
        user_id: str = Depends(resolve_case_user),
        store: CaseStoreProtocol = Depends(get_case_store),
    ):
        out = await store.soft_delete_document(case_id, doc_id, user_id, _purge_grace_days())
        if out is None:
            raise _not_found("Document")
        await store.record_audit(out["case_id"], user_id, ACTION_DOC_DELETE, object_id=out["doc_id"],
                                 request_id=_req_id(request))
        return out

    # ---- slice 4: brief -----------------------------------------------------

    @router.post("/{case_id}/brief", response_model=BriefRequestOut, status_code=status.HTTP_202_ACCEPTED)
    @_rl
    async def request_brief(
        request: Request,
        case_id: str,
        user_id: str = Depends(resolve_case_user),
        store: CaseStoreProtocol = Depends(get_case_store),
    ):
        """Queue a brief over the case's ready documents. One at a time per
        case; the worker fills it. Poll ``GET /{case_id}/brief`` or ``/status``."""
        try:
            brief = await store.request_brief(case_id, user_id, max_attempts=_brief_max_attempts())
        except CaseLimitError as e:
            raise HTTPException(status_code=409, detail={"code": e.code})
        if brief is None:
            raise _not_found()
        await store.record_audit(brief["case_id"], user_id, ACTION_BRIEF_REQUEST, object_id=brief["brief_id"],
                                 request_id=_req_id(request))
        return brief

    @router.get("/{case_id}/brief", response_model=BriefOut)
    @_rl
    async def latest_brief(
        request: Request,
        case_id: str,
        user_id: str = Depends(resolve_case_user),
        store: CaseStoreProtocol = Depends(get_case_store),
    ):
        brief = await store.get_brief(case_id, user_id)
        if brief is None:
            raise _not_found("Brief")
        await store.record_view(brief["case_id"], user_id, _req_id(request), _view_window_sec())
        return {**brief, "brief": refresh_days_left(brief["brief"], india_today())}

    @router.get("/{case_id}/briefs", response_model=BriefListOut)
    @_rl
    async def list_briefs(
        request: Request,
        case_id: str,
        limit: int = Query(20, ge=1, le=100),
        user_id: str = Depends(resolve_case_user),
        store: CaseStoreProtocol = Depends(get_case_store),
    ):
        items = await store.list_briefs(case_id, user_id, limit=limit)
        if items is None:
            raise _not_found()
        return BriefListOut(items=items, total=len(items))

    @router.get("/{case_id}/briefs/{brief_id}", response_model=BriefOut)
    @_rl
    async def get_brief(
        request: Request,
        case_id: str,
        brief_id: str,
        user_id: str = Depends(resolve_case_user),
        store: CaseStoreProtocol = Depends(get_case_store),
    ):
        brief = await store.get_brief(case_id, user_id, brief_id=brief_id)
        if brief is None:
            raise _not_found("Brief")
        await store.record_view(brief["case_id"], user_id, _req_id(request), _view_window_sec())
        return {**brief, "brief": refresh_days_left(brief["brief"], india_today())}

    # ---- slice 4: suggestions (approval queue) ------------------------------

    @router.get("/{case_id}/suggestions", response_model=SuggestionListOut)
    @_rl
    async def list_suggestions(
        request: Request,
        case_id: str,
        status_filter: Optional[str] = Query(None, alias="status", max_length=20),
        kind: Optional[str] = Query(None, max_length=40),
        user_id: str = Depends(resolve_case_user),
        store: CaseStoreProtocol = Depends(get_case_store),
    ):
        if status_filter is not None and status_filter not in SUGGESTION_STATUSES:
            raise HTTPException(status_code=422, detail={"code": "bad_status", "allowed": list(SUGGESTION_STATUSES)})
        all_items = await store.list_suggestions(case_id, user_id, status=None, kind=kind)
        if all_items is None:
            raise _not_found()
        counts: dict[str, int] = {}
        for it in all_items:
            counts[it["status"]] = counts.get(it["status"], 0) + 1
        items = [it for it in all_items if status_filter is None or it["status"] == status_filter]
        return SuggestionListOut(items=items, total=len(items), counts=counts)

    async def _decide(request: Request, case_id: str, suggestion_id: str, body: Optional[SuggestionDecisionIn],
                      user_id: str, store: CaseStoreProtocol, *, approve: bool):
        choice = body.choice if body else None
        sg = await store.get_suggestion(case_id, suggestion_id, user_id)
        if sg is None:
            raise _not_found("Suggestion")
        needs_choice = approve and sg["kind"] == KIND_CONFLICT
        if needs_choice and choice is None:
            raise HTTPException(status_code=422, detail={"code": "choice_required", "allowed": list(CHOICES)})
        if choice is not None and not needs_choice:
            raise HTTPException(status_code=422, detail={"code": "choice_not_allowed", "kind": sg["kind"]})
        new_status = SUGGESTION_APPROVED if approve else SUGGESTION_REJECTED
        out = await store.decide_suggestion(case_id, suggestion_id, user_id, status=new_status, decided_by=user_id,
                                            note=body.note if body else None, choice=choice)
        if out is None:
            raise _not_found("Suggestion")
        await store.record_audit(out["case_id"], user_id,
                                 ACTION_SUGGESTION_APPROVE if approve else ACTION_SUGGESTION_REJECT,
                                 object_id=out["suggestion_id"], request_id=_req_id(request))
        return out

    @router.post("/{case_id}/suggestions/{suggestion_id}/approve", response_model=SuggestionOut)
    @_rl
    async def approve_suggestion(
        request: Request,
        case_id: str,
        suggestion_id: str,
        body: Optional[SuggestionDecisionIn] = None,
        user_id: str = Depends(resolve_case_user),
        store: CaseStoreProtocol = Depends(get_case_store),
    ):
        return await _decide(request, case_id, suggestion_id, body, user_id, store, approve=True)

    @router.post("/{case_id}/suggestions/{suggestion_id}/reject", response_model=SuggestionOut)
    @_rl
    async def reject_suggestion(
        request: Request,
        case_id: str,
        suggestion_id: str,
        body: Optional[SuggestionDecisionIn] = None,
        user_id: str = Depends(resolve_case_user),
        store: CaseStoreProtocol = Depends(get_case_store),
    ):
        return await _decide(request, case_id, suggestion_id, body, user_id, store, approve=False)

    @router.post("/{case_id}/suggestions/{suggestion_id}/reopen", response_model=SuggestionOut)
    @_rl
    async def reopen_suggestion(
        request: Request,
        case_id: str,
        suggestion_id: str,
        user_id: str = Depends(resolve_case_user),
        store: CaseStoreProtocol = Depends(get_case_store),
    ):
        """Undo: the suggestion is pending again and its decision is gone."""
        out = await store.decide_suggestion(case_id, suggestion_id, user_id, status=SUGGESTION_PENDING,
                                            decided_by=None)
        if out is None:
            raise _not_found("Suggestion")
        await store.record_audit(out["case_id"], user_id, ACTION_SUGGESTION_REOPEN,
                                 object_id=out["suggestion_id"], request_id=_req_id(request))
        return out

    return router
