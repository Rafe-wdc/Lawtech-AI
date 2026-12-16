"""What leaves the server (the email and the SMS), what chat learns about the
user's role, and the search on approved lawyers. No database, no network."""
from __future__ import annotations

import asyncio
import logging
import time
from datetime import date
from types import SimpleNamespace

import httpx
import pytest

from config import lawyer_listing as text
from core import case_email, lawyer_codes, lawyer_directory, lawyer_identity, lawyer_store, settings as _settings
from core.chat_runner import ChatRunnerInputs, _role_question
from core.jwt_auth import mint_hs256
from core.lawyer_codes import CodeNotSent
from core.user_role import ROLE_NO_LOGIN

SECRET = "lawyer-test-secret-not-for-prod"
SMS = {"SMARTPING_URL": "https://sms.example/send", "SMARTPING_USERNAME": "sms-user", "SMARTPING_PASSWORD": "sms-pass",
       "SMARTPING_SENDER_ID": "SENDER", "SMARTPING_ENTITY_ID": "111", "SMARTPING_OTP_TEMPLATE_ID": "222",
       "SMARTPING_OTP_TEMPLATE": "Your code is {otp}. {not a field} - Us"}
PHONE, CODE = "+919876543210", "048213"


def put_settings(monkeypatch, values: dict):
    for name, value in values.items():
        monkeypatch.setattr(_settings, name, value, raising=False)


@pytest.fixture
def smartping(monkeypatch):
    put_settings(monkeypatch, SMS)
    box = SimpleNamespace(requests=[], reply=lambda request: httpx.Response(
        200, json={"transactionId": 7, "state": "SUBMIT_ACCEPTED", "description": "ok"}))

    def handle(request: httpx.Request) -> httpx.Response:
        box.requests.append(request)
        return box.reply(request)
    real = httpx.Client
    monkeypatch.setattr(httpx, "Client", lambda **kw: real(transport=httpx.MockTransport(handle), **kw))
    return box


# --------------------------------------------------------------------------- SMS

def test_sms_is_the_registered_text_and_nothing_private_is_in_the_address(smartping):
    lawyer_codes.send_sms_code(PHONE, CODE)
    request, = smartping.requests
    assert request.method == "POST" and str(request.url) == SMS["SMARTPING_URL"]
    assert dict(httpx.QueryParams(request.content.decode())) == {
        "username": "sms-user", "password": "sms-pass", "unicode": "false", "from": "SENDER", "to": "919876543210",
        "text": f"Your code is {CODE}. {{not a field}} - Us", "dltContentId": "222", "dltPrincipalEntityId": "111"}


def test_our_copy_of_the_sms_text_promises_what_the_code_does():
    assert f"valid for {text.CODE_MINUTES} minutes" in text.CODE_SMS_TEMPLATE and "{otp}" in text.CODE_SMS_TEMPLATE


@pytest.mark.parametrize("reply", [
    httpx.Response(401, json={"title": "Unauthorized"}), httpx.Response(500, text="oops"), httpx.Response(200, text="<html>"),
    httpx.Response(200, json=[]), httpx.Response(200, json={"state": "SUBMIT_ACCEPTED"}), httpx.Response(302),
    httpx.Response(200, json={"transactionId": 7, "state": "INVALID_TEMPLATE", "description": f"to {PHONE}"})])
def test_anything_but_a_clear_yes_is_a_failure(smartping, reply, caplog):
    smartping.reply = lambda request: reply
    with caplog.at_level(logging.DEBUG), pytest.raises(CodeNotSent, match="service_error"):
        lawyer_codes.send_sms_code(PHONE, CODE)
    assert not any(secret in caplog.text for secret in (CODE, PHONE[3:], "sms-pass"))


def test_sms_service_not_reached(smartping):
    def down(request):
        raise httpx.ConnectTimeout("no answer")
    smartping.reply = down
    with pytest.raises(CodeNotSent, match="service_error"):
        lawyer_codes.send_sms_code(PHONE, CODE)


@pytest.mark.parametrize("missing", ["USERNAME", "PASSWORD", "SENDER_ID", "ENTITY_ID", "OTP_TEMPLATE_ID"])
def test_sms_is_ready_only_with_every_setting(monkeypatch, missing):
    put_settings(monkeypatch, {**SMS, "LAWYER_CODE_SECRET": "x"})
    assert lawyer_codes.ready("sms")
    monkeypatch.setattr(_settings, f"SMARTPING_{missing}", "")
    assert not lawyer_codes.ready("sms")


def test_no_code_without_the_secret(monkeypatch):
    put_settings(monkeypatch, {**SMS, "LAWYER_CODE_SECRET": ""})
    assert not lawyer_codes.ready("sms")
    for act in (lambda: lawyer_codes.send_code(None, "1", "sms"), lambda: lawyer_codes.check_code(None, "1", "sms", CODE)):
        with pytest.raises(CodeNotSent, match="not_set_up"):
            act()


# ------------------------------------------------------------------------- email

def test_email_goes_from_our_mailbox_with_the_code(monkeypatch):
    put_settings(monkeypatch, {"CASE_EMAIL_USER": "box@example.com", "CASE_EMAIL_PASSWORD": "pw", "LAWYER_CODE_SECRET": "x"})
    box = []
    monkeypatch.setattr(lawyer_codes, "deliver", box.append)
    assert lawyer_codes.ready("email")                       # the client upload page is not needed for this
    lawyer_codes.send_email_code("asha@example.com", CODE)
    msg, = box
    plain, page = (part.get_content() for part in msg.iter_parts())
    assert msg["To"] == "asha@example.com" and msg["From"] == "Lawttorney <box@example.com>"
    assert CODE not in msg["Subject"]                        # phones show subjects on a locked screen
    assert CODE in plain and CODE in page and "valid for 5 minutes" in plain


@pytest.mark.parametrize("why, says", [(case_email.ADDRESS_REFUSED, "address_refused"),
                                       (case_email.SERVICE_ERROR, "service_error")])
def test_email_failures(monkeypatch, why, says):
    put_settings(monkeypatch, {"CASE_EMAIL_USER": "box@example.com"})

    def refuse(msg):
        raise case_email.EmailNotSent(why)
    monkeypatch.setattr(lawyer_codes, "deliver", refuse)
    with pytest.raises(CodeNotSent, match=says):
        lawyer_codes.send_email_code("asha@example.com", CODE)


# --------------------------------------------------------- what chat learns (role)

class Roles:
    def __init__(self, role=None, slow_s: float = 0, error: Exception | None = None):
        self.role, self.slow_s, self.error, self.asked = role, slow_s, error, []

    def get_role(self, user_id):
        self.asked.append(user_id)
        time.sleep(self.slow_s)
        if self.error:
            raise self.error
        return self.role


@pytest.fixture
def db_mode(monkeypatch):
    put_settings(monkeypatch, {"CASE_AUTH_MODE": "jwt", "CASE_JWT_SECRET": SECRET})
    monkeypatch.setenv("LAWYER_DIRECTORY", "db")
    monkeypatch.setenv("USER_ROLE_QUESTION", "1")

    def use(store):
        monkeypatch.setattr(lawyer_store, "get_lawyer_store", lambda: store)
        return store
    return use


def request_from(user: int | None = None, ttl: int = 600):
    if user is None:
        return SimpleNamespace(headers={})
    now = int(time.time())
    token = mint_hs256({"userId": user, "username": f"u{user}@example.com", "iat": now, "exp": now + ttl}, SECRET)
    return SimpleNamespace(headers={"Authorization": f"Bearer {token}"})


def role_for(request, sent_role=None):
    return asyncio.run(lawyer_identity.role_for_chat(request, sent_role))


def question(role, query="Cheque bounced, what can I do?"):
    return _role_question(ChatRunnerInputs(agent_graph=None, query=query, thread_id="t", is_first_turn=True,
                                           endpoint_name="test", user_role=role))


@pytest.mark.parametrize("saved, asks", [("lawyer", False), ("non_lawyer", False), (None, True)])
def test_signed_in_user_is_asked_once(db_mode, saved, asks):
    store = db_mode(Roles(saved))
    role = role_for(request_from(7), "lawyer" if saved is None else None)     # what the app sends does not count
    assert role == saved and store.asked == ["7"]
    event = question(role)
    assert bool(event) is asks
    if event:
        assert event["data"]["if_lawyer"] == text.LISTING_CARD


@pytest.mark.parametrize("request_", [request_from(), request_from(7, ttl=-3600),
                                      SimpleNamespace(headers={"Authorization": "Bearer nonsense"})])
def test_nobody_is_asked_without_a_valid_sign_in(db_mode, request_):
    store = db_mode(Roles("lawyer"))
    assert role_for(request_, "non_lawyer") == ROLE_NO_LOGIN and store.asked == []
    assert question(ROLE_NO_LOGIN) is None


def test_a_slow_or_broken_lookup_does_not_hold_the_answer_up(db_mode, monkeypatch):
    db_mode(Roles(error=RuntimeError("database away")))
    assert role_for(request_from(7)) == ROLE_NO_LOGIN
    monkeypatch.setattr(lawyer_identity, "CHAT_LOOKUP_S", 0.05)
    db_mode(Roles("lawyer", slow_s=0.4))

    async def timed():
        begun = time.perf_counter()
        role = await lawyer_identity.role_for_chat(request_from(7), None)
        return role, time.perf_counter() - begun
    role, took = asyncio.run(timed())
    assert role == ROLE_NO_LOGIN and took < 0.3


def test_nothing_is_looked_up_while_the_feature_is_off(db_mode, monkeypatch):
    store = db_mode(Roles("lawyer"))
    monkeypatch.delenv("USER_ROLE_QUESTION")
    assert role_for(request_from(7), "non_lawyer") == "non_lawyer"
    monkeypatch.setenv("USER_ROLE_QUESTION", "1")
    monkeypatch.setenv("LAWYER_DIRECTORY", "mock")
    assert role_for(request_from(7), "non_lawyer") == "non_lawyer" and store.asked == []
    assert "if_lawyer" not in question(None)["data"]          # no list of our own to join


# ------------------------------------------------------------ approved lawyers

def row(n: int, pin="411004", year=2012) -> dict:
    return {"public_id": f"id-{n}", "name": f"Lawyer {n}", "case_types": ["family"], "languages": ["mr", "en"],
            "office_pin_code": pin, "office_city": "Pune", "bar_council": "maharashtra_goa", "enrolment_year": year,
            "top_cases": [{"title": "A v. B", "court": "Bombay High Court", "case_number": "WP 1/2019", "year": 2019}]}


def reach(ids, gone=()) -> dict:
    return {i: {"phone": "+919876543210", "email": f"{i}@example.com", "photo": b"jpeg"} for i in ids if i not in gone}


def test_search_on_approved_lawyers(db_mode):
    calls = []
    db_mode(SimpleNamespace(find_approved=lambda case_type, area: calls.append((case_type, area)) or [row(1), row(2, "411001")],
                            contacts=reach))
    ask = lawyer_directory.RecommendRequest(case_type="family", pin_code="411001")
    reply = lawyer_directory.recommend(ask)
    assert calls == [("family", "41")] and reply.mock is False
    first = reply.lawyers[0].model_dump()
    assert (first["name"], first["nearness"]) == ("Lawyer 2", "same_pin_code")
    assert first["enrolled_since"] == 2012 and first["bar_council"] == "Maharashtra and Goa"
    assert first["languages"] == ["Marathi", "English"]
    assert (first["phone"], first["email"]) == ("+919876543210", "id-2@example.com")
    assert first["photo"] == "data:image/jpeg;base64,anBlZw=="
    assert not {"enrolment_number", "pin_code", "user_id"} & set(first)
    lawyer_directory.recommend(lawyer_directory.RecommendRequest(case_type="other", pin_code="411001"))
    assert calls[-1] == (None, "41")


def test_lawyer_who_left_a_moment_ago_is_not_shown(db_mode):
    db_mode(SimpleNamespace(find_approved=lambda case_type, area: [row(1), row(2)],
                            contacts=lambda ids: reach(ids, gone=("id-1",))))
    reply = lawyer_directory.recommend(lawyer_directory.RecommendRequest(case_type="family", pin_code="411001"))
    assert [l.id for l in reply.lawyers] == ["id-2"]


def test_one_person_cannot_collect_the_whole_list(db_mode):
    """The replies carry phone numbers: 30 searches an hour each."""
    from fastapi.testclient import TestClient
    from core.auth import require_user_key
    from core.gateway import app
    db_mode(SimpleNamespace(find_approved=lambda case_type, area: [], contacts=reach))
    app.dependency_overrides[require_user_key] = lambda: None
    try:
        client = TestClient(app)
        ask = lambda user: client.post("/pyapi/lawyers/recommend", headers=request_from(user).headers,  # noqa: E731
                                       json={"case_type": "family", "pin_code": "411001"}).status_code
        first = request_from(901).headers
        codes = [client.post("/pyapi/lawyers/recommend", headers=first,
                             json={"case_type": "family", "pin_code": "411001"}).status_code for _ in range(31)]
        assert codes == [200] * 30 + [429]
        assert ask(902) == 200
    finally:
        app.dependency_overrides.pop(require_user_key, None)


@pytest.mark.parametrize("switch, seen", [(None, 0), ("0", 0), ("1", 1)])
def test_past_cases_reach_users_only_with_their_own_switch(db_mode, monkeypatch, switch, seen):
    """Rule 36 does not list past cases among what an advocate may put online."""
    monkeypatch.delenv("LAWYER_SHOW_CASES", raising=False)
    if switch:
        monkeypatch.setenv("LAWYER_SHOW_CASES", switch)
    db_mode(SimpleNamespace(find_approved=lambda case_type, area: [row(1)], contacts=reach))
    reply = lawyer_directory.recommend(lawyer_directory.RecommendRequest(case_type="family", pin_code="411001"))
    assert len(reply.lawyers[0].top_cases) == seen


def test_lawyers_equally_near_take_turns(db_mode):
    lawyers = [lawyer_directory.Lawyer(id=f"id-{n}", name=f"L{n}", practice_areas=["family"], pin_code="411001",
                                       city="Pune", enrolled_since=1990 + n, verified=True, consent=True) for n in range(8)]

    def order(day, given=lawyers):
        return [x.id for x in lawyer_directory.find_lawyers(given, "family", "411001", day=date(2027, 1, day))]
    assert order(1) == order(1, lawyers[::-1])                # the same all day, whatever order the database gives
    firsts = [order(day)[0] for day in range(1, 29)]
    assert len(set(firsts)) >= 5 and len({i for day in range(1, 29) for i in order(day)}) == 8
