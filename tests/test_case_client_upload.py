"""The client's upload link: made by the lawyer, used by someone with no
account. What it can do, what it must never show, and that a file sent through
it ends up exactly like one the lawyer uploaded. Real SQL:
tests/test_case_store_pg_links.py."""
from __future__ import annotations

import logging
from datetime import timedelta

import pytest

from config import case_client_consent as consent
from core import settings as _settings
from core.auth import require_user_key
from core.case_client_upload import CODE_HEADER, _address_key, _link_key, build_client_upload_router, hash_code
from core.case_s3 import raw_key
from tests.case_support import FakeCaseS3, FakeCaseStore, auth_headers, enable_feature, make_client
from tests.test_case_sniff import MP3_ID3, PDF, PNG

U1, U2 = auth_headers("u1"), auth_headers("u2")
PAGE = "/pyapi/case-upload"


class Env:
    def __init__(self, client, store, s3):
        self.client, self.store, self.s3 = client, store, s3

    def case(self, **over) -> str:
        r = self.client.post("/pyapi/cases", headers=U1, json={
            "title": "Sharma v. Mehta Builders", "client_name": "R. Sharma", "opposite_party": "Mehta Builders",
            "matter_type": "cheque_dishonour_ni138", **over})
        assert r.status_code == 201, r.text
        return r.json()["case_id"]

    def link(self, cid, name="Adv. S. Rao", headers=U1) -> dict:
        r = self.client.post(f"/pyapi/cases/{cid}/upload-link", headers=headers, json={"from_name": name})
        assert r.status_code == 201, r.text
        return r.json()

    def page(self, code):
        return self.client.get(PAGE, headers={CODE_HEADER: code})

    def agree(self, code, lang="mr", version=consent.VERSION):
        return self.client.post(f"{PAGE}/consent", headers={CODE_HEADER: code}, json={"version": version, "lang": lang})

    def presign(self, code, name="cheque.pdf", data=PDF):
        return self.client.post(f"{PAGE}/documents/presign", headers={CODE_HEADER: code},
                                json={"filename": name, "size_bytes": len(data)})

    def complete(self, code, file_id):
        return self.client.post(f"{PAGE}/documents/{file_id}/complete", headers={CODE_HEADER: code})

    def put(self, cid, file_id, data=PDF, ext="pdf", mime="application/pdf"):
        self.s3.put_object(raw_key(cid, file_id, ext), data, mime, sse="AES256")

    def send(self, cid, code, name="cheque.pdf", data=PDF) -> dict:
        p = self.presign(code, name, data)
        assert p.status_code == 201, p.text
        self.put(cid, p.json()["file_id"], data)
        r = self.complete(code, p.json()["file_id"])
        assert r.status_code == 200, r.text
        return r.json()


@pytest.fixture
def env(monkeypatch):
    enable_feature(monkeypatch)
    store, s3 = FakeCaseStore(), FakeCaseS3()
    return Env(make_client(store, s3), store, s3)


@pytest.fixture
def ready(env):
    cid = env.case()
    code = env.link(cid)["code"]
    assert env.agree(code).status_code == 200
    return env, cid, code


def _code(r) -> str:
    return r.json()["detail"]["code"]


# ------------------------------------------------------------ the lawyer's side

def test_the_code_is_shown_once_and_only_its_hash_is_kept(env):
    cid = env.case()
    made = env.link(cid)
    assert len(made["code"]) == 43 and made["state"] == "active" and made["from_name"] == "Adv. S. Rao"
    assert made["max_files"] == 100 and made["files_received"] == 0
    assert made["code"] not in repr(env.store.links) and env.store.links[0]["token_hash"] == hash_code(made["code"])
    again = env.client.get(f"/pyapi/cases/{cid}/upload-link", headers=U1).json()
    assert "code" not in again and again["link_id"] == made["link_id"]
    assert made["code"] not in repr(env.store.audit)


def test_a_link_lasts_fourteen_days(env):
    made = env.link(env.case())
    link = env.store.links[0]
    assert link["expires_at"] - link["created_at"] == timedelta(days=14)
    assert env.page(made["code"]).status_code == 200
    link["expires_at"] = link["created_at"]
    r = env.page(made["code"])
    assert r.status_code == 410 and _code(r) == "link_expired"


def test_a_new_link_ends_the_old_one(env):
    cid = env.case()
    old, new = env.link(cid)["code"], env.link(cid)["code"]
    assert old != new and env.page(new).status_code == 200
    r = env.page(old)
    assert r.status_code == 410 and _code(r) == "link_off"


def test_switching_off_keeps_what_was_received(ready):
    env, cid, code = ready
    env.send(cid, code)
    r = env.client.delete(f"/pyapi/cases/{cid}/upload-link", headers=U1)
    assert r.status_code == 200 and r.json()["state"] == "off" and r.json()["files_received"] == 1
    assert _code(env.page(code)) == "link_off" and _code(env.presign(code)) == "link_off"
    assert env.client.get(f"/pyapi/cases/{cid}/documents", headers=U1).json()["total"] == 1


def test_only_the_owner_makes_sees_or_ends_a_link(env):
    cid = env.case()
    url = f"/pyapi/cases/{cid}/upload-link"
    assert env.client.post(url, headers=U2, json={}).status_code == 404
    assert env.client.get(url, headers=U1).status_code == 404 and _code(env.client.get(url, headers=U1)) == "no_upload_link"
    code = env.link(cid)["code"]
    assert env.client.get(url, headers=U2).status_code == 404 and env.client.delete(url, headers=U2).status_code == 404
    assert env.page(code).status_code == 200
    assert env.client.post(url, json={}).status_code == 401


def test_an_archived_or_deleted_case_takes_nothing(ready):
    env, cid, code = ready
    env.client.patch(f"/pyapi/cases/{cid}", headers=U1, json={"status": "archived"})
    assert _code(env.presign(code)) == "link_off"
    assert _code(env.client.post(f"/pyapi/cases/{cid}/upload-link", headers=U1, json={})) == "case_not_active"
    env.client.patch(f"/pyapi/cases/{cid}", headers=U1, json={"status": "active"})
    assert env.presign(code).status_code == 201
    env.client.delete(f"/pyapi/cases/{cid}", headers=U1)
    assert env.page(code).status_code == 404 and env.presign(code).status_code == 404


# ------------------------------------------------------------ the client's side

def test_the_page_says_nothing_about_the_case(ready):
    env, cid, code = ready
    env.client.post(f"/pyapi/cases/{cid}/documents/presign", headers=U1,
                    json={"filename": "Strategy note.pdf", "size_bytes": 10})           # the lawyer's own file
    env.send(cid, code, "cheque.pdf")
    r = env.page(code)
    for secret in (cid, "Sharma", "Mehta", "cheque_dishonour", "Strategy", "u1", code):
        assert secret not in r.text
    body = r.json()
    assert set(body) == {"from_name", "expires_at", "consent", "limits", "files"}
    assert [f["filename"] for f in body["files"]] == ["cheque.pdf"]
    assert set(body["files"][0]) == {"file_id", "filename", "size_bytes", "status", "error_code", "sent_at"}
    assert body["limits"]["files_left"] == 99 and "pdf" in body["limits"]["extensions"]
    assert r.headers["cache-control"] == "no-store"


def test_opening_the_page_uses_nothing_up(env):
    code = env.link(env.case())["code"]
    assert [env.page(code).status_code for _ in range(5)] == [200] * 5
    assert [a["action"] for a in env.store.audit].count("upload_link_open") == 1


def test_no_file_before_consent_and_the_version_agreed_to_is_kept(env, monkeypatch):
    cid = env.case()
    code = env.link(cid)["code"]
    page = env.page(code).json()
    assert page["consent"]["agreed"] is False and set(page["consent"]["text"]) == {"en", "mr"}
    r = env.presign(code)
    assert r.status_code == 403 and _code(r) == "consent_required" and not env.store.documents
    assert _code(env.agree(code, version="older")) == "consent_changed"
    assert env.client.post(f"{PAGE}/consent", headers={CODE_HEADER: code},
                           json={"version": consent.VERSION, "lang": "fr"}).status_code == 422
    assert env.agree(code).json()["consent"]["agreed"] is True
    assert env.store.links[0]["consent_lang"] == "mr" and env.store.links[0]["consent_version"] == consent.VERSION
    assert env.presign(code).status_code == 201
    # the advocate's final wording is a new version: asked again
    monkeypatch.setattr(consent, "VERSION", "v2")
    assert env.page(code).json()["consent"]["agreed"] is False and _code(env.presign(code)) == "consent_required"


def test_a_client_agrees_once_per_case(env, monkeypatch):
    cid = env.case()
    first = env.link(cid)["code"]
    env.agree(first)
    when = env.store.links[0]["consent_at"]
    new = env.link(cid)["code"]                                       # the old link ends, the consent stays
    assert env.page(first).status_code == 410
    assert env.page(new).json()["consent"]["agreed"] is True and env.presign(new).status_code == 201
    assert env.store.links[1]["consent_at"] == when and env.store.links[1]["consent_lang"] == "mr"
    assert env.client.delete(f"/pyapi/cases/{cid}/upload-link", headers=U1).status_code == 200
    assert env.page(env.link(cid)["code"]).json()["consent"]["agreed"] is True        # also after switching it off
    other = env.link(env.case())["code"]                              # another case is asked
    assert env.page(other).json()["consent"]["agreed"] is False and _code(env.presign(other)) == "consent_required"
    monkeypatch.setattr(consent, "VERSION", "v2")                     # new wording is asked again, once
    again = env.link(cid)["code"]
    assert env.page(again).json()["consent"]["agreed"] is False
    env.agree(again, version="v2")
    assert env.page(env.link(cid)["code"]).json()["consent"]["agreed"] is True


def test_the_paragraph_says_outside_ai_services_are_used_in_both_languages():
    """The client never sees the Terms of Use, so this is the only place they are told."""
    assert "Outside AI services" in consent.TEXT["en"] and "outside India" in consent.TEXT["en"]
    assert "बाहेरील AI" in consent.TEXT["mr"] and "भारताबाहेर" in consent.TEXT["mr"]
    assert "recordings" in consent.TEXT["en"] and "रेकॉर्डिंग" in consent.TEXT["mr"]


def test_a_file_from_the_link_is_treated_like_the_lawyers_own(ready):
    env, cid, code = ready
    sent = env.send(cid, code, "cheque.pdf")
    assert sent["status"] == "received"
    p = env.client.post(f"/pyapi/cases/{cid}/documents/presign", headers=U1,
                        json={"filename": "notice.pdf", "size_bytes": len(PDF)}).json()
    env.put(cid, p["doc_id"])
    own = env.client.post(f"/pyapi/cases/{cid}/documents/{p['doc_id']}/complete", headers=U1).json()
    docs = {d["doc_id"]: d for d in env.client.get(f"/pyapi/cases/{cid}/documents", headers=U1).json()["items"]}
    theirs, mine = docs[sent["file_id"]], docs[own["doc_id"]]
    assert (theirs["source"], mine["source"]) == ("client", "lawyer")
    same = ("status", "stored", "ext", "sniffed_mime", "sse", "size_bytes", "declared_mime")
    assert {k: theirs[k] for k in same} == {k: mine[k] for k in same} and theirs["status"] == "queued"
    assert [j["type"] for j in env.store.jobs_for(doc_id=sent["file_id"])] == ["ingest"]       # read automatically
    assert not [j for j in env.store.jobs if j["type"] == "brief"]                              # no brief by itself
    link = env.client.get(f"/pyapi/cases/{cid}/upload-link", headers=U1).json()
    assert link["files_received"] == 1 and link["last_received_at"] and link["consent_at"]
    by = {a["user_id"] for a in env.store.audit if a["object_id"] and sent["file_id"] in a["object_id"]}
    assert by == {f"client:{link['link_id']}"}


def test_the_client_is_not_told_that_the_lawyer_already_has_the_file(ready):
    env, cid, code = ready
    p = env.client.post(f"/pyapi/cases/{cid}/documents/presign", headers=U1,
                        json={"filename": "a.pdf", "size_bytes": len(PDF)}).json()
    env.put(cid, p["doc_id"])
    env.client.post(f"/pyapi/cases/{cid}/documents/{p['doc_id']}/complete", headers=U1)
    sent = env.send(cid, code)
    assert sent["status"] == "received" and "duplicate" not in repr(sent)
    env.store.documents[sent["file_id"]]["status"] = "duplicate"
    assert env.page(code).json()["files"][0]["status"] == "received"
    env.store.documents[sent["file_id"]].update(status="failed", error_code="ocr_failed")       # stored, reading failed
    assert env.page(code).json()["files"][0] == {**sent, "status": "received", "error_code": None}


def test_a_wrong_file_is_refused_and_can_be_sent_again(ready):
    env, cid, code = ready
    r = env.presign(code, "virus.exe")
    assert r.status_code == 422 and _code(r) == "unsupported_type"
    p = env.presign(code, "cheque.pdf", PNG).json()
    env.put(cid, p["file_id"], PNG)
    r = env.complete(code, p["file_id"])
    assert r.status_code == 422 and _code(r) == "mime_mismatch"
    assert env.page(code).json()["files"][0]["status"] == "rejected"
    assert not env.s3.live_keys(f"cases/{cid}/raw/")
    assert env.send(cid, code)["status"] == "received"


def test_a_voice_note_is_kept(ready):
    env, cid, code = ready
    p = env.presign(code, "call.mp3", MP3_ID3).json()
    env.put(cid, p["file_id"], MP3_ID3, "mp3", "audio/mpeg")
    assert env.complete(code, p["file_id"]).json()["status"] == "received"
    assert env.store.documents[p["file_id"]]["status"] == "unsupported"


def test_limits_of_one_link(ready, monkeypatch):
    env, cid, code = ready
    env.store.links[0].update(max_files=2, max_bytes=len(PDF) * 2)
    env.send(cid, code)
    r = env.presign(code, data=PDF + b"x")
    assert r.status_code == 413 and _code(r) == "link_bytes_cap"
    env.send(cid, code)
    assert _code(env.presign(code)) == "link_file_cap" and env.page(code).json()["limits"]["files_left"] == 0
    # the case's own limit reads the same to the client
    code2 = env.link(cid)["code"]
    env.agree(code2)
    monkeypatch.setattr(_settings, "CASE_MAX_DOCS_PER_CASE", 2)
    assert _code(env.presign(code2)) == "link_file_cap"


def test_refused_files_do_not_open_an_endless_door(ready):
    env, cid, code = ready
    env.store.links[0]["max_files"] = 1
    for _ in range(5):
        p = env.presign(code).json()
        assert env.complete(code, p["file_id"]).status_code == 409          # nothing was put: object_missing
    assert _code(env.presign(code)) == "link_file_cap"


def test_a_link_reaches_only_its_own_files(ready):
    env, cid, code = ready
    own = env.client.post(f"/pyapi/cases/{cid}/documents/presign", headers=U1,
                          json={"filename": "a.pdf", "size_bytes": len(PDF)}).json()["doc_id"]
    env.put(cid, own)
    other_cid = env.case()
    other = env.link(other_cid)["code"]
    env.agree(other)
    theirs = env.presign(other).json()["file_id"]
    for file_id in (own, theirs, "not-a-uuid", "00000000-0000-0000-0000-000000000000"):
        r = env.complete(code, file_id)
        assert r.status_code == 404 and _code(r) == "file_not_found"
    assert env.store.documents[own]["status"] == "uploading"


def test_a_file_under_way_when_the_link_runs_out_is_still_taken(ready):
    env, cid, code = ready
    a, b = env.presign(code).json()["file_id"], env.presign(code).json()["file_id"]
    env.put(cid, a), env.put(cid, b)
    env.store.links[0]["expires_at"] = env.store.links[0]["created_at"]
    assert env.complete(code, a).json()["status"] == "received"
    assert _code(env.presign(code)) == "link_expired"
    env.client.delete(f"/pyapi/cases/{cid}/upload-link", headers=U1)
    assert _code(env.complete(code, b)) == "link_off"


@pytest.mark.parametrize("code", ["", "short", "x" * 43, "é" * 43, "a" * 42 + "/", "a" * 5000])
def test_a_wrong_code_opens_nothing(env, code):
    env.link(env.case())
    r = env.client.get(PAGE, headers={CODE_HEADER: code.encode("utf-8")} if code else {})
    assert r.status_code == 404 and _code(r) == "link_not_found"


def test_the_code_works_only_in_the_header(env):
    code = env.link(env.case())["code"]
    assert env.client.get(PAGE, params={"code": code, CODE_HEADER: code}).status_code == 404
    assert env.client.get(f"{PAGE}/{code}").status_code == 404
    # and it is no key to the lawyer's side
    assert env.client.get("/pyapi/cases", headers={CODE_HEADER: code}).status_code == 401


def test_the_page_needs_no_service_key(env):
    code = env.link(env.case())["code"]
    del env.client.app.dependency_overrides[require_user_key]
    assert env.page(code).status_code == 200


def test_the_switch_turns_the_whole_thing_off(env, monkeypatch):
    cid = env.case()
    code = env.link(cid)["code"]
    meta = env.client.get("/pyapi/cases/meta", headers=U1).json()["limits"]["client_upload"]
    assert meta == {"days": 14, "max_files": 100, "max_bytes": 2 * 1024 ** 3, "email": False}
    monkeypatch.setattr(_settings, "CASE_CLIENT_UPLOAD_ENABLED", False)
    assert env.page(code).status_code == 404
    r = env.client.post(f"/pyapi/cases/{cid}/upload-link", headers=U1, json={})
    assert r.status_code == 404 and _code(r) == "client_upload_off"
    assert env.client.get("/pyapi/cases/meta", headers=U1).json()["limits"]["client_upload"] is None


def test_limits_are_counted_per_address_and_per_link_never_per_claimed_key():
    from starlette.requests import Request

    def req(**headers):
        return Request({"type": "http", "client": ("203.0.113.7", 1), "path": PAGE, "method": "GET",
                        "headers": [(k.replace("_", "-").lower().encode(), v.encode()) for k, v in headers.items()]})
    code = "a" * 43
    assert _address_key(req(X_API_Key="made-up-1")) == _address_key(req(X_API_Key="made-up-2")) == "upload-ip:203.0.113.7"
    assert _link_key(req(X_Upload_Code=code)) != _address_key(req()) and code not in _link_key(req(X_Upload_Code=code))
    assert _link_key(req(X_Upload_Code="junk")) == _address_key(req())


def test_too_many_calls_are_refused(env):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from slowapi import Limiter, _rate_limit_exceeded_handler
    from slowapi.errors import RateLimitExceeded
    from core.case_store import get_case_store

    limiter = Limiter(key_func=lambda request: "everyone")
    app = FastAPI()
    app.state.limiter = limiter
    app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)
    app.include_router(build_client_upload_router(limiter=limiter, per_address="5/minute", per_link="3/minute"))
    app.dependency_overrides[get_case_store] = lambda: env.store
    client = TestClient(app)
    cid = env.case()
    code = env.link(cid)["code"]
    assert [client.get(PAGE, headers={CODE_HEADER: code}).status_code for _ in range(4)] == [200, 200, 200, 429]
    codes = [client.get(PAGE, headers={CODE_HEADER: f"{i:043d}"}).status_code for i in range(4)]
    assert codes[-1] == 429                                  # another code each time: the address is what counts


def test_neither_the_code_nor_a_filename_is_logged(ready):
    env, cid, code = ready
    from core import case_s3, case_store, case_uploads
    lines: list[str] = []

    class Cap(logging.Handler):
        def emit(self, record):
            lines.append(record.getMessage() + repr(record.__dict__))
    cap = Cap()
    loggers = [logging.getLogger(m.log._logger.name) for m in (case_uploads, case_store, case_s3)]
    for lg in loggers:
        lg.addHandler(cap)
        lg.setLevel(logging.DEBUG)
    try:
        env.page(code)
        env.send(cid, code, "SENTINEL Sharma passbook.pdf")
        bad = env.presign(code, "SENTINEL other.pdf", PNG).json()["file_id"]
        env.put(cid, bad, PNG)
        env.complete(code, bad)
    finally:
        for lg in loggers:
            lg.removeHandler(cap)
    text = "\n".join(lines)
    assert bad[:8] in text and "SENTINEL" not in text and code not in text and hash_code(code) not in text
