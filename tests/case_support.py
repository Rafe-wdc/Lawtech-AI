"""Shared helpers for the case-workspace test suites.

``FakeCaseStore`` mirrors the owner-scoping semantics of ``core.case_store``
and ``FakeCaseS3`` the five S3 operations of ``core.case_s3``, so the route
tests run anywhere (no database, no AWS). The real SQL is covered by
``tests/test_case_store_pg.py`` against Postgres and the real boto3 parameter
construction by ``tests/test_case_s3.py`` with ``botocore.stub``.
"""
from __future__ import annotations

import hashlib
import time
import urllib.parse
import uuid
from collections import Counter
from datetime import datetime, timedelta, timezone
from typing import Optional

from fastapi import FastAPI
from fastapi.testclient import TestClient

from core import settings as _settings
from core.auth import require_user_key
from core.case_client_upload import build_client_upload_router
from core.case_routes import build_case_router
from core.case_s3 import HeadResult, content_disposition, get_case_s3, purge_prefix_ok
from core.case_deadlines import india_today, next_open_deadline
from core.case_store import (
    ATTENTION_DAYS, BRIEF_COLUMNS, CASE_EDITABLE, DOC_COLUMNS, DOC_DEDUPE_TARGETS, DOC_STORED, DOC_UPLOADING,
    JOB_BRIEF, JOB_INGEST, JOB_PURGE, LINK_ATTEMPTS_PER_FILE, LINK_COLUMNS, LINK_EMAIL_GAP_SEC, LINK_EMAILS_PER_CASE,
    LINK_EMAILS_PER_OWNER, SUGGESTION_COLUMNS, CaseLimitError, cnr_pattern, get_case_store, rework_brief,
    with_speaker_names,
)
from core.jwt_auth import mint_hs256

TEST_SECRET = "case-test-secret-not-for-prod"


def mint(user_id: str, secret: str = TEST_SECRET, ttl: int = 600, **extra) -> str:
    now = int(time.time())
    payload = {"userId": user_id, "iat": now, "exp": now + ttl}
    payload.update(extra)
    return mint_hs256(payload, secret)


def auth_headers(user_id: str, **kw) -> dict:
    return {"Authorization": f"Bearer {mint(user_id, **kw)}", "X-API-Key": "test-key"}


class FakeCaseStore:
    """In-memory CaseStoreProtocol with the same owner-scoped behaviour."""

    def __init__(self, clock=None):
        self.cases: dict[str, dict] = {}
        self.documents: dict[str, dict] = {}
        self.jobs: list[dict] = []
        self.audit: list[dict] = []
        self.workers: dict[str, dict] = {}
        self.briefs: dict[str, dict] = {}
        self.suggestions: dict[str, dict] = {}
        self.links: list[dict] = []
        self._clock = clock or time.time
        self._tick = 0

    # the worker calls these on the real store at startup / for health
    def ensure_schema(self) -> None:
        return None

    def schema_version(self) -> int:
        from core.case_store import SCHEMA_VERSION
        return SCHEMA_VERSION

    def _now(self) -> datetime:
        # strictly increasing so ORDER BY created_at is deterministic even with a frozen clock
        self._tick += 1
        return datetime.fromtimestamp(self._clock(), tz=timezone.utc) + timedelta(microseconds=self._tick)

    def _case(self, case_id: str, owner_user_id: str) -> Optional[dict]:
        c = self.cases.get(case_id)
        if not c or c["owner_user_id"] != owner_user_id or c["status"] == "deleted":
            return None
        return c

    # ---- cases ---------------------------------------------------------------

    async def create_case(self, owner_user_id: str, data: dict) -> dict:
        now = self._now()
        case = {
            "case_id": str(uuid.uuid4()), "owner_user_id": owner_user_id,
            **{c: "" for c in CASE_EDITABLE},
            **{k: v for k, v in data.items() if k in CASE_EDITABLE},
            "status": "active", "doc_count": 0, "bytes_total": 0,
            "created_at": now, "updated_at": now,
        }
        self.cases[case["case_id"]] = case
        return dict(case)

    def _list_item(self, c: dict, today) -> dict:
        docs = Counter(d["status"] for d in self._case_docs(c["case_id"]))
        briefs = sorted((b for b in self.briefs.values() if b["case_id"] == c["case_id"]), key=lambda b: b["version"])
        ready = [b for b in briefs if b["status"] == "ready"]
        pend = Counter(s["kind"] for s in self.suggestions.values()
                       if s["case_id"] == c["case_id"] and s["status"] == "pending")
        dl = next_open_deadline((ready[-1]["brief"] or {}).get("deadlines")) if ready else None
        if dl:
            dl["days_left"] = (datetime.fromisoformat(dl["date"]).date() - today).days
        last = briefs[-1] if briefs else None
        out = {**c, "brief": ({k: last[k] for k in ("brief_id", "version", "status", "finished_at")} if last else None),
               "documents_processing": docs["queued"] + docs["processing"], "documents_failed": docs["failed"],
               "missing_documents_pending": pend["missing_document"], "conflicts_pending": pend["conflict"],
               "suggestions_pending": sum(pend.values()), "next_deadline": dl}
        out["needs_attention"] = c["status"] == "active" and bool(
            pend["missing_document"] or pend["conflict"] or docs["failed"]
            or (dl and dl["days_left"] <= ATTENTION_DAYS))
        active = c["status"] == "active"
        out["_views"] = {"active": active, "archived": c["status"] == "archived",
                         "needs_attention": out["needs_attention"],
                         "processing": active and bool(out["documents_processing"]
                                                       or (last and last["status"] in ("queued", "running"))),
                         "brief_ready": active and bool(ready)}
        return out

    async def list_cases(self, owner_user_id: str, limit: int = 50, offset: int = 0, view=None, q=None,
                         matter_type=None, today=None):
        text, cnr = " ".join((q or "").split()).lower(), (cnr_pattern(q) or "").strip("%")
        rows = [self._list_item(c, today or india_today()) for c in self.cases.values()
                if c["owner_user_id"] == owner_user_id and c["status"] != "deleted"
                and (not matter_type or c["matter_type"] == matter_type)
                and (not text or any(text in c[k].lower() for k in ("title", "client_name", "opposite_party",
                                                                    "case_number")) or (cnr and cnr in c["cnr"]))]
        rows.sort(key=lambda c: c["updated_at"], reverse=True)
        counts = {v: sum(r["_views"][v] for r in rows)
                  for v in ("active", "archived", "needs_attention", "processing", "brief_ready")}
        rows = [r for r in rows if view is None or r["_views"][view]]
        return [{k: v for k, v in r.items() if k != "_views"} for r in rows[offset:offset + limit]], len(rows), counts

    async def get_case(self, case_id: str, owner_user_id: str) -> Optional[dict]:
        c = self._case(case_id, owner_user_id)
        return dict(c) if c else None

    async def update_case(self, case_id: str, owner_user_id: str, fields: dict) -> Optional[dict]:
        c = self._case(case_id, owner_user_id)
        if not c:
            return None
        for k, v in fields.items():
            if k in CASE_EDITABLE or (k == "status" and v in ("active", "archived")):
                c[k] = v
        if fields:
            c["updated_at"] = self._now()
        return dict(c)

    # ---- audit ---------------------------------------------------------------

    async def record_audit(self, case_id, user_id, action, object_id=None, request_id=None) -> None:
        self.audit.append({"case_id": case_id, "user_id": user_id, "action": action,
                           "object_id": object_id, "request_id": request_id, "at": self._clock()})

    async def record_view(self, case_id, user_id, request_id, window_sec: int) -> bool:
        now = self._clock()
        for row in self.audit:
            if (row["case_id"] == case_id and row["user_id"] == user_id
                    and row["action"] == "case_view" and row["at"] > now - window_sec):
                return False
        await self.record_audit(case_id, user_id, "case_view", None, request_id)
        return True

    # ---- documents -----------------------------------------------------------

    @staticmethod
    def _doc_out(d: dict) -> dict:
        return {k: d.get(k) for k in DOC_COLUMNS}

    def _doc(self, case_id: str, doc_id: str, owner_user_id: str) -> Optional[dict]:
        d = self.documents.get(doc_id)
        if (not d or d["case_id"] != case_id or d["owner_user_id"] != owner_user_id
                or d["status"] == "deleted"):
            return None
        return d

    def _case_docs(self, case_id: str) -> list[dict]:
        return sorted((d for d in self.documents.values() if d["case_id"] == case_id and d["status"] != "deleted"),
                      key=lambda d: (d["created_at"], d["doc_id"]))

    async def create_document(self, case_id, owner_user_id, doc_id, fields, max_docs, max_bytes):
        c = self._case(case_id, owner_user_id)
        if not c:
            return None
        if c["status"] != "active":
            raise CaseLimitError("case_not_active")
        reserved = [d for d in self.documents.values()
                    if d["case_id"] == case_id and (d["status"] == DOC_UPLOADING or d["stored"])]
        if len(reserved) >= max_docs:
            raise CaseLimitError("case_doc_cap")
        if sum(d["size_bytes"] for d in reserved) + fields["size_bytes"] > max_bytes:
            raise CaseLimitError("case_bytes_cap")
        if fields.get("link_id"):
            link = next((self._link_out(x) for x in self.links if x["link_id"] == fields["link_id"]), None)
            rows = [d for d in self.documents.values() if d.get("link_id") == fields["link_id"]]
            if link is None or link["state"] != "active":
                raise CaseLimitError("link_off")
            if (link["files_reserved"] >= link["max_files"]
                    or len(rows) >= link["max_files"] * LINK_ATTEMPTS_PER_FILE):
                raise CaseLimitError("link_file_cap")
            if link["bytes_reserved"] + fields["size_bytes"] > link["max_bytes"]:
                raise CaseLimitError("link_bytes_cap")
        now = self._now()
        d = {k: None for k in DOC_COLUMNS}
        d.update({
            "doc_id": doc_id, "case_id": case_id, "owner_user_id": owner_user_id,
            "filename": fields["filename"], "ext": fields["ext"],
            "declared_mime": fields.get("declared_mime", "") or "", "sniffed_mime": "",
            "size_bytes": int(fields["size_bytes"]), "client_sha256": fields.get("client_sha256"),
            "s3_key": fields["s3_key"], "source": fields.get("source", "lawyer"), "link_id": fields.get("link_id"),
            "status": DOC_UPLOADING,
            "stored": False, "kind": "", "kind_confidence": 0, "ocr_pages": 0,
            "created_at": now, "updated_at": now,
        })
        self.documents[doc_id] = d
        return self._doc_out(d)

    async def get_document(self, case_id, doc_id, owner_user_id):
        d = self._doc(case_id, doc_id, owner_user_id)
        return self._doc_out(d) if d else None

    async def list_documents(self, case_id, owner_user_id, limit=100, offset=0, status=None):
        if not self._case(case_id, owner_user_id):
            return None
        docs = self._case_docs(case_id)
        counts = dict(Counter(d["status"] for d in docs))
        if status:
            docs = [d for d in docs if d["status"] == status]
        return [self._doc_out(d) for d in docs[offset:offset + limit]], len(docs), counts

    async def find_duplicate(self, case_id, *, etag=None, size=None, sha256=None, exclude_doc_id=None):
        for d in self._case_docs(case_id):
            if d["status"] not in DOC_DEDUPE_TARGETS or d["doc_id"] == exclude_doc_id:
                continue
            if etag and size is not None:
                if d.get("s3_etag") == etag and d["size_bytes"] == size:
                    return d["doc_id"]
            elif sha256 and (d.get("sha256") == sha256 or d.get("client_sha256") == sha256):
                return d["doc_id"]
        return None

    async def finish_complete(self, case_id, doc_id, owner_user_id, *, outcome, sniffed_mime="", sse="",
                              version_id="", etag="", error_code=None, duplicate_of=None,
                              enqueue_job=False, max_attempts=4):
        d = self._doc(case_id, doc_id, owner_user_id)
        if not d:
            return None
        if d["status"] != DOC_UPLOADING:
            return self._doc_out(d)
        d.update(status=outcome, stored=outcome in DOC_STORED, sniffed_mime=sniffed_mime or "",
                 sse=sse or None, s3_version_id=version_id or None, s3_etag=etag or None,
                 error_code=error_code, duplicate_of=duplicate_of, updated_at=self._now())
        if d["stored"]:
            c = self.cases[case_id]
            c["doc_count"] += 1
            c["bytes_total"] += d["size_bytes"]
            c["updated_at"] = self._now()
        if enqueue_job and not any(j["doc_id"] == doc_id and j["type"] == JOB_INGEST
                                   and j["status"] in ("queued", "running") for j in self.jobs):
            self.jobs.append({"job_id": str(uuid.uuid4()), "case_id": case_id, "doc_id": doc_id,
                              "type": JOB_INGEST, "status": "queued", "priority": 100, "attempts": 0,
                              "max_attempts": max_attempts, "run_after": self._now()})
        return self._doc_out(d)

    # ---- recordings -----------------------------------------------------------

    async def requeue_document(self, case_id, doc_id, owner_user_id, *, max_attempts):
        d = self._doc(case_id, doc_id, owner_user_id)
        if not d:
            return None
        if d["stored"] and d["status"] in ("unsupported", "failed") and self.cases[case_id]["status"] == "active":
            d.update(status="queued", error_code=None, error_detail=None, updated_at=self._now())
            self.jobs.append({"job_id": str(uuid.uuid4()), "case_id": case_id, "doc_id": doc_id,
                              "type": JOB_INGEST, "status": "queued", "priority": 100, "attempts": 0,
                              "max_attempts": max_attempts, "run_after": self._now()})
        return self._doc_out(d)

    async def name_speakers(self, case_id, doc_id, owner_user_id, names):
        d = self._doc(case_id, doc_id, owner_user_id)
        if not d or not d.get("recording"):
            return None
        d.update(recording=with_speaker_names(d["recording"], names), updated_at=self._now())
        return self._doc_out(d)

    async def speaker_names(self, case_id, owner_user_id):
        if not self._case(case_id, owner_user_id):
            return []
        return sorted({s["name"] for d in self._case_docs(case_id) for s in (d.get("recording") or {}).get("speakers") or []
                       if s.get("name")})

    # ---- client upload link ---------------------------------------------------

    def _end_links(self, case_id) -> None:
        for x in self.links:
            if x["case_id"] == case_id and x["revoked_at"] is None:
                x["revoked_at"] = self._now()

    def _link_out(self, x: dict) -> dict:
        rows = [d for d in self.documents.values() if d.get("link_id") == x["link_id"]]
        got = [d for d in rows if d["stored"] and d["status"] != "deleted"]
        held = [d for d in rows if d["stored"] or d["status"] == DOC_UPLOADING]
        state = ("off" if x["revoked_at"] is not None or self.cases[x["case_id"]]["status"] != "active"
                 else "expired" if x["expires_at"] <= self._now() else "active")
        return {**{k: x.get(k) for k in LINK_COLUMNS}, "state": state,
                "files_received": len(got), "bytes_received": sum(d["size_bytes"] for d in got),
                "last_received_at": max((d["created_at"] for d in got), default=None),
                "files_reserved": len(held), "bytes_reserved": sum(d["size_bytes"] for d in held)}

    async def create_upload_link(self, case_id, owner_user_id, *, token_hash, from_name, days, max_files, max_bytes,
                                 send_to=""):
        c = self._case(case_id, owner_user_id)
        if not c:
            return None
        if c["status"] != "active":
            raise CaseLimitError("case_not_active")
        if send_to:
            emailed = [x for x in self.links if x["owner_user_id"] == owner_user_id and x["sent_to"]
                       and x["created_at"] > self._now() - timedelta(days=1)]
            mine = [x for x in emailed if x["case_id"] == case_id]
            if any(x["sent_to"] == send_to and not x["send_error"] and x["revoked_at"] is None
                   and x["created_at"] > self._now() - timedelta(seconds=LINK_EMAIL_GAP_SEC) for x in mine):
                raise CaseLimitError("just_sent")
            if len(mine) >= LINK_EMAILS_PER_CASE or len(emailed) >= LINK_EMAILS_PER_OWNER:
                raise CaseLimitError("email_limit")
        self._end_links(case_id)
        now = self._now()
        agreed = max((x for x in self.links if x["case_id"] == case_id and x["consent_at"]
                      and x["consent_at"] >= x["created_at"]
                      and (x["sent_to"] == send_to or not x["sent_to"] or not send_to)),
                     key=lambda x: x["consent_at"], default={})
        self.links.append({"link_id": str(uuid.uuid4()), "case_id": case_id, "owner_user_id": owner_user_id,
                           "token_hash": token_hash, "from_name": from_name, "max_files": max_files,
                           "max_bytes": max_bytes, "created_at": now, "expires_at": now + timedelta(days=days),
                           "revoked_at": None, "first_opened_at": None, "consent_at": agreed.get("consent_at"),
                           "consent_version": agreed.get("consent_version"), "consent_lang": agreed.get("consent_lang"),
                           "sent_to": send_to, "sent_at": None, "send_error": None})
        return self._link_out(self.links[-1])

    async def mark_link_sent(self, link_id, *, error=None):
        x = self._link(link_id)
        x.update(sent_at=None if error else self._now(), send_error=error)
        return self._link_out(x)

    async def get_upload_link(self, case_id, owner_user_id):
        mine = [x for x in self.links if x["case_id"] == case_id] if self._case(case_id, owner_user_id) else []
        return self._link_out(mine[-1]) if mine else None

    async def close_upload_link(self, case_id, owner_user_id):
        if self._case(case_id, owner_user_id):
            self._end_links(case_id)
        return await self.get_upload_link(case_id, owner_user_id)

    async def resolve_upload_link(self, token_hash):
        x = next((x for x in self.links if x["token_hash"] == token_hash), None)
        return self._link_out(x) if x and self.cases[x["case_id"]]["status"] != "deleted" else None

    def _link(self, link_id) -> dict:
        return next(x for x in self.links if x["link_id"] == link_id)

    async def open_upload_link(self, link_id):
        x = self._link(link_id)
        first = x["first_opened_at"] is None
        x["first_opened_at"] = x["first_opened_at"] or self._now()
        return first

    async def consent_upload_link(self, link_id, *, version, lang):
        self._link(link_id).update(consent_at=self._now(), consent_version=version, consent_lang=lang)

    async def list_link_documents(self, link_id):
        return [self._doc_out(d) for d in self._case_docs(self._link(link_id)["case_id"])
                if d.get("link_id") == link_id]

    async def soft_delete_document(self, case_id, doc_id, owner_user_id, purge_after_days):
        d = self._doc(case_id, doc_id, owner_user_id)
        if not d:
            return None
        prev = d["status"]
        d["status"] = "deleted"
        d["deleted_at"] = d["updated_at"] = self._now()
        cancelled = 0
        for j in self.jobs:
            if j["doc_id"] == doc_id and j["status"] == "queued" and j["type"] != JOB_PURGE:
                j["status"] = "cancelled"
                cancelled += 1
        if d["stored"]:
            c = self.cases[case_id]
            c["doc_count"] = max(0, c["doc_count"] - 1)
            c["bytes_total"] = max(0, c["bytes_total"] - d["size_bytes"])
        self.jobs.append({"job_id": str(uuid.uuid4()), "case_id": case_id, "doc_id": doc_id, "type": JOB_PURGE,
                          "status": "queued", "priority": 200, "attempts": 0, "max_attempts": 4,
                          "run_after": self._now() + timedelta(days=purge_after_days)})
        return {"doc_id": doc_id, "case_id": case_id, "status": "deleted", "prev_status": prev,
                "jobs_cancelled": cancelled}

    async def soft_delete_case(self, case_id, owner_user_id, purge_after_days):
        c = self._case(case_id, owner_user_id)
        if not c:
            return None
        docs = 0
        for d in self.documents.values():
            if d["case_id"] == case_id and d["status"] != "deleted":
                d["status"] = "deleted"
                d["deleted_at"] = self._now()
                docs += 1
        cancelled = 0
        for j in self.jobs:
            if j["case_id"] == case_id and j["status"] == "queued" and j["type"] != JOB_PURGE:
                j["status"] = "cancelled"
                cancelled += 1
        c["status"] = "deleted"
        c["deleted_at"] = c["updated_at"] = self._now()
        self._end_links(case_id)
        self.jobs.append({"job_id": str(uuid.uuid4()), "case_id": case_id, "doc_id": None, "type": JOB_PURGE,
                          "status": "queued", "priority": 200, "attempts": 0, "max_attempts": 4,
                          "run_after": self._now() + timedelta(days=purge_after_days)})
        return {"case_id": case_id, "status": "deleted", "documents": docs, "jobs_cancelled": cancelled}

    async def case_status(self, case_id, owner_user_id):
        c = self._case(case_id, owner_user_id)
        if not c:
            return None
        counts = dict(Counter(d["status"] for d in self._case_docs(case_id)))
        briefs = sorted((b for b in self.briefs.values() if b["case_id"] == case_id), key=lambda b: b["version"])
        latest = briefs[-1] if briefs else None
        return {"case_id": case_id, "status": c["status"], "doc_count": c["doc_count"],
                "bytes_total": c["bytes_total"], "updated_at": c["updated_at"], "documents": counts,
                "pending": sum(counts.get(s, 0) for s in ("uploading", "queued", "processing")),
                "brief": ({"brief_id": latest["brief_id"], "version": latest["version"], "status": latest["status"],
                           "finished_at": latest["finished_at"], "error_code": latest["error_code"]}
                          if latest else None),
                "suggestions_pending": sum(1 for s in self.suggestions.values()
                                           if s["case_id"] == case_id and s["status"] == "pending")}

    def jobs_for(self, doc_id=None, case_id=None, type=None) -> list[dict]:
        return [j for j in self.jobs
                if (doc_id is None or j["doc_id"] == doc_id)
                and (case_id is None or j["case_id"] == case_id)
                and (type is None or j["type"] == type)]

    # ---- slice 3: queue, worker-side transitions, housekeeping, workers, purge

    def _job(self, job_id):
        return next((j for j in self.jobs if j["job_id"] == job_id), None)

    def _runnable(self, j, now):
        return ((j["status"] == "queued" and j["run_after"] <= now)
                or (j["status"] == "running" and j.get("lock_expires_at") and j["lock_expires_at"] < now))

    def claim_job_sync(self, worker_id, lock_ttl_s, types=None):
        now = self._now()
        cands = [j for j in self.jobs if self._runnable(j, now) and (not types or j["type"] in types)]
        if not cands:
            return None
        j = min(cands, key=lambda j: (j["priority"], j["run_after"]))
        j.setdefault("history", [])
        if j["status"] == "running":                                   # reclaim of a dead worker's job
            j["history"].append({"attempt": j["attempts"], "worker": j.get("locked_by"),
                                 "outcome": "lost", "error_code": "worker_lost"})
        j.update(status="running", locked_by=worker_id, locked_at=now,
                 lock_expires_at=now + timedelta(seconds=lock_ttl_s), attempts=j["attempts"] + 1, updated_at=now)
        for k in ("last_error_code", "last_error", "finished_at"):
            j.setdefault(k, None)
        return dict(j)

    def heartbeat_job_sync(self, job_id, worker_id, lock_ttl_s):
        j = self._job(job_id)
        if not j or j["status"] != "running" or j.get("locked_by") != worker_id:
            return False
        j["lock_expires_at"] = self._now() + timedelta(seconds=lock_ttl_s)
        return True

    def finish_job_sync(self, job_id, worker_id, outcome, *, error_code=None, error=None,
                        retry_in_s=None, started_at=None):
        j = self._job(job_id)
        if not j or j["status"] != "running" or j.get("locked_by") != worker_id:
            return False
        status = {"done": "done", "failed": "failed", "retry": "queued",
                  "cancelled": "cancelled", "release": "queued"}[outcome]
        now = self._now()
        j.setdefault("history", []).append({"attempt": j["attempts"], "worker": worker_id,
                                            "outcome": outcome, "error_code": error_code})
        if outcome == "release":
            j["attempts"] = max(0, j["attempts"] - 1)
        j.update(status=status, locked_by=None, locked_at=None, lock_expires_at=None,
                 last_error_code=error_code, last_error=(error or "")[:200] or None, updated_at=now,
                 finished_at=now if status in ("done", "failed", "cancelled") else None)
        if status == "queued":
            j["run_after"] = now + timedelta(seconds=retry_in_s or 0)
        return True

    def get_job_sync(self, job_id):
        j = self._job(job_id)
        return dict(j) if j else None

    def get_document_for_job_sync(self, doc_id, case_id):
        d = self.documents.get(doc_id)
        return self._doc_out(d) if d and d["case_id"] == case_id else None

    def mark_processing_sync(self, doc_id, case_id):
        d = self.documents.get(doc_id)
        if not d or d["case_id"] != case_id or d["status"] not in ("queued", "processing"):
            return False
        d["status"], d["updated_at"] = "processing", self._now()
        return True

    def find_ready_by_sha256_sync(self, case_id, sha256, exclude_doc_id):
        for d in self._case_docs(case_id):
            if d["status"] == "ready" and d.get("sha256") == sha256 and d["doc_id"] != exclude_doc_id:
                return d["doc_id"]
        return None

    def finish_document_sync(self, doc_id, case_id, *, status, sha256=None, error_code=None, error_detail=None,
                             duplicate_of=None, page_count=None, chars_total=None, ocr_pages=0, extractor=None,
                             text_key=None, meta_key=None, kind="", kind_confidence=0.0, recording=None):
        d = self.documents.get(doc_id)
        if not d or d["case_id"] != case_id or d["status"] != "processing":
            return None
        now = self._now()
        d.update(status=status, sha256=sha256 or d.get("sha256"), error_code=error_code,
                 error_detail=(error_detail or "")[:200] or None, duplicate_of=duplicate_of,
                 page_count=page_count, chars_total=chars_total, ocr_pages=int(ocr_pages or 0),
                 extractor=extractor, text_key=text_key, meta_key=meta_key, kind=kind or "",
                 kind_confidence=float(kind_confidence or 0), recording=recording, updated_at=now)
        if status == "ready":
            d["ready_at"] = now
        return self._doc_out(d)

    def expire_stale_uploads_sync(self, older_than_hours):
        cutoff = self._now() - timedelta(hours=older_than_hours)
        out = []
        for d in self.documents.values():
            if d["status"] == "uploading" and d["created_at"] < cutoff:
                d["status"], d["updated_at"] = "expired", self._now()
                out.append({"doc_id": d["doc_id"], "case_id": d["case_id"], "s3_key": d["s3_key"]})
                self.audit.append({"case_id": d["case_id"], "user_id": "system", "action": "doc_expire",
                                   "object_id": d["doc_id"], "request_id": None, "at": self._clock()})
        return out

    def worker_heartbeat_sync(self, worker_id, started_at, current_job_id=None, done_delta=0, failed_delta=0):
        w = self.workers.setdefault(worker_id, {"worker_id": worker_id, "started_at": started_at,
                                                "jobs_done": 0, "jobs_failed": 0, "stopped_at": None})
        w.update(last_seen_at=self._now(), current_job_id=current_job_id, stopped_at=None)
        w["jobs_done"] += int(done_delta)
        w["jobs_failed"] += int(failed_delta)

    def worker_stopped_sync(self, worker_id):
        w = self.workers.get(worker_id)
        if w:
            w["stopped_at"], w["current_job_id"] = self._now(), None

    def prune_workers_sync(self, older_than_days=7):
        cutoff = self._now() - timedelta(days=older_than_days)
        gone = [k for k, w in self.workers.items() if w["last_seen_at"] < cutoff]
        for k in gone:
            del self.workers[k]
        return len(gone)

    def queue_summary_sync(self, stale_after_s=180):
        now = self._now()
        active = [w for w in self.workers.values() if w["stopped_at"] is None]
        live = [w for w in active if w["last_seen_at"] > now - timedelta(seconds=stale_after_s)]
        queued = [j for j in self.jobs if j["status"] == "queued"]
        runnable = [j for j in queued if j["run_after"] <= now]
        return {
            "workers_live": len(live),
            "last_seen_age_s": round((now - max(w["last_seen_at"] for w in active)).total_seconds(), 1) if active else None,
            "queued": len(runnable), "scheduled": len(queued) - len(runnable),
            "running": sum(1 for j in self.jobs if j["status"] == "running"),
            "oldest_queued_s": round((now - min(j["run_after"] for j in runnable)).total_seconds(), 1) if runnable else None,
        }

    def purge_target_sync(self, case_id, doc_id):
        if doc_id:
            d = self.documents.get(doc_id)
            if not d or d["case_id"] != case_id or d["status"] != "deleted":
                return None
            return {"case_id": case_id, "doc_id": doc_id, "s3_key": d["s3_key"], "purged_at": d.get("purged_at")}
        c = self.cases.get(case_id)
        if not c or c["status"] != "deleted":
            return None
        return {"case_id": case_id, "doc_id": None, "s3_key": None, "purged_at": c.get("purged_at")}

    def purge_document_row_sync(self, doc_id, case_id, versions_deleted=0):
        d = self.documents.get(doc_id)
        if not d or d["case_id"] != case_id or d["status"] != "deleted":
            return False
        d["filename"], d["recording"], d["purged_at"] = "", None, self._now()
        self.audit.append({"case_id": case_id, "user_id": "system", "action": "doc_purge",
                           "object_id": f"{doc_id}:{versions_deleted}", "request_id": None, "at": self._clock()})
        return True

    def purge_case_rows_sync(self, case_id, versions_deleted=0):
        c = self.cases.get(case_id)
        if not c or c["status"] != "deleted":
            return {"case": 0, "documents": 0, "briefs": 0, "suggestions": 0}
        for k in ("title", "client_name", "opposite_party", "case_number", "cnr", "objective"):
            c[k] = ""
        c["purged_at"] = self._now()
        n = 0
        for d in self.documents.values():
            if d["case_id"] == case_id and d["status"] == "deleted":
                d["filename"], d["recording"], d["purged_at"] = "", None, self._now()
                n += 1
        nb = ns = 0
        for b in self.briefs.values():
            if b["case_id"] == case_id and not b.get("purged_at"):
                b.update(brief=None, checks=[], inputs={}, meta={}, error_detail=None, purged_at=self._now())
                nb += 1
        for sg in self.suggestions.values():
            if sg["case_id"] == case_id and not sg.get("purged_at"):
                sg.update(payload={}, decision_note=None, purged_at=self._now())
                ns += 1
        self.audit.append({"case_id": case_id, "user_id": "system", "action": "case_purge",
                           "object_id": f"{case_id}:{versions_deleted}", "request_id": None, "at": self._clock()})
        return {"case": 1, "documents": n, "briefs": nb, "suggestions": ns}

    # ---- slice 4: briefs + suggestions ----------------------------------------

    def _brief_out(self, b: dict, with_body: bool = True) -> dict:
        out = {k: b.get(k) for k in BRIEF_COLUMNS}
        if not with_body:
            out["brief"] = None
        return out

    async def request_brief(self, case_id, owner_user_id, *, max_attempts):
        c = self._case(case_id, owner_user_id)
        if not c:
            return None
        if c["status"] != "active":
            raise CaseLimitError("case_not_active")
        docs = self._case_docs(case_id)
        ready = [d for d in docs if d["status"] == "ready" and d.get("text_key")]
        if not ready:
            raise CaseLimitError("no_ready_documents")
        if any(b["case_id"] == case_id and b["status"] in ("queued", "running") for b in self.briefs.values()) \
                or any(j["case_id"] == case_id and j["type"] == JOB_BRIEF and j["status"] in ("queued", "running")
                       for j in self.jobs):
            raise CaseLimitError("brief_in_progress")
        version = max([b["version"] for b in self.briefs.values() if b["case_id"] == case_id] or [0]) + 1
        now = self._now()
        bid, jid = str(uuid.uuid4()), str(uuid.uuid4())
        self.jobs.append({"job_id": jid, "case_id": case_id, "doc_id": None, "type": JOB_BRIEF, "status": "queued",
                          "priority": 50, "attempts": 0, "max_attempts": max_attempts, "run_after": now})
        b = {k: None for k in BRIEF_COLUMNS}
        b.update(brief_id=bid, case_id=case_id, owner_user_id=owner_user_id, version=version, status="queued",
                 job_id=jid, requested_by=owner_user_id,
                 inputs={"documents": [{"doc_id": d["doc_id"], "status": d["status"]} for d in docs],
                         "ready": len(ready)},
                 checks=[], meta={}, created_at=now, updated_at=now)
        self.briefs[bid] = b
        return self._brief_out(b)

    async def get_brief(self, case_id, owner_user_id, brief_id=None):
        if not self._case(case_id, owner_user_id):
            return None
        if brief_id is None:
            bs = sorted((b for b in self.briefs.values() if b["case_id"] == case_id), key=lambda b: b["version"])
            return self._brief_out(bs[-1]) if bs else None
        b = self.briefs.get(brief_id)
        return self._brief_out(b) if b and b["case_id"] == case_id else None

    async def list_briefs(self, case_id, owner_user_id, limit=20):
        if not self._case(case_id, owner_user_id):
            return None
        bs = sorted((b for b in self.briefs.values() if b["case_id"] == case_id), key=lambda b: -b["version"])
        return [self._brief_out(b, with_body=False) for b in bs[:limit]]

    def brief_for_job_sync(self, job_id):
        return next((b["brief_id"] for b in self.briefs.values() if b["job_id"] == job_id), None)

    def brief_inputs_sync(self, case_id, brief_id):
        b = self.briefs.get(brief_id)
        c = self.cases.get(case_id)
        if not b or b["case_id"] != case_id or not c:
            return None
        return {"case": dict(c), "documents": [self._doc_out(d) for d in self._case_docs(case_id)]}

    def mark_brief_running_sync(self, brief_id, case_id, job_id=None):
        b = self.briefs.get(brief_id)
        if not b or b["case_id"] != case_id or b["status"] not in ("queued", "running"):
            return False
        now = self._now()
        b.update(status="running", started_at=b.get("started_at") or now, job_id=job_id or b["job_id"], updated_at=now)
        return True

    def finish_brief_sync(self, brief_id, case_id, *, status, brief=None, checks=None, meta=None,
                          error_code=None, error_detail=None):
        b = self.briefs.get(brief_id)
        if status not in ("ready", "failed") or not b or b["case_id"] != case_id \
                or b["status"] not in ("queued", "running"):
            return False
        meta = dict(meta or {})
        now = self._now()
        b.update(status=status, brief=brief, checks=list(checks or []), meta=meta,
                 playbook_id=meta.get("playbook_id") or b.get("playbook_id"),
                 model_requested=meta.get("model_requested") or b.get("model_requested"),
                 model_version=meta.get("model_version") or b.get("model_version"),
                 error_code=error_code, error_detail=(error_detail or "")[:200] or None,
                 finished_at=now, updated_at=now)
        return True

    def upsert_suggestions_sync(self, case_id, brief_id, suggestions):
        new = 0
        for sg in suggestions:
            existing = next((s for s in self.suggestions.values()
                             if s["case_id"] == case_id and s["key"] == sg["key"]), None)
            now = self._now()
            if existing:
                existing.update(payload=dict(sg.get("payload") or {}), brief_id=brief_id,
                                involves_filing_or_deadline=bool(sg.get("involves_filing_or_deadline")),
                                status="pending" if existing["status"] == "closed" else existing["status"],
                                updated_at=now)
                continue
            sid = str(uuid.uuid4())
            row = {k: None for k in SUGGESTION_COLUMNS}
            row.update(suggestion_id=sid, case_id=case_id, brief_id=brief_id, kind=sg["kind"], key=sg["key"],
                       payload=dict(sg.get("payload") or {}),
                       involves_filing_or_deadline=bool(sg.get("involves_filing_or_deadline")),
                       status="pending", created_at=now, updated_at=now)
            self.suggestions[sid] = row
            new += 1
        for s in self.suggestions.values():
            if s["case_id"] == case_id and s["status"] == "pending" and s["brief_id"] != brief_id:
                s.update(status="closed", updated_at=self._now())
        return new

    def conflict_choices_sync(self, case_id):
        return {s["key"]: s["choice"] for s in self.suggestions.values()
                if s["case_id"] == case_id and s["kind"] == "conflict" and s["status"] == "approved" and s["choice"]}

    async def list_suggestions(self, case_id, owner_user_id, status=None, kind=None):
        if not self._case(case_id, owner_user_id):
            return None
        rows = [s for s in self.suggestions.values() if s["case_id"] == case_id
                and (status is None or s["status"] == status) and (kind is None or s["kind"] == kind)]
        return [dict(s) for s in sorted(rows, key=lambda s: (s["created_at"], s["suggestion_id"]))]

    async def get_suggestion(self, case_id, suggestion_id, owner_user_id):
        if not self._case(case_id, owner_user_id):
            return None
        s = self.suggestions.get(suggestion_id)
        return dict(s) if s and s["case_id"] == case_id else None

    async def decide_suggestion(self, case_id, suggestion_id, owner_user_id, *, status, decided_by, decided_role=None,
                                note=None, choice=None):
        if status not in ("approved", "rejected", "pending") or not self._case(case_id, owner_user_id):
            return None
        s = self.suggestions.get(suggestion_id)
        if not s or s["case_id"] != case_id:
            return None
        now = self._now()
        s.update(status=status, decided_by=decided_by, decided_role=decided_role,
                 decided_at=None if status == "pending" else now,
                 decision_note=(note or "")[:500] or None, choice=choice if s["kind"] == "conflict" else None,
                 updated_at=now)
        if s["kind"] == "conflict":
            ready = sorted((b for b in self.briefs.values() if b["case_id"] == case_id and b["status"] == "ready"),
                           key=lambda b: b["version"])
            if ready:
                ready[-1]["brief"] = rework_brief(ready[-1]["brief"], ready[-1]["meta"],
                                                  self.conflict_choices_sync(case_id))
        return dict(s)

    def case_document_keys_sync(self, case_id):
        return [d["s3_key"] for d in self.documents.values() if d["case_id"] == case_id]


class FakeCaseS3:
    """In-memory stand-in for ``core.case_s3.CaseS3`` with the same methods,
    including a version history so purge tests can prove every version is
    gone. Tests play the browser with ``put_object`` (optionally without SSE,
    optionally with a forced ETag)."""

    def __init__(self, bucket: str = "lawttorney-cases-test", sse: str = "AES256"):
        self.bucket = bucket
        self.sse = sse
        self.objects: dict[str, dict] = {}            # latest live version per key
        self.versions: dict[str, list[dict]] = {}     # every version ever written, oldest first
        self.deleted: list[tuple[str, Optional[str]]] = []
        self.presigned_puts: list[tuple[str, str, int]] = []
        self.presigned_gets: list[tuple[str, str]] = []
        self._versions = 0

    def _next_vid(self) -> str:
        self._versions += 1
        return f"v{self._versions}"

    def presign_put(self, key: str, content_type: str, expires_s: int) -> dict:
        self.presigned_puts.append((key, content_type, expires_s))
        return {"url": f"https://{self.bucket}.s3.test.local/{key}?X-Amz-Expires={expires_s}&X-Amz-Signature=fake",
                "method": "PUT", "headers": {"Content-Type": content_type},
                "expires_at": datetime.now(timezone.utc) + timedelta(seconds=expires_s)}

    def put_object(self, key: str, data: bytes, content_type: str = "application/octet-stream",
                   sse: Optional[str] = "AES256", etag: Optional[str] = None) -> str:
        """``etag`` may be forced so tests can stage an ETag collision (same
        ETag and size, different bytes), which real S3 cannot rule out."""
        obj = {"key": key, "data": bytes(data), "content_type": content_type, "sse": sse or "",
               "etag": etag or hashlib.md5(bytes(data)).hexdigest(), "version_id": self._next_vid(),
               "is_delete_marker": False}
        self.objects[key] = obj
        self.versions.setdefault(key, []).append(obj)
        return obj["version_id"]

    def head(self, key: str) -> HeadResult:
        o = self.objects.get(key)
        if not o:
            return HeadResult(False)
        return HeadResult(True, len(o["data"]), o["sse"], o["etag"], o["version_id"], o["content_type"])

    def _version(self, key: str, version_id: Optional[str]) -> dict:
        if version_id:
            for v in self.versions.get(key, []):
                if v["version_id"] == version_id and not v["is_delete_marker"]:
                    return v
            raise _no_such_key()
        o = self.objects.get(key)
        if not o:
            raise _no_such_key()
        return o

    def read_range(self, key: str, start: int, end: int, version_id: Optional[str] = None) -> bytes:
        return self._version(key, version_id)["data"][start:end + 1]

    def get_bytes(self, key: str, version_id: Optional[str] = None) -> bytes:
        return bytes(self._version(key, version_id)["data"])

    def download_to_file(self, key: str, path: str, version_id: Optional[str] = None,
                         chunk_size: int = 1 << 20) -> tuple[int, str]:
        data = self.get_bytes(key, version_id)
        with open(path, "wb") as f:
            f.write(data)
        return len(data), hashlib.sha256(data).hexdigest()

    def presign_get(self, key: str, expires_s: int, filename: str, content_type: str = "",
                    version_id: Optional[str] = None) -> str:
        self.presigned_gets.append((key, filename))
        q = {"response-content-disposition": content_disposition(filename), "X-Amz-Expires": str(expires_s),
             "X-Amz-Signature": "fake"}
        if content_type:
            q["response-content-type"] = content_type
        if version_id:
            q["versionId"] = version_id
        return f"https://{self.bucket}.s3.test.local/{key}?{urllib.parse.urlencode(q)}"

    def delete(self, key: str, version_id: Optional[str] = None) -> None:
        self.deleted.append((key, version_id))
        if version_id:
            vs = [v for v in self.versions.get(key, []) if v["version_id"] != version_id]
            self.versions[key] = vs
            cur = self.objects.get(key)
            if cur and cur["version_id"] == version_id:
                self.objects.pop(key, None)
                if vs and not vs[-1]["is_delete_marker"]:
                    self.objects[key] = vs[-1]
        else:                                                          # versioned bucket: a delete marker
            self.versions.setdefault(key, []).append(
                {"key": key, "data": b"", "version_id": self._next_vid(), "is_delete_marker": True})
            self.objects.pop(key, None)

    def put_bytes(self, key: str, data: bytes, content_type: str) -> str:
        return self.put_object(key, data, content_type, self.sse)

    def list_versions(self, prefix: str) -> list[dict]:
        return [{"key": v["key"], "version_id": v["version_id"], "is_delete_marker": v["is_delete_marker"]}
                for k, vs in self.versions.items() if k.startswith(prefix) for v in vs]

    def delete_all_versions(self, prefix: str) -> int:
        if not purge_prefix_ok(prefix):
            raise ValueError("refusing to purge outside a case prefix")
        n = 0
        for k in [k for k in self.versions if k.startswith(prefix)]:
            n += len(self.versions.pop(k))
            self.objects.pop(k, None)
            self.deleted.append((k, "*"))
        return n

    def live_keys(self, prefix: str = "") -> list[str]:
        return sorted(k for k in self.objects if k.startswith(prefix))


def _no_such_key():
    from botocore.exceptions import ClientError
    return ClientError({"Error": {"Code": "NoSuchKey", "Message": "The specified key does not exist."},
                        "ResponseMetadata": {"HTTPStatusCode": 404}}, "GetObject")


# ---- fixtures for the extraction and worker suites ----------------------------

def make_pdf(pages: list[str]) -> bytes:
    """A born-digital PDF with one text page per entry ("" makes an empty page)."""
    import fitz
    doc = fitz.open()
    for text in pages:
        page = doc.new_page()
        if text:
            page.insert_text((72, 72), text, fontsize=11)
    data = doc.tobytes()
    doc.close()
    return data


def make_docx(paragraphs: list[str]) -> bytes:
    import io
    import docx
    d = docx.Document()
    for p in paragraphs:
        d.add_paragraph(p)
    buf = io.BytesIO()
    d.save(buf)
    return buf.getvalue()


def make_xlsx(sheets: dict[str, list[list]]) -> bytes:
    import io
    from openpyxl import Workbook
    wb = Workbook()
    wb.remove(wb.active)
    for name, rows in sheets.items():
        ws = wb.create_sheet(name)
        for row in rows:
            ws.append(row)
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def hanging_extract(path: str, ext: str, doc_id: str) -> dict:
    """Extraction entry for timeout / abort tests: never returns in time."""
    import time as _t
    _t.sleep(120)
    return {"lines": [], "extractor": "hang", "page_count": None, "ocr_pages": 0, "chars_total": 0}


def failing_extract(path: str, ext: str, doc_id: str) -> dict:
    raise RuntimeError("extractor exploded")


def slow_extract(path: str, ext: str, doc_id: str) -> dict:
    """About three seconds, then a valid one-line result (lost-lock test)."""
    import time as _t
    _t.sleep(3)
    return {"lines": [{"unit": "page", "page": 1, "index": 0, "text": "slow", "source": "layer",
                       "confidence": None, "chars": 4, "heading": None}],
            "extractor": "pdf_text", "page_count": 1, "ocr_pages": 0, "chars_total": 4}


def enable_feature(monkeypatch, secret: str = TEST_SECRET, enabled: bool = True) -> None:
    monkeypatch.setattr(_settings, "CASE_WORKSPACE_ENABLED", enabled, raising=False)
    monkeypatch.setattr(_settings, "CASE_AUTH_MODE", "jwt", raising=False)
    monkeypatch.setattr(_settings, "CASE_JWT_SECRET", secret, raising=False)
    monkeypatch.setattr(_settings, "CASE_JWT_CLAIM", "userId", raising=False)
    monkeypatch.setattr(_settings, "CASE_JWT_LEEWAY_S", 30, raising=False)
    monkeypatch.setattr(_settings, "CASE_AUDIT_VIEW_WINDOW_SEC", 900, raising=False)
    monkeypatch.setattr(_settings, "CASE_S3_SSE", "AES256", raising=False)
    monkeypatch.setattr(_settings, "CASE_MAX_FILE_MB", 1024, raising=False)
    monkeypatch.setattr(_settings, "CASE_MAX_DOCS_PER_CASE", 500, raising=False)
    monkeypatch.setattr(_settings, "CASE_MAX_BYTES_PER_CASE_GB", 5, raising=False)
    monkeypatch.setattr(_settings, "CASE_PRESIGN_TTL_SEC", 900, raising=False)
    monkeypatch.setattr(_settings, "CASE_DOWNLOAD_TTL_SEC", 300, raising=False)
    monkeypatch.setattr(_settings, "CASE_PURGE_GRACE_DAYS", 7, raising=False)
    monkeypatch.setattr(_settings, "CASE_WORKER_STALE_SEC", 180, raising=False)
    monkeypatch.setattr(_settings, "CASE_CLIENT_UPLOAD_ENABLED", enabled, raising=False)
    monkeypatch.setattr(_settings, "CASE_CLIENT_LINK_DAYS", 14, raising=False)
    monkeypatch.setattr(_settings, "CASE_CLIENT_LINK_MAX_FILES", 100, raising=False)
    monkeypatch.setattr(_settings, "CASE_CLIENT_LINK_MAX_GB", 2, raising=False)
    monkeypatch.setattr(_settings, "CASE_CLIENT_EMAIL_ENABLED", False, raising=False)      # tests of "Send link" switch it on
    monkeypatch.setattr(_settings, "CASE_RECORDINGS_ENABLED", False, raising=False)        # tests of recordings too


def make_client(store, s3: Optional[FakeCaseS3] = None, *, mount: bool = True) -> TestClient:
    """A minimal app with only the case router, no agent graph, no gateway."""
    app = FastAPI()
    if mount:
        app.include_router(build_case_router())
        app.include_router(build_client_upload_router())
    # The service-key layer is existing gateway behaviour; keep tests independent
    # of whatever API_KEYS the local .env carries.
    app.dependency_overrides[require_user_key] = lambda: "test-key"
    app.dependency_overrides[get_case_store] = lambda: store
    s3 = s3 if s3 is not None else FakeCaseS3()
    app.dependency_overrides[get_case_s3] = lambda: s3
    return TestClient(app)
