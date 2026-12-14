"""Gateway error handlers keep structured details (case workspace, 14 Dec 2026).

The case routes raise ``HTTPException(detail={"code": ...})``. The gateway
used to stringify that dict into ``message`` under the generic HTTP code, so
a 422 ``mime_mismatch`` reached the frontend as ``validation_error`` with a
Python repr. Now the specific code is ``error`` and the object is ``detail``;
string details keep the old envelope unchanged. Request-validation failures
on /pyapi/cases do not log the request body (case titles, filenames).

Needs the full app environment (imports core.gateway); not in the slim
case-workspace CI list.
"""
from __future__ import annotations

import logging

from fastapi import FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.testclient import TestClient
from pydantic import BaseModel

from core.gateway import http_exception_handler, validation_exception_handler


class _Body(BaseModel):
    filename: str
    size_bytes: int


def _app() -> FastAPI:
    app = FastAPI()
    app.add_exception_handler(HTTPException, http_exception_handler)
    app.add_exception_handler(RequestValidationError, validation_exception_handler)

    @app.middleware("http")
    async def _cache(request: Request, call_next):      # what the gateway's diagnostics middleware sets
        request.state.request_id = "req-1"
        request.state.cached_body = await request.body()
        return await call_next(request)

    @app.post("/pyapi/cases/{cid}/documents/presign")
    def presign(cid: str, body: _Body):
        raise HTTPException(status_code=422, detail={"code": "unsupported_type", "allowed": ["pdf", "docx"]})

    @app.get("/pyapi/cases/{cid}")
    def missing(cid: str):
        raise HTTPException(status_code=404, detail="case not found")

    @app.post("/pyapi/other")
    def other(body: _Body):
        return {"ok": True}

    return app


def test_dict_detail_keeps_its_code_and_object():
    r = TestClient(_app()).post("/pyapi/cases/c1/documents/presign", json={"filename": "a.exe", "size_bytes": 3})
    assert r.status_code == 422
    body = r.json()
    assert body["error"] == "unsupported_type" and body["request_id"] == "req-1"
    assert body["detail"] == {"code": "unsupported_type", "allowed": ["pdf", "docx"]}
    assert "{" not in body["message"]                                  # no stringified dict


def test_string_detail_keeps_the_old_envelope():
    r = TestClient(_app()).get("/pyapi/cases/c1")
    assert r.status_code == 404
    assert r.json() == {"error": "not_found", "message": "case not found", "request_id": "req-1"}


class _Capture(logging.Handler):
    """Message plus the structured fields (the gateway logger's handler is bound
    to the real stderr, so caplog/capfd do not see the fields)."""

    def __init__(self):
        super().__init__(level=logging.DEBUG)
        self.lines: list[str] = []

    def emit(self, record):
        kv = getattr(record, "_extra_kv", {}) or {}
        self.lines.append(record.getMessage() + " " + " ".join(f"{k}={v}" for k, v in kv.items()))


def _post_logged(path: str, payload: dict):
    import core.gateway as gw
    lg = logging.getLogger(gw.log._logger.name)
    cap = _Capture()
    lg.addHandler(cap)
    try:
        r = TestClient(_app()).post(path, json=payload)
    finally:
        lg.removeHandler(cap)
    return r, "\n".join(cap.lines)


def test_case_validation_error_has_a_detail_code_and_never_logs_the_body():
    secret_name = "Mehta-confidential-notice.pdf"
    r, logged = _post_logged("/pyapi/cases/c1/documents/presign", {"filename": secret_name, "size_bytes": "lots"})
    assert r.status_code == 422 and "Request validation failed" in logged
    body = r.json()
    assert body["error"] == "validation_error" and body["detail"]["code"] == "validation_error"
    assert body["detail"]["fields"][0]["loc"] == ["body", "size_bytes"]
    assert secret_name not in logged and secret_name not in r.text


def test_other_routes_keep_body_diagnostics_and_plain_422():
    r, logged = _post_logged("/pyapi/other", {"filename": "visible-marker-7", "size_bytes": "lots"})
    assert r.status_code == 422
    assert r.json()["error"] == "validation_error" and "detail" not in r.json()
    assert "visible-marker-7" in logged                # the capture works, so the case-route check above is real
