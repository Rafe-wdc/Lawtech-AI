"""The lawyer recommendation's own tables and routes, against a real PostgreSQL.

Needs TEST_POSTGRES_URL; skipped without it locally, fails without it in CI.

    docker run --rm -d --name lawyer-pg -e POSTGRES_PASSWORD=t -p 5447:5432 postgres:16-alpine
    TEST_POSTGRES_URL=postgresql://postgres:t@localhost:5447/postgres pytest tests/test_lawyer_reco.py

Email and SMS are caught before they leave: `sent` holds what would have gone.
"""
from __future__ import annotations

import base64
import io
import os
import threading
import time
import uuid

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from config.lawyer_listing import LISTING_CONSENT_VERSION
from core import lawyer_codes, settings as _settings
from core.auth import require_user_key
from core.jwt_auth import mint_hs256
from core.lawyer_codes import CodeNotSent
from core.lawyer_routes import build_lawyer_router, build_review_router
from core.lawyer_store import LawyerStore, get_lawyer_store

URL = os.getenv("TEST_POSTGRES_URL", "").strip()
if not URL and os.getenv("CI", "").strip().lower() in ("1", "true", "yes"):
    pytest.fail("CI=true but TEST_POSTGRES_URL is not set", pytrace=False)
pytestmark = pytest.mark.skipif(not URL, reason="TEST_POSTGRES_URL not set (local run without Postgres)")

SECRET = "lawyer-test-secret-not-for-prod"
REVIEW = {"X-Review-Key": "review-test-key"}
JPEG = b"\xff\xd8\xff\xe0" + b"0" * 200
CONTACT = {"name": "Asha Patil", "email": "asha@example.com", "phone": "98765 43210"}
LISTING = {"bar_council": "maharashtra_goa", "enrolment_number": "mah-1234-2012", "enrolment_year": 2012,
           "case_types": ["property", "family"], "languages": ["mr", "en"], "office_pin_code": "411001",
           "office_city": "Pune", "consent": True, "consent_version": LISTING_CONSENT_VERSION}
CASE = {"title": "Asha Devi v. State of Maharashtra", "court": "Bombay High Court", "case_number": "WP 1234/2019",
        "year": 2019}
TABLES = ("lr_people", "lr_lawyers", "lr_id_cards", "lr_photos", "lr_reviews", "lr_codes")


@pytest.fixture(scope="module")
def schema():
    import psycopg
    name = f"lawyer_test_{uuid.uuid4().hex[:10]}"
    with psycopg.connect(URL, autocommit=True) as conn:
        conn.execute(f'CREATE SCHEMA "{name}"')
    yield name
    with psycopg.connect(URL, autocommit=True) as conn:
        conn.execute(f'DROP SCHEMA "{name}" CASCADE')


@pytest.fixture(scope="module")
def shared_store(schema):
    store = LawyerStore(URL, schema=schema, max_size=8)
    yield store
    store.close()


def empty(store):
    with store._connection() as conn:
        conn.execute(f"TRUNCATE {', '.join(TABLES)}")


@pytest.fixture
def store(shared_store):
    empty(shared_store)
    return shared_store


@pytest.fixture
def sent(monkeypatch):
    box: list[tuple[str, str, str]] = []
    monkeypatch.setattr(lawyer_codes, "send_email_code", lambda to, code: box.append(("email", to, code)))
    monkeypatch.setattr(lawyer_codes, "send_sms_code", lambda to, code: box.append(("sms", to, code)))
    monkeypatch.setattr(lawyer_codes, "ready", lambda channel: True)
    return box


@pytest.fixture
def client(store, sent, monkeypatch):
    for name, value in {"CASE_AUTH_MODE": "jwt", "CASE_JWT_SECRET": SECRET, "LAWYER_CODE_SECRET": "code-secret",
                        "LAWYER_REVIEW_KEY": REVIEW["X-Review-Key"], "LAWYER_SMS_DAILY_MAX": 500}.items():
        monkeypatch.setattr(_settings, name, value, raising=False)
    app = FastAPI()
    app.include_router(build_lawyer_router())
    app.include_router(build_review_router())
    app.dependency_overrides[get_lawyer_store] = lambda: store
    app.dependency_overrides[require_user_key] = lambda: "test"
    return TestClient(app)


def login(user: int, ttl: int = 600, secret: str = SECRET) -> dict:
    now = int(time.time())
    token = mint_hs256({"userId": user, "username": f"user{user}@example.com", "iat": now, "exp": now + ttl}, secret)
    return {"Authorization": f"Bearer {token}"}


def api(client, method: str, path: str, user: int = 1, **kw):
    return client.request(method, f"/pyapi/lawyer-reco{path}", headers=login(user), **kw)


def code_of(r) -> str:
    return r.json()["detail"]["code"]


def wait_over(store):
    """As if the minute between two codes had passed."""
    with store._connection() as conn:
        conn.execute("UPDATE lr_codes SET created_at = created_at - interval '61 seconds'")


def start(client, user: int = 1, role: str = "lawyer", **contact):
    assert api(client, "PUT", "/role", user, json={"role": role}).status_code == 200
    r = api(client, "PUT", "/contact", user, json={**CONTACT, **contact})
    assert r.status_code == 200, r.text


def send(client, channel: str = "email", user: int = 1):
    return api(client, "POST", "/codes", user, json={"channel": channel})


def check(client, code: str, channel: str = "email", user: int = 1):
    return api(client, "POST", "/codes/check", user, json={"channel": channel, "code": code})


def confirm(client, sent, user: int = 1) -> dict:
    for channel in ("email", "sms"):
        assert send(client, channel, user).status_code == 200
        r = check(client, sent[-1][2], channel, user)
        assert r.status_code == 200, r.text
    return r.json()


def fill(client, sent, user: int = 1, contact: dict | None = None, listing: dict | None = None):
    """A lawyer with everything in place, not yet sent to our team."""
    start(client, user, **(contact or {}))
    confirm(client, sent, user)
    assert api(client, "PUT", "/listing", user, json={**LISTING, **(listing or {})}).status_code == 200
    r = api(client, "PUT", "/listing/id-card", user, files={"file": ("card.jpg", JPEG, "image/jpeg")})
    assert r.status_code == 200, r.text


def camera_photo(size=(1600, 1200), fmt="JPEG", **save) -> bytes:
    """As a phone saves it: lying on its side, with the place it was taken."""
    from PIL import Image
    exif = Image.Exif()
    exif[0x0112] = 6                                      # turn it to see it upright
    exif[0x010F] = "SecretPhoneMaker"
    out = io.BytesIO()
    Image.new("RGB", size, (200, 30, 30)).save(out, fmt, exif=exif, **save)
    return out.getvalue()


def put_photo(client, data: bytes, user: int = 1):
    return api(client, "PUT", "/listing/photo", user, files={"file": ("me.jpg", data, "image/jpeg")})


def waiting(client) -> list[dict]:
    return client.get("/pyapi/lawyer-review/lawyers", headers=REVIEW).json()["items"]


def decide(client, item: dict, **body):
    return client.post(f"/pyapi/lawyer-review/lawyers/{item['id']}/decision", headers=REVIEW, json={
        "decision": "approved", "reviewer": "Reviewer One", "called": True, "submitted_at": item["submitted_at"], **body})


def approve(client, sent, user: int = 1, listing: dict | None = None) -> dict:
    fill(client, sent, user, listing=listing)
    assert api(client, "POST", "/listing/submit", user).status_code == 200
    item, = waiting(client)
    assert decide(client, item).status_code == 200
    return item


def shown(store, case_type="family", pin="411038") -> list[str]:
    return [r["name"] for r in store.find_approved(case_type, pin[:2])]


# ----------------------------------------------------------------- who is asking

def test_every_route_needs_a_sign_in_and_nobody_can_pick_a_user(client):
    for method, path in (("GET", "/me"), ("GET", "/meta"), ("PUT", "/role"), ("PUT", "/contact"), ("POST", "/codes"),
                         ("POST", "/codes/check"), ("PUT", "/listing-answer"), ("PUT", "/listing"),
                         ("PUT", "/listing/id-card"), ("POST", "/listing/submit"), ("DELETE", "/me")):
        r = client.request(method, f"/pyapi/lawyer-reco{path}", json={"user_id": "1", "role": "lawyer"})
        assert (r.status_code, code_of(r)) == (401, "token_missing"), path
    forged = client.get("/pyapi/lawyer-reco/me", headers=login(1, secret="someone-else"))
    assert (forged.status_code, code_of(forged)) == (401, "token_invalid")
    old = client.get("/pyapi/lawyer-reco/me", headers=login(1, ttl=-3600))
    assert (old.status_code, code_of(old)) == (401, "token_expired")
    assert api(client, "PUT", "/role", json={"role": "lawyer", "user_id": "2"}).status_code == 422


def test_login_email_only_prefills(client):
    me = api(client, "GET", "/me").json()
    assert me["role"] is None and me["login_email"] == "user1@example.com" and me["contact"] is None
    me = api(client, "PUT", "/role", json={"role": "non_lawyer"}).json()
    assert me["contact"] == {"name": "", "email": "", "phone": "", "email_confirmed": False, "phone_confirmed": False}


def test_people_do_not_see_each_other(client, sent):
    fill(client, sent, 1)
    assert api(client, "GET", "/me", 2).json()["role"] is None
    api(client, "PUT", "/role", 2, json={"role": "lawyer"})
    assert api(client, "GET", "/me", 2).json()["listing"] is None


# ------------------------------------------------------------------ role, contact

def test_role_is_kept_and_can_be_corrected(client, store):
    assert store.get_role("1") is None
    me = api(client, "PUT", "/role", json={"role": "lawyer"}).json()
    assert me["role"] == "lawyer" and me["listing_question"]["options"][0]["value"] == "yes"
    assert store.get_role("1") == "lawyer"
    me = api(client, "PUT", "/role", json={"role": "non_lawyer"}).json()
    assert me["role"] == "non_lawyer" and me["listing_question"] is None


def test_lawyer_who_says_no_is_not_asked_again(client):
    api(client, "PUT", "/role", json={"role": "lawyer"})
    me = api(client, "PUT", "/listing-answer", json={"answer": "no"}).json()
    assert me["listing_answer"] == "no" and me["listing_question"] is None


def test_non_lawyer_cannot_be_listed(client):
    api(client, "PUT", "/role", json={"role": "non_lawyer"})
    for r in (api(client, "PUT", "/listing", json=LISTING), api(client, "POST", "/listing/submit"),
              api(client, "PUT", "/listing-answer", json={"answer": "yes"})):
        assert (r.status_code, code_of(r)) == (409, "not_a_lawyer")


@pytest.mark.parametrize("bad", [
    {"name": " "}, {"name": "7"}, {"email": "asha"}, {"email": ""}, {"email": "a@b"}, {"phone": "12345"},
    {"phone": "5876543210"}, {"phone": ""}, {"phone": "+14155550123"}])
def test_contact_details_are_checked(client, bad):
    api(client, "PUT", "/role", json={"role": "non_lawyer"})
    assert api(client, "PUT", "/contact", json={**CONTACT, **bad}).status_code == 422


@pytest.mark.parametrize("typed", ["9876543210", "098765 43210", "+91-98765-43210", "0091 9876543210", "९८७६५४३२१०"])
def test_one_phone_number_one_spelling(client, typed):
    start(client, role="non_lawyer", phone=typed)
    assert api(client, "GET", "/me").json()["contact"]["phone"] == "+919876543210"


# ------------------------------------------------------------------------- codes

def test_both_codes_confirm_both_addresses(client, sent):
    start(client)
    contact = confirm(client, sent)["contact"]
    assert contact["email_confirmed"] and contact["phone_confirmed"]
    assert [(c, to) for c, to, _ in sent] == [("email", "asha@example.com"), ("sms", "+919876543210")]
    assert all(len(code) == 6 and code.isdigit() for _, _, code in sent)
    again = send(client)
    assert (again.status_code, code_of(again)) == (409, "already_confirmed")


def test_codes_are_not_readable_in_the_table(client, store, sent):
    start(client)
    send(client, "sms")
    with store._connection() as conn:
        saved = str(conn.execute("SELECT * FROM lr_codes").fetchall())
    assert sent[0][2] not in saved and "9876543210" not in saved


def test_wrong_code_five_times_kills_it(client, store, sent):
    start(client)
    send(client)
    right = sent[0][2]
    wrong = "000000" if right != "000000" else "111111"
    left = []
    for _ in range(4):
        r = check(client, wrong)
        assert (r.status_code, code_of(r)) == (422, "wrong_code")
        left.append(r.json()["detail"]["tries_left"])
    assert left == [4, 3, 2, 1]
    assert code_of(check(client, wrong)) == "too_many_tries"
    assert code_of(check(client, right)) == "too_many_tries"
    assert api(client, "GET", "/me").json()["contact"]["email_confirmed"] is False
    wait_over(store)
    send(client)
    assert check(client, sent[-1][2]).status_code == 200


def test_code_expires_and_only_the_newest_counts(client, store, sent):
    start(client)
    send(client)
    with store._connection() as conn:
        left = conn.execute("SELECT EXTRACT(EPOCH FROM expires_at - now()) AS s FROM lr_codes").fetchone()["s"]
        conn.execute("UPDATE lr_codes SET expires_at = now() - interval '1 second'")
    assert 290 < left <= 300                                                  # the SMS text promises 5 minutes
    assert code_of(check(client, sent[0][2])) == "code_expired"
    for _ in range(2):
        wait_over(store)
        send(client)
    if sent[1][2] != sent[2][2]:
        assert code_of(check(client, sent[1][2])) == "wrong_code"
    assert check(client, sent[2][2]).status_code == 200


def test_code_for_one_channel_or_person_does_not_fit_another(client, sent):
    for user in (1, 2):
        start(client, user, email=f"u{user}@example.com")
    send(client)
    assert code_of(check(client, sent[0][2], "sms")) == "code_expired"
    assert code_of(check(client, sent[0][2], "email", 2)) == "code_expired"


def test_old_code_does_not_confirm_a_new_address(client, sent):
    start(client)
    send(client)
    api(client, "PUT", "/contact", json={**CONTACT, "email": "other@example.com"})
    assert code_of(check(client, sent[0][2])) == "code_expired"
    assert api(client, "GET", "/me").json()["contact"]["email_confirmed"] is False


def test_sending_is_limited(client, store, sent):
    start(client)
    assert send(client, "sms").status_code == 200
    soon = send(client, "sms")
    assert (soon.status_code, code_of(soon)) == (429, "wait_before_resend")
    assert 0 < int(soon.headers["Retry-After"]) <= 61
    assert send(client, "email").status_code == 200                           # the other one is not held up
    for _ in range(4):
        wait_over(store)
        assert send(client, "sms").status_code == 200
    wait_over(store)
    assert code_of(send(client, "sms")) == "too_many_codes"
    # The same number typed into another account does not open a new allowance.
    start(client, 2, email="two@example.com")
    assert code_of(send(client, "sms", 2)) == "too_many_codes"


def test_daily_sms_cap_for_the_whole_service(client, sent, monkeypatch):
    monkeypatch.setattr(_settings, "LAWYER_SMS_DAILY_MAX", 1)
    for user in (1, 2):
        start(client, user, phone=f"987654321{user}", email=f"u{user}@example.com")
    assert send(client, "sms", 1).status_code == 200
    r = send(client, "sms", 2)
    assert (r.status_code, code_of(r)) == (503, "codes_paused")
    assert send(client, "email", 2).status_code == 200


def test_two_taps_at_once_send_one_code(client, sent):
    start(client)
    answers: list[int] = []
    taps = [threading.Thread(target=lambda: answers.append(send(client, "sms").status_code)) for _ in range(6)]
    [t.start() for t in taps]
    [t.join() for t in taps]
    assert sorted(answers) == [200] + [429] * 5 and len(sent) == 1


def test_failed_send_can_be_tried_again_at_once(client, sent, monkeypatch):
    start(client)
    working = lawyer_codes.send_sms_code

    def down(to, code):
        raise CodeNotSent("service_error")
    monkeypatch.setattr(lawyer_codes, "send_sms_code", down)
    r = send(client, "sms")
    assert (r.status_code, code_of(r)) == (503, "code_not_sent")
    monkeypatch.setattr(lawyer_codes, "send_sms_code", working)
    assert send(client, "sms").status_code == 200
    assert check(client, sent[-1][2], "sms").status_code == 200


# ----------------------------------------------------------------------- listing

def test_from_form_to_list(client, store, sent):
    api(client, "PUT", "/role", json={"role": "lawyer"})
    assert api(client, "POST", "/listing/submit").json()["detail"] == {
        "code": "not_complete", "missing": ["contact", "email_code", "sms_code", "listing", "id_card"]}
    fill(client, sent)
    listing = api(client, "GET", "/me").json()["listing"]
    assert listing["status"] == "draft" and listing["enrolment_number"] == "MAH/1234/2012"
    assert listing["case_types"] == ["family", "property"] and listing["languages"] == ["en", "mr"]
    assert api(client, "POST", "/listing/submit").json()["listing"]["status"] == "waiting"
    assert api(client, "POST", "/listing/submit").status_code == 200          # a second tap changes nothing
    assert shown(store) == []                                                 # not before our team has looked
    item, = waiting(client)
    assert decide(client, item).json() == {"status": "approved"}
    assert shown(store) == ["Asha Patil"] and shown(store, "criminal") == [] and shown(store, None) == ["Asha Patil"]
    assert shown(store, "family", "560001") == []
    me = api(client, "GET", "/me").json()["listing"]
    assert me["status"] == "approved" and me["shown_to_users"] is True


@pytest.mark.parametrize("bad", [
    {"consent": False}, {"consent_version": "old"}, {"bar_council": "mars"}, {"case_types": []}, {"case_types": ["other"]},
    {"languages": ["klingon"]}, {"office_pin_code": "01234"}, {"office_pin_code": "41100"}, {"enrolment_number": "--"},
    {"top_cases": [CASE] * 6}, {"top_cases": [{**CASE, "year": 2999}]}, {"top_cases": [{**CASE, "case_number": "unknown"}]},
    {"top_cases": [{**CASE, "title": "1"}]}, {"top_cases": [{**CASE, "result": "won"}]}, {"top_cases": [{"title": "A v. B"}]},
    {"enrolment_year": 1900}, {"enrolment_year": 2999}, {"office_city": "1"}, {"status": "approved"}, {"public_id": "x"}])
def test_listing_form_is_checked(client, bad):
    api(client, "PUT", "/role", json={"role": "lawyer"})
    assert api(client, "PUT", "/listing", json={**LISTING, **bad}).status_code == 422


def test_past_cases_are_kept_and_shown_to_our_team(client, store, sent):
    """Optional. Our team sees them; a new one has to be looked up before the
    lawyer is listed again, dropping one does not."""
    second = {**CASE, "title": "R. Shah v. \u202eS. Rao", "case_number": "SA 9/2021", "year": 2021}
    approve(client, sent, listing={"top_cases": [CASE]})
    put = lambda cases: api(client, "PUT", "/listing", json={**LISTING, "top_cases": cases}).json()["listing"]  # noqa: E731
    both = put([CASE, second])
    assert both["status"] == "draft" and shown(store) == []
    assert both["top_cases"] == [CASE, {**second, "title": "R. Shah v. S. Rao"}]
    assert api(client, "POST", "/listing/submit").json()["listing"]["status"] == "waiting"
    item, = waiting(client)
    assert client.get(f"/pyapi/lawyer-review/lawyers/{item['id']}", headers=REVIEW).json()["top_cases"] == both["top_cases"]
    assert decide(client, item).json() == {"status": "approved"}
    assert put([both["top_cases"][1]])["status"] == "approved" and shown(store) == ["Asha Patil"]
    assert store.find_approved("family", "41")[0]["top_cases"] == [both["top_cases"][1]]
    meta = api(client, "GET", "/meta").json()
    assert meta["top_cases"]["max"] == 5 and all(
        w in meta["consent"]["text"] for w in ("phone number", "email", "photo", "the cases I list"))


def test_photo_is_redrawn_small_upright_and_without_phone_data(client, sent):
    from PIL import Image
    fill(client, sent)
    raw = camera_photo()
    assert b"SecretPhoneMaker" in raw
    url = put_photo(client, raw).json()["listing"]["photo"]
    kept = base64.b64decode(url.removeprefix("data:image/jpeg;base64,"))
    with Image.open(io.BytesIO(kept)) as img:
        assert img.size == (300, 400) and not img.getexif()
    assert b"SecretPhoneMaker" not in kept
    assert put_photo(client, camera_photo(fmt="PNG")).status_code == 200


@pytest.mark.parametrize("data", [b"", b"<svg onload=alert(1)>", b"%PDF-1.7", JPEG, camera_photo()[:300]])
def test_what_is_not_a_photo_is_refused(client, sent, data):
    fill(client, sent)
    r = put_photo(client, data)
    assert (r.status_code, code_of(r)) == (422, "file_type")


def test_a_huge_picture_is_refused_before_it_is_unpacked(client, sent):
    from PIL import Image
    fill(client, sent)
    out = io.BytesIO()
    Image.new("1", (9000, 9000)).save(out, "PNG")          # a few KB on disk
    assert len(out.getvalue()) < 100_000 and code_of(put_photo(client, out.getvalue())) == "file_type"


def test_photo_waits_for_our_team_and_can_be_taken_down(client, store, sent):
    api(client, "PUT", "/role", json={"role": "lawyer"})
    assert code_of(put_photo(client, camera_photo())) == "listing_missing"
    item = approve(client, sent)
    me = put_photo(client, camera_photo()).json()["listing"]
    assert me["status"] == "draft" and shown(store) == []
    api(client, "POST", "/listing/submit")
    item, = waiting(client)
    assert client.get(f"/pyapi/lawyer-review/lawyers/{item['id']}", headers=REVIEW).json()["photo"] == me["photo"]
    decide(client, item)
    assert bytes(store.contacts([item["id"]])[item["id"]]["photo"])[:3] == b"\xff\xd8\xff"
    me = api(client, "DELETE", "/listing/photo").json()["listing"]
    assert me["status"] == "approved" and me["photo"] is None
    put_photo(client, camera_photo())
    api(client, "PUT", "/listing-answer", json={"answer": "no"})
    assert api(client, "GET", "/me").json()["listing"]["photo"] is None


def test_contact_details_only_of_listed_lawyers(client, store, sent):
    item = approve(client, sent)
    assert store.contacts([item["id"], str(uuid.uuid4())]) == {
        item["id"]: {"phone": "+919876543210", "email": "asha@example.com", "photo": None}}
    api(client, "PUT", "/contact", json={**CONTACT, "phone": "9876543219"})       # not confirmed, not checked
    assert store.contacts([item["id"]]) == {}


def test_id_card_is_judged_by_its_content(client, sent):
    fill(client, sent)

    def put(data, name="card.jpg"):
        return api(client, "PUT", "/listing/id-card", files={"file": (name, data, "image/jpeg")})
    assert code_of(put(b"<html><script>alert(1)</script>")) == "file_type"
    assert code_of(put(b"")) == "file_type"
    assert put(b"\xff\xd8\xff" + b"0" * (5 * 1024 * 1024)).status_code == 413
    assert put(b"%PDF-1.7 card", "card.pdf").status_code == 200


def test_one_enrolment_one_listed_lawyer(client, sent):
    approve(client, sent, 1)
    fill(client, sent, 2, {"name": "Someone Else", "email": "two@example.com", "phone": "9876543211"},
         {"enrolment_number": "MAH 1234 2012"})
    r = api(client, "POST", "/listing/submit", 2)
    assert (r.status_code, code_of(r)) == (409, "enrolment_already_listed")
    api(client, "PUT", "/listing-answer", 1, json={"answer": "no"})           # the first one leaves
    assert api(client, "POST", "/listing/submit", 2).status_code == 200


@pytest.mark.parametrize("path, body", [
    ("/contact", {**CONTACT, "name": "Asha Kulkarni"}), ("/contact", {**CONTACT, "phone": "9876543219"}),
    ("/contact", {**CONTACT, "email": "new@example.com"}), ("/listing", {**LISTING, "enrolment_number": "MAH/9/2012"}),
    ("/listing", {**LISTING, "enrolment_year": 2010}), ("/listing", {**LISTING, "bar_council": "delhi"})])
def test_changing_what_we_checked_takes_the_lawyer_off_until_checked_again(client, store, sent, path, body):
    approve(client, sent)
    me = api(client, "PUT", path, json=body).json()
    assert me["listing"]["status"] == "draft" and shown(store) == []


def test_changing_the_rest_keeps_the_lawyer_listed(client, store, sent):
    approve(client, sent)
    me = api(client, "PUT", "/listing", json={**LISTING, "case_types": ["criminal"], "office_pin_code": "400001",
                                              "office_city": "Mumbai"}).json()
    assert me["listing"]["status"] == "approved"
    assert shown(store) == [] and shown(store, "criminal", "400053") == ["Asha Patil"]
    assert api(client, "PUT", "/contact", json=CONTACT).json()["listing"]["status"] == "approved"   # saved unchanged


@pytest.mark.parametrize("method, path, body", [
    ("PUT", "/listing-answer", {"answer": "no"}), ("PUT", "/role", {"role": "non_lawyer"}), ("DELETE", "/me", None)])
def test_leaving_the_list_works_at_once(client, store, sent, method, path, body):
    approve(client, sent)
    assert api(client, method, path, json=body).status_code in (200, 204)
    assert shown(store) == []
    with store._connection() as conn:
        assert conn.execute("SELECT COUNT(*) AS n FROM lr_id_cards").fetchone()["n"] == 0


def test_back_after_leaving_needs_the_form_and_the_check_again(client, store, sent):
    approve(client, sent)
    api(client, "PUT", "/listing-answer", json={"answer": "no"})
    api(client, "PUT", "/listing-answer", json={"answer": "yes"})
    assert api(client, "POST", "/listing/submit").json()["detail"]["missing"] == ["listing", "id_card"]
    assert shown(store) == []


def test_delete_removes_every_row(client, store, sent):
    approve(client, sent)
    assert api(client, "DELETE", "/me").status_code == 204
    with store._connection() as conn:
        for table in TABLES:
            assert conn.execute(f"SELECT COUNT(*) AS n FROM {table}").fetchone()["n"] == 0, table


def test_own_pin_code_keeps_the_first(client, store):
    api(client, "PUT", "/role", json={"role": "non_lawyer"})
    store.save_own_pin_code("1", "411001")
    store.save_own_pin_code("1", "560001")
    assert api(client, "GET", "/me").json()["pin_code"] == "411001"


# ---------------------------------------------------------------------- our team

def test_review_needs_its_own_key(client, monkeypatch):
    for headers in ({}, {"X-Review-Key": "wrong"}, login(1)):
        r = client.get("/pyapi/lawyer-review/lawyers", headers=headers)
        assert (r.status_code, code_of(r)) == (401, "wrong_key")
    monkeypatch.setattr(_settings, "LAWYER_REVIEW_KEY", "")
    assert client.get("/pyapi/lawyer-review/lawyers", headers={"X-Review-Key": ""}).status_code == 501


def test_review_shows_what_is_to_be_checked(client, sent):
    fill(client, sent)
    api(client, "POST", "/listing/submit")
    item, = waiting(client)
    one = client.get(f"/pyapi/lawyer-review/lawyers/{item['id']}", headers=REVIEW).json()
    assert one["phone"] == "+919876543210" and one["bar_council"] == "Maharashtra and Goa" and "user_id" not in one
    card = client.get(f"/pyapi/lawyer-review/lawyers/{item['id']}/id-card", headers=REVIEW)
    assert card.content == JPEG and card.headers["content-type"] == "image/jpeg"
    assert card.headers["x-content-type-options"] == "nosniff" and card.headers["cache-control"] == "no-store"
    for path in ("/lawyers/not-an-id", f"/lawyers/{uuid.uuid4()}", f"/lawyers/{uuid.uuid4()}/id-card"):
        assert client.get("/pyapi/lawyer-review" + path, headers=REVIEW).status_code == 404


def test_approval_needs_the_call_and_refusal_a_reason(client, sent):
    fill(client, sent)
    api(client, "POST", "/listing/submit")
    item, = waiting(client)
    assert code_of(decide(client, item, called=False)) == "call_first"
    assert code_of(decide(client, item, decision="rejected")) == "reason_missing"
    assert decide(client, item, decision="rejected", reason="The card is not readable").status_code == 200
    me = api(client, "GET", "/me").json()["listing"]
    assert me["status"] == "rejected" and me["reason"] == "The card is not readable"
    assert code_of(decide(client, item)) == "status_changed"


def test_reviewer_cannot_approve_what_they_have_not_seen(client, store, sent):
    fill(client, sent)
    api(client, "POST", "/listing/submit")
    seen, = waiting(client)
    api(client, "PUT", "/listing", json={**LISTING, "enrolment_number": "MAH/777/2012"})
    assert code_of(decide(client, seen)) == "status_changed"                  # being changed
    api(client, "POST", "/listing/submit")
    assert code_of(decide(client, seen)) == "changed_since_opened"            # changed and sent again
    assert shown(store) == []
    assert decide(client, waiting(client)[0]).status_code == 200


def test_listed_lawyer_can_be_removed(client, store, sent):
    item = approve(client, sent)
    assert decide(client, item, decision="removed", reason="Complaint received").json() == {"status": "rejected"}
    assert shown(store) == []
    history = client.get(f"/pyapi/lawyer-review/lawyers/{item['id']}", headers=REVIEW).json()["history"]
    assert [h["decision"] for h in history] == ["removed", "approved"]


def test_decision_and_edit_at_the_same_time_never_list_unchecked_details(client, store, sent):
    for letter in "abcdef":
        empty(store)
        fill(client, sent)
        api(client, "POST", "/listing/submit")
        item, = waiting(client)
        out: list[int] = []
        both = [threading.Thread(target=lambda: out.append(decide(client, item).status_code)),
                threading.Thread(target=lambda: out.append(
                    api(client, "PUT", "/contact", json={**CONTACT, "name": f"New Name {letter}"}).status_code))]
        [t.start() for t in both]
        [t.join() for t in both]
        assert 200 in out and len(out) == 2 and set(out) <= {200, 409} and shown(store) == []


def test_old_cards_and_codes_are_cleared(client, store, sent):
    approve(client, sent, 1)
    fill(client, sent, 2, {"name": "Second Person", "email": "two@example.com", "phone": "9876543211"},
         {"enrolment_number": "MAH/2/2012"})
    api(client, "POST", "/listing/submit", 2)
    assert store.tidy() == {"cards": 0, "codes": 0}
    with store._connection() as conn:
        conn.execute("UPDATE lr_id_cards SET uploaded_at = now() - interval '31 days'")
        conn.execute("UPDATE lr_codes SET created_at = now() - interval '25 hours'")
    assert store.tidy() == {"cards": 0, "codes": 4}                           # decided today; the other still waits
    with store._connection() as conn:
        conn.execute("UPDATE lr_lawyers SET decided_at = now() - interval '31 days' WHERE status = 'approved'")
    assert store.tidy() == {"cards": 1, "codes": 0}
    assert shown(store) == ["Asha Patil"]


def test_tables_can_be_made_by_several_processes_at_once():
    import psycopg
    name = f"lawyer_test_{uuid.uuid4().hex[:10]}"
    with psycopg.connect(URL, autocommit=True) as conn:
        conn.execute(f'CREATE SCHEMA "{name}"')
    stores, errors = [LawyerStore(URL, schema=name, max_size=1) for _ in range(4)], []

    def first_use(s):
        try:
            s.get_role("x")
        except Exception as e:
            errors.append(e)
    threads = [threading.Thread(target=first_use, args=(s,)) for s in stores]
    [t.start() for t in threads]
    [t.join() for t in threads]
    [s.close() for s in stores]
    with psycopg.connect(URL, autocommit=True) as conn:
        conn.execute(f'DROP SCHEMA "{name}" CASCADE')
    assert errors == []
