"""The client's side of an upload link: ``/pyapi/case-upload``.

The lawyer has us email a link to the client (``POST
/pyapi/cases/{id}/upload-link/send``, ``core/case_email.py``), or makes one
(``.../upload-link``) and passes it on themselves. The client opens our page and
sends documents into that one case. They have no account.

**The code is the whole key.** 32 random bytes, shown to the lawyer once; only
its SHA-256 is stored, so a lost link is replaced, not recovered. The page
address carries it after ``#``, which browsers never send to a server, and the
page passes it here in the ``X-Upload-Code`` header: it must never be put in a
path or a query string, because those are logged.

**What a link can do**: see who asked (the name the lawyer gave), agree to the
consent paragraph, send files, and see the names of files sent through this
same link. It cannot read a document, delete one, or learn anything else about
the case; nothing here returns the case id, title or parties. A wrong code is a
404, an old one a 410.

Files take the same path as the lawyer's own (``core/case_uploads.py``) and are
read automatically. A brief still runs only when the lawyer asks for one.

Mounted by ``core/gateway.py`` when ``CASE_WORKSPACE_ENABLED`` and
``CASE_CLIENT_UPLOAD_ENABLED`` are both on. These routes take no service key: a
public page cannot keep one. They are limited per address and per link.

Logging rule: ids, codes and outcomes only. Never a filename, never the code.
"""
from __future__ import annotations

import hashlib
import re
import secrets
import uuid
from typing import Optional

from fastapi import APIRouter, Depends, Header, HTTPException, Request, Response, status

from config import case_client_consent as consent_text
from core import settings as _settings
from core.case_models import (
    ClientConsentIn, ClientFileOut, ClientUploadOut, ClientUploadPageOut, DocumentPresignIn,
)
from core.case_s3 import get_case_s3
from core.case_sniff import SUPPORTED_TYPES
from core.case_store import (
    ACTION_LINK_CONSENT, ACTION_LINK_OPEN, DOC_EXPIRED, DOC_FAILED, DOC_UPLOADING, LINK_ACTIVE, LINK_EXPIRED,
    CaseLimitError, CaseStoreProtocol, get_case_store,
)
from core.case_uploads import SOURCE_CLIENT, cfg, finish_upload, max_file_bytes, start_upload
from core.logger import get_request_id

PREFIX = "/pyapi/case-upload"
CODE_HEADER = "X-Upload-Code"
_RE_CODE = re.compile(r"^[A-Za-z0-9_-]{43}$")          # secrets.token_urlsafe(32)

# What the lawyer's door calls the same limits (core/case_store.py).
_CLIENT_LIMIT = {"case_doc_cap": "link_file_cap", "case_bytes_cap": "link_bytes_cap", "case_not_active": "link_off"}


def client_upload_enabled() -> bool:
    return bool(getattr(_settings, "CASE_CLIENT_UPLOAD_ENABLED", False))


def link_days() -> int:
    return max(1, cfg("CASE_CLIENT_LINK_DAYS", 14))


def link_max_files() -> int:
    return max(1, cfg("CASE_CLIENT_LINK_MAX_FILES", 100))


def link_max_bytes() -> int:
    return int(cfg("CASE_CLIENT_LINK_MAX_GB", 2, float) * 1024 ** 3)


def new_code() -> str:
    return secrets.token_urlsafe(32)


def hash_code(code: str) -> str:
    return hashlib.sha256(code.encode("ascii")).hexdigest()


def _address_key(request: Request) -> str:
    """Never the gateway's default key: that trusts an ``X-API-Key`` header,
    which anyone calling a public route can invent."""
    return f"upload-ip:{request.client.host if request.client else 'unknown'}"


def _link_key(request: Request) -> str:
    code = request.headers.get(CODE_HEADER, "")
    return f"upload-link:{hash_code(code)[:16]}" if _RE_CODE.match(code) else _address_key(request)


def _refuse(code: str, http: int) -> HTTPException:
    return HTTPException(status_code=http, detail={"code": code})


def _file_out(doc: dict) -> ClientFileOut:
    """What the sender may know: it arrived, it is on its way, or it was
    refused. How reading it went is the lawyer's business."""
    if doc["status"] == DOC_UPLOADING:
        state = "uploading"
    elif doc["status"] == DOC_FAILED and not doc.get("stored"):
        state = "rejected"
    else:
        state = "received"
    return ClientFileOut(file_id=doc["doc_id"], filename=doc["filename"], size_bytes=int(doc["size_bytes"]),
                         status=state, error_code=doc["error_code"] if state == "rejected" else None,
                         sent_at=doc["created_at"])


def _agreed(link: dict) -> bool:
    return bool(link.get("consent_at")) and link.get("consent_version") == consent_text.VERSION


def build_client_upload_router(limiter=None, per_address: str = "300/minute",
                               per_link: str = "120/minute") -> APIRouter:
    router = APIRouter(prefix=PREFIX, tags=["case client upload"])

    def _rl(fn):
        if limiter is None:
            return fn
        return limiter.limit(per_address, key_func=_address_key)(limiter.limit(per_link, key_func=_link_key)(fn))

    async def _link(code: Optional[str], store: CaseStoreProtocol, allow_expired: bool = False) -> dict:
        if not client_upload_enabled() or not code or not _RE_CODE.match(code):
            raise _refuse("link_not_found", 404)
        link = await store.resolve_upload_link(hash_code(code))
        if link is None:
            raise _refuse("link_not_found", 404)
        if link["state"] == LINK_ACTIVE or (allow_expired and link["state"] == LINK_EXPIRED):
            return link
        raise _refuse("link_expired" if link["state"] == LINK_EXPIRED else "link_off", 410)

    def _actor(link: dict) -> str:
        return f"client:{link['link_id']}"

    async def _page(link: dict, store: CaseStoreProtocol) -> ClientUploadPageOut:
        docs = await store.list_link_documents(link["link_id"])
        return ClientUploadPageOut(
            from_name=link["from_name"], expires_at=link["expires_at"],
            consent={"agreed": _agreed(link), "version": consent_text.VERSION, "text": dict(consent_text.TEXT)},
            limits={"max_file_bytes": max_file_bytes(),
                    "files_left": max(0, link["max_files"] - link["files_reserved"]),
                    "bytes_left": max(0, link["max_bytes"] - link["bytes_reserved"]),
                    "extensions": sorted(SUPPORTED_TYPES)},
            files=[_file_out(d) for d in docs if d["status"] != DOC_EXPIRED])

    @router.get("", response_model=ClientUploadPageOut)
    @_rl
    async def open_page(
        request: Request,
        response: Response,
        x_upload_code: Optional[str] = Header(None),
        store: CaseStoreProtocol = Depends(get_case_store),
    ):
        """Everything the client's page shows. Opening it uses nothing up."""
        response.headers["Cache-Control"] = "no-store"
        link = await _link(x_upload_code, store)
        if await store.open_upload_link(link["link_id"]):
            await store.record_audit(link["case_id"], _actor(link), ACTION_LINK_OPEN, object_id=link["link_id"],
                                     request_id=_req_id(request))
        return await _page(link, store)

    @router.post("/consent", response_model=ClientUploadPageOut)
    @_rl
    async def agree(
        request: Request,
        response: Response,
        body: ClientConsentIn,
        x_upload_code: Optional[str] = Header(None),
        store: CaseStoreProtocol = Depends(get_case_store),
    ):
        """The client agreed to the paragraph they were shown. No file is
        accepted before this."""
        response.headers["Cache-Control"] = "no-store"
        link = await _link(x_upload_code, store)
        if body.version != consent_text.VERSION:
            raise _refuse("consent_changed", 409)                  # the page shows an older paragraph: reload it
        if not _agreed(link):
            await store.consent_upload_link(link["link_id"], version=body.version, lang=body.lang)
            await store.record_audit(link["case_id"], _actor(link), ACTION_LINK_CONSENT,
                                     object_id=f"{link['link_id']}:{body.version}:{body.lang}",
                                     request_id=_req_id(request))
            link = await _link(x_upload_code, store)
        return await _page(link, store)

    @router.post("/documents/presign", response_model=ClientUploadOut, status_code=status.HTTP_201_CREATED)
    @_rl
    async def presign(
        request: Request,
        response: Response,
        body: DocumentPresignIn,
        x_upload_code: Optional[str] = Header(None),
        store: CaseStoreProtocol = Depends(get_case_store),
        s3=Depends(get_case_s3),
    ):
        response.headers["Cache-Control"] = "no-store"
        link = await _link(x_upload_code, store)
        if not _agreed(link):
            raise _refuse("consent_required", 403)
        try:
            doc = await start_upload(store, s3, case_id=link["case_id"], owner=link["owner_user_id"], body=body,
                                     actor=_actor(link), request_id=_req_id(request), source=SOURCE_CLIENT,
                                     link_id=link["link_id"])
        except CaseLimitError as e:
            code = _CLIENT_LIMIT.get(e.code, e.code)
            raise _refuse(code, 410 if code == "link_off" else 413)
        if doc is None:
            raise _refuse("link_off", 410)
        return ClientUploadOut(**_file_out(doc).model_dump(), upload=doc["upload"])

    @router.post("/documents/{file_id}/complete", response_model=ClientFileOut)
    @_rl
    async def complete(
        request: Request,
        response: Response,
        file_id: str,
        x_upload_code: Optional[str] = Header(None),
        store: CaseStoreProtocol = Depends(get_case_store),
        s3=Depends(get_case_s3),
    ):
        """A file that was already on its way when the link ran out is still
        taken; a link the lawyer switched off takes nothing."""
        response.headers["Cache-Control"] = "no-store"
        link = await _link(x_upload_code, store, allow_expired=True)
        try:
            did = str(uuid.UUID(file_id))
        except ValueError:
            raise _refuse("file_not_found", 404)
        doc = await store.get_document(link["case_id"], did, link["owner_user_id"])
        if doc is None or doc.get("link_id") != link["link_id"]:
            raise _refuse("file_not_found", 404)
        out = await finish_upload(store, s3, doc, owner=link["owner_user_id"], actor=_actor(link),
                                  request_id=_req_id(request))
        return _file_out(out)

    return router


def _req_id(request: Request) -> str:
    rid = getattr(request.state, "request_id", "") or get_request_id()
    return rid if rid and rid != "-" else ""
