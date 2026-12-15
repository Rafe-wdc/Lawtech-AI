"""The client's email and phone on a case, and "Send link": the upload link
goes to the client by email. The mail server is a fake smtplib here; limits
under real SQL are in tests/test_case_store_pg_links.py."""
from __future__ import annotations

import logging
import re
import smtplib
from datetime import timedelta

import pytest

from core import case_email
from core import settings as _settings
from core.case_email import build_link_email, email_ready, missing_settings
from tests.case_support import FakeCaseS3, FakeCaseStore, auth_headers, enable_feature, make_client
from tests.test_case_client_upload import Env, _code

U1, U2 = auth_headers("u1"), auth_headers("u2")
TO = "r.sharma@example.com"
SETTINGS = {
    "CASE_CLIENT_EMAIL_ENABLED": True, "CASE_CLIENT_UPLOAD_PAGE_URL": "https://app.example.com/upload",
    "CASE_EMAIL_USER": "hello@example.com", "CASE_EMAIL_PASSWORD": "SMTP-SECRET",
}


class FakeSmtp:
    """Stands in for ``smtplib.SMTP`` and records what a server would see."""
    made: list["FakeSmtp"] = []
    fail: dict[str, Exception] = {}

    def __init__(self, host, port, timeout=None):
        self.host, self.port, self.steps, self.sent = host, port, [], []
        self._step("connect")
        FakeSmtp.made.append(self)

    def _step(self, name):
        self.steps.append(name)
        if name in FakeSmtp.fail:
            raise FakeSmtp.fail[name]

    def starttls(self, context=None):
        assert context.check_hostname and context.verify_mode.name == "CERT_REQUIRED"
        self._step("tls")

    def login(self, user, password):
        assert (user, password) == ("hello@example.com", "SMTP-SECRET")
        self._step("login")

    def send_message(self, msg):
        self._step("send")
        self.sent.append(msg)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self._step("quit")


@pytest.fixture
def env(monkeypatch):
    enable_feature(monkeypatch)
    for k, v in SETTINGS.items():
        monkeypatch.setattr(_settings, k, v, raising=False)
    FakeSmtp.made, FakeSmtp.fail = [], {}
    monkeypatch.setattr(case_email.smtplib, "SMTP", FakeSmtp)
    store, s3 = FakeCaseStore(), FakeCaseS3()
    return Env(make_client(store, s3), store, s3)


def _send(env, cid, headers=U1, **body):
    return env.client.post(f"/pyapi/cases/{cid}/upload-link/send", headers=headers, json=body)


def _mails() -> list:
    return [m for s in FakeSmtp.made for m in s.sent]


def _parts(msg) -> tuple[str, str]:
    return msg.get_body(("plain",)).get_content(), msg.get_body(("html",)).get_content()


def _code_in(msg) -> str:
    found = set(re.findall(r"https://app\.example\.com/upload#([A-Za-z0-9_-]{43})", "".join(_parts(msg))))
    assert len(found) == 1
    return found.pop()


# ------------------------------------------------------- email and phone on a case

def test_both_fields_are_optional_and_can_be_changed_and_cleared(env):
    cid = env.case()
    got = env.client.get(f"/pyapi/cases/{cid}", headers=U1).json()
    assert got["client_email"] == "" and got["client_phone"] == ""
    r = env.client.patch(f"/pyapi/cases/{cid}", headers=U1,
                         json={"client_email": " R.Sharma@Example.COM ", "client_phone": "98765 43210"})
    assert r.json()["client_email"] == "R.Sharma@example.com" and r.json()["client_phone"] == "+919876543210"
    assert env.store.audit[-1]["object_id"] == "client_email,client_phone"                      # names of fields only
    r = env.client.patch(f"/pyapi/cases/{cid}", headers=U1, json={"client_email": "", "client_phone": ""})
    assert r.json()["client_email"] == "" and r.json()["client_phone"] == ""


@pytest.mark.parametrize("typed,stored", [
    ("9876543210", "+919876543210"), ("09876543210", "+919876543210"), ("919876543210", "+919876543210"),
    ("+91 98765-43210", "+919876543210"), ("0091 9876543210", "+919876543210"), ("९८७६५ ४३२१०", "+919876543210"),
    ("+44 20 7946 0958", "+442079460958"), ("\u202a+91 98765 43210\u202c", "+919876543210"),
    ("  ", ""),
])
def test_a_phone_number_is_kept_in_one_form(env, typed, stored):
    assert env.client.get(f"/pyapi/cases/{env.case(client_phone=typed)}", headers=U1).json()["client_phone"] == stored


@pytest.mark.parametrize("field,value", [
    ("client_phone", "12345"), ("client_phone", "1234567890"), ("client_phone", "+91 12345 67890"),
    ("client_phone", "98765 4321x"), ("client_phone", "+" + "9" * 16), ("client_phone", "02212345678"),
    ("client_email", "sharma"), ("client_email", "a@b"), ("client_email", "a@x.com, b@y.com"),
    ("client_email", "a@x.com\nBcc: b@y.com"), ("client_email", "R <a@x.com>"), ("client_email", "a..b@x.com"),
    ("client_email", "a" * 65 + "@x.com"), ("client_email", "a@" + "x" * 250 + ".com"), ("client_email", "é@x.com"),
])
def test_a_wrong_email_or_phone_is_refused(env, field, value):
    r = env.client.post("/pyapi/cases", headers=U1, json={"title": "t", field: value})
    assert r.status_code == 422 and [e["loc"][-1] for e in r.json()["detail"]] == [field]
    assert value not in r.json()["detail"][0]["msg"]
    assert env.client.patch(f"/pyapi/cases/{env.case()}", headers=U1, json={field: value}).status_code == 422


def test_neither_reaches_the_model():
    from core.case_brief_prompt import build_prompt
    import inspect
    source = inspect.getsource(inspect.getmodule(build_prompt))
    assert "client_email" not in source and "client_phone" not in source and '"client_name"' in source


# -------------------------------------------------------------------- Send link

def test_the_client_gets_a_link_that_works(env):
    cid = env.case(client_email=TO)
    r = _send(env, cid, from_name="Adv. S. Rao")
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["sent_to"] == TO and body["sent_at"] and body["send_error"] is None and body["state"] == "active"
    assert r.headers["cache-control"] == "no-store"
    (mail,) = _mails()
    assert mail["To"] == TO and mail["From"] == '"Adv. S. Rao via Lawttorney" <hello@example.com>'
    assert mail["Subject"] == "Adv. S. Rao has asked for your documents"
    code = _code_in(mail)
    assert code == body["code"]                                             # "Copy link" gives the same link
    assert env.page(code).json()["from_name"] == "Adv. S. Rao"
    env.agree(code)
    assert env.send(cid, code)["status"] == "received"
    seen = env.client.get(f"/pyapi/cases/{cid}/upload-link", headers=U1).json()
    assert seen["sent_to"] == TO and seen["first_opened_at"] and seen["files_received"] == 1 and "code" not in seen
    (server,) = FakeSmtp.made
    assert (server.host, server.port) == ("smtp.office365.com", 587)
    assert server.steps == ["connect", "tls", "login", "send", "quit"]       # no password before encryption


def test_the_email_says_nothing_about_the_case(env):
    cid = env.case(client_email=TO, client_phone="9876543210")
    assert _send(env, cid, from_name="Adv. S. Rao").status_code == 201
    text = "".join(_parts(_mails()[0])) + str(_mails()[0]["Subject"])
    for secret in (cid, "Sharma v.", "R. Sharma", "Mehta", "cheque", "98765", "u1"):
        assert secret not in text
    assert "Adv. S. Rao यांनी" in text and "14 days" in text and "14 दिवस" in text


def test_the_client_never_sees_the_address_on_the_page(env):
    code = _send(env, env.case(client_email=TO)).json()["code"]
    assert TO not in env.page(code).text and "sent_to" not in env.page(code).json()


def test_an_address_typed_in_the_pop_up_is_used_and_saved(env):
    cid = env.case()
    r = _send(env, cid)
    assert r.status_code == 422 and _code(r) == "email_required" and not env.store.links
    assert _send(env, cid, email="not an email").status_code == 422
    assert _send(env, cid, email=TO).json()["sent_to"] == TO
    assert env.client.get(f"/pyapi/cases/{cid}", headers=U1).json()["client_email"] == TO


def test_an_address_the_mail_service_refuses_does_not_replace_the_good_one(env):
    cid = env.case(client_email=TO)
    FakeSmtp.fail = {"send": smtplib.SMTPRecipientsRefused({"typo@example.com": (550, b"no such user")})}
    assert _code(_send(env, cid, email="typo@example.com")) == "email_refused"
    assert env.client.get(f"/pyapi/cases/{cid}", headers=U1).json()["client_email"] == TO


def test_sending_again_ends_the_link_sent_before(env):
    cid = env.case(client_email=TO)
    old = _send(env, cid).json()["code"]
    r = _send(env, cid)
    assert r.status_code == 409 and _code(r) == "just_sent"                 # a double click
    assert env.page(old).status_code == 200 and len(_mails()) == 1
    env.store.links[0]["created_at"] -= timedelta(seconds=61)
    new = _send(env, cid).json()["code"]
    assert _code(env.page(old)) == "link_off" and env.page(new).status_code == 200


def test_a_wrong_address_can_be_put_right_at_once(env):
    cid = env.case(client_email="r.sharmaa@example.com")
    wrong = _send(env, cid).json()["code"]
    right = _send(env, cid, email=TO)
    assert right.status_code == 201 and _code(env.page(wrong)) == "link_off"
    assert [m["To"] for m in _mails()] == ["r.sharmaa@example.com", TO]


@pytest.mark.parametrize("step,exc,http,code,kept", [
    ("send", smtplib.SMTPRecipientsRefused({TO: (550, b"no such user " + TO.encode())}), 422, "email_refused", "address_refused"),
    ("send", smtplib.SMTPRecipientsRefused({TO: (451, b"try later")}), 503, "email_not_sent", "mail_service_error"),
    ("send", smtplib.SMTPDataError(554, b"Message rejected " + TO.encode()), 503, "email_not_sent", "mail_service_error"),
    ("login", smtplib.SMTPAuthenticationError(535, b"bad password"), 503, "email_not_sent", "mail_service_error"),
    ("tls", smtplib.SMTPNotSupportedError("no TLS here"), 503, "email_not_sent", "mail_service_error"),
    ("connect", TimeoutError(), 503, "email_not_sent", "mail_service_error"),
    ("connect", ConnectionRefusedError(), 503, "email_not_sent", "mail_service_error"),
])
def test_a_failed_email_is_never_reported_as_sent(env, step, exc, http, code, kept):
    cid = env.case(client_email=TO)
    FakeSmtp.fail = {step: exc}
    r = _send(env, cid)
    assert r.status_code == http and _code(r) == code and TO not in r.text and not _mails()
    seen = env.client.get(f"/pyapi/cases/{cid}/upload-link", headers=U1).json()
    assert seen["sent_at"] is None and seen["send_error"] == kept and seen["sent_to"] == TO
    assert env.store.audit[-1]["object_id"] == f"{seen['link_id']}:{kept}"
    FakeSmtp.fail = {}
    assert _send(env, cid).status_code == 201                               # no waiting after a failure


def test_a_failed_goodbye_is_still_a_sent_email(env):
    FakeSmtp.fail = {"quit": smtplib.SMTPServerDisconnected("gone")}
    assert _send(env, env.case(client_email=TO)).status_code == 201 and len(_mails()) == 1


def test_daily_limits(env, monkeypatch):
    from tests import case_support
    monkeypatch.setattr(case_support, "LINK_EMAILS_PER_CASE", 2)
    monkeypatch.setattr(case_support, "LINK_EMAILS_PER_OWNER", 3)
    a, b, c = (env.case(client_email=TO) for _ in range(3))
    assert _send(env, a, email="x1@example.com").status_code == 201 and _send(env, a, email="x2@example.com").status_code == 201
    r = _send(env, a, email="x3@example.com")
    assert r.status_code == 429 and _code(r) == "email_limit"
    assert env.client.get(f"/pyapi/cases/{a}", headers=U1).json()["client_email"] == "x2@example.com"
    assert _send(env, b).status_code == 201 and _send(env, c).status_code == 429
    assert env.client.post(f"/pyapi/cases/{c}/upload-link", headers=U1, json={}).status_code == 201       # copying still works


def test_only_the_owner_of_an_active_case_can_send(env):
    cid = env.case(client_email=TO)
    assert _send(env, cid, headers=U2).status_code == 404 and _send(env, "not-a-case").status_code == 404
    assert env.client.post(f"/pyapi/cases/{cid}/upload-link/send", json={}).status_code == 401
    env.client.patch(f"/pyapi/cases/{cid}", headers=U1, json={"status": "archived"})
    assert _code(_send(env, cid, email="new@example.com")) == "case_not_active"
    assert env.client.get(f"/pyapi/cases/{cid}", headers=U1).json()["client_email"] == TO and not FakeSmtp.made


# ------------------------------------------------------------- switch and settings

def _offers_email(env) -> bool:
    return env.client.get("/pyapi/cases/meta", headers=U1).json()["limits"]["client_upload"]["email"]


@pytest.mark.parametrize("name,value", [
    ("CASE_CLIENT_EMAIL_ENABLED", False), ("CASE_EMAIL_USER", ""), ("CASE_EMAIL_PASSWORD", ""),
    ("CASE_EMAIL_USER", "Lawttorney"), ("CASE_CLIENT_UPLOAD_PAGE_URL", ""),
    ("CASE_CLIENT_UPLOAD_PAGE_URL", "http://app.example.com/upload"),
    ("CASE_CLIENT_UPLOAD_PAGE_URL", "https://app.example.com/#/upload"),
])
def test_off_or_half_set_up_means_copy_the_link(env, monkeypatch, name, value):
    cid = env.case(client_email=TO)
    assert email_ready() and _offers_email(env) is True
    monkeypatch.setattr(_settings, name, value)
    assert not email_ready() and _offers_email(env) is False
    assert name in missing_settings() or value is False
    live = env.link(cid)["code"]
    r = _send(env, cid)
    assert r.status_code == 503 and _code(r) == "email_off" and env.page(live).status_code == 200      # nothing was ended


def test_no_email_when_client_upload_itself_is_off(env, monkeypatch):
    cid = env.case(client_email=TO)
    monkeypatch.setattr(_settings, "CASE_CLIENT_UPLOAD_ENABLED", False)
    assert _code(_send(env, cid)) == "client_upload_off" and not FakeSmtp.made


# ----------------------------------------------------------------- the email itself

def _mail(env, name):
    return build_link_email(to=TO, code="c" * 43, from_name=name, days=14)


def test_a_name_cannot_change_the_email(env):
    m = _mail(env, '<a href="https://evil.example">Rao</a> & Co {code}')
    plain, page = _parts(m)
    assert "<a href=\"https://evil" not in page and "&lt;a href=" in page and "&amp; Co {code}" in page
    m = _mail(env, "Rao\u202emoc.live\x00\r\nBcc: x@y.com")
    assert m["Bcc"] is None and m["Subject"] == "Raomoc.liveBcc: x@y.com has asked for your documents"
    assert "क्\u200dष" in "".join(_parts(_mail(env, "क्\u200dष")))                        # joiners that Marathi needs


def test_a_reply_goes_to_the_lawyer_but_the_sender_stays_ours(env):
    cid = env.case(client_email=TO)
    assert _send(env, cid, from_name="अॅड. एस. राव", reply_to="Rao@Gmail.com").status_code == 201
    (m,) = _mails()
    assert m["Reply-To"] == "Rao@gmail.com"
    assert m["From"].addresses[0].addr_spec == "hello@example.com"
    assert m["From"].addresses[0].display_name == "अॅड. एस. राव via Lawttorney"
    plain = _parts(m)[0]
    assert "Your reply goes to your advocate" in plain and "वकिलांना मिळेल" in plain and "not read" not in plain
    assert "gmail" not in repr(env.store.links) + repr(env.store.cases) + repr(env.store.audit)            # not kept
    m = _mail(env, "Adv. S. Rao")
    assert m["Reply-To"] is None and "Replies to this email are not read" in _parts(m)[0]
    assert _send(env, cid, email="x@example.com", reply_to="rao@gmail.com, all@x.com").status_code == 422


def test_no_name_reads_as_your_advocate(env):
    m = _mail(env, "  ")
    assert m["From"] == "Lawttorney <hello@example.com>"
    assert m["Subject"] == "Your advocate has asked for your documents"
    assert "तुमच्या वकिलांनी" in _parts(m)[0] and "{" not in _parts(m)[0]


def test_the_server_name_is_not_shown(env):
    m = _mail(env, "Adv. S. Rao")
    assert m["Message-ID"].endswith("@example.com>") and m["Auto-Submitted"] == "auto-generated"
    assert bytes(m)                                                         # serialises, Marathi and all


def test_nothing_private_is_logged(env):
    from core import case_store
    lines: list[str] = []

    class Cap(logging.Handler):
        def emit(self, record):
            lines.append(record.getMessage() + repr(record.__dict__))
    cap = Cap()
    loggers = [logging.getLogger(m.log._logger.name) for m in (case_email, case_store)]
    for lg in loggers:
        lg.addHandler(cap)
        lg.setLevel(logging.DEBUG)
    try:
        FakeSmtp.fail = {"send": smtplib.SMTPRecipientsRefused({TO: (550, b"unknown " + TO.encode())})}
        _send(env, env.case(client_email=TO))
        FakeSmtp.fail = {"login": smtplib.SMTPAuthenticationError(535, b"SMTP-SECRET rejected")}
        _send(env, env.case(client_email=TO))
    finally:
        for lg in loggers:
            lg.removeHandler(cap)
    text = "\n".join(lines)
    assert len(lines) == 2 and "550" in text and "535" in text
    assert "sharma" not in text.lower() and "SMTP-SECRET" not in text and TO not in repr(env.store.audit)
