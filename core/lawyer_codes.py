"""One-time codes that show an email address and a phone number are real.

Email goes through the company mailbox (core/case_email.py), SMS through
SmartPing. In India an SMS is delivered only if its sender, its company and
its exact wording are registered with the operators, so the SMS text is the
registered template with the code put in, and nothing else.

A code is 6 digits, valid 5 minutes (the registered text says so), works once,
and dies after 5 wrong tries. The table holds a keyed hash
(``LAWYER_CODE_SECRET``), of the address too. Without that secret no code is
sent: a plain hash of 6 digits can be undone in a moment.

Logging rule: never a code, an email, a phone number or a provider's own words.
"""
from __future__ import annotations

import hashlib
import hmac
import html
import secrets
from email.headerregistry import Address
from email.message import EmailMessage
from email.utils import formatdate, make_msgid

from config import lawyer_listing as text
from core import settings as _settings
from core.case_email import ADDRESS_REFUSED, EmailNotSent, deliver, mailbox_ready
from core.lawyer_store import EMAIL, SMS, LawyerStore, StoreRefusal
from core.logger import get_logger

log = get_logger("LawyerCodes")

RESEND_GAP_S = 60
PER_HOUR = 5
MAX_TRIES = 5
SMS_TIMEOUT_S = 15


class CodeNotSent(Exception):
    """``str()`` is a reason code, and nothing else."""


def _setting(name: str) -> str:
    return str(getattr(_settings, name, "") or "")


def sms_ready() -> bool:
    return (all(_setting(f"SMARTPING_{n}") for n in ("USERNAME", "PASSWORD", "SENDER_ID", "ENTITY_ID",
                                                     "OTP_TEMPLATE_ID"))
            and _setting("SMARTPING_URL").startswith("https://") and "{otp}" in _sms_template())


def ready(channel: str) -> bool:
    return bool(_setting("LAWYER_CODE_SECRET")) and (mailbox_ready() if channel == EMAIL else sms_ready())


def _keyed_hash(*parts: str) -> str:
    return hmac.new(_setting("LAWYER_CODE_SECRET").encode(), "\x1f".join(parts).encode(), hashlib.sha256).hexdigest()


def _address_hash(channel: str, sent_to: str) -> str:
    return _keyed_hash("address", channel, sent_to.lower())


def _code_hash(user_id: str, channel: str, sent_to: str, code: str) -> str:
    return _keyed_hash("code", user_id, channel, sent_to.lower(), code)


# --------------------------------------------------------------- the messages

def build_code_email(to: str, code: str) -> EmailMessage:
    body = text.CODE_EMAIL_TEXT.format(otp=code, minutes=text.CODE_MINUTES)
    sender = _setting("CASE_EMAIL_USER")                       # Outlook refuses any other address
    msg = EmailMessage()
    msg["Subject"] = text.CODE_EMAIL_SUBJECT
    msg["From"] = Address(text.CODE_EMAIL_SENDER, addr_spec=sender)
    msg["To"] = to
    msg["Date"] = formatdate()
    msg["Message-ID"] = make_msgid(domain=sender.rpartition("@")[2])
    msg["Auto-Submitted"] = "auto-generated"
    msg.set_content(f"{body}\n\n{text.CODE_EMAIL_IGNORE}\n")
    shown = html.escape(body).replace(code, f'<b style="font-size:20px;letter-spacing:2px">{code}</b>')
    msg.add_alternative(
        '<!doctype html><html><body style="margin:0;background:#ffffff"><div style="max-width:560px;margin:0 auto;'
        'padding:24px 20px;font-family:Arial,sans-serif;font-size:16px;line-height:1.6;color:#222222">'
        f'<p>{shown}</p><p style="font-size:14px;color:#555555">{html.escape(text.CODE_EMAIL_IGNORE)}</p>'
        "</div></body></html>", subtype="html")
    return msg


def send_email_code(to: str, code: str) -> None:
    try:
        deliver(build_code_email(to, code))
    except EmailNotSent as e:
        raise CodeNotSent("address_refused" if str(e) == ADDRESS_REFUSED else "service_error") from None


def _sms_template() -> str:
    return _setting("SMARTPING_OTP_TEMPLATE") or text.CODE_SMS_TEMPLATE


def _sms_accepted(http_status: int, body: object) -> bool:
    """SmartPing answers a taken message with a transaction id and the state
    SUBMIT_ACCEPTED. Anything else is a failure: better a "try again" than a
    person waiting for a code that never left."""
    return (200 <= http_status < 300 and isinstance(body, dict) and bool(body.get("transactionId"))
            and str(body.get("state") or "SUBMIT_ACCEPTED").upper() == "SUBMIT_ACCEPTED")


def send_sms_code(to: str, code: str) -> None:
    """``to`` is +91 and ten digits. The fields go in the request body, never
    in the address, which servers and proxies write to their logs."""
    import httpx
    fields = {
        "username": _setting("SMARTPING_USERNAME"), "password": _setting("SMARTPING_PASSWORD"),
        "unicode": "false", "from": _setting("SMARTPING_SENDER_ID"), "to": to.lstrip("+"),
        "text": _sms_template().replace("{otp}", code),
        "dltContentId": _setting("SMARTPING_OTP_TEMPLATE_ID"),
        "dltPrincipalEntityId": _setting("SMARTPING_ENTITY_ID"),
    }
    try:
        with httpx.Client(timeout=SMS_TIMEOUT_S, follow_redirects=False) as client:
            r = client.post(_setting("SMARTPING_URL"), data=fields)
        try:
            body = r.json()
        except ValueError:
            body = None
    except httpx.HTTPError as e:
        log.warning("SMS service not reached", error=type(e).__name__)
        raise CodeNotSent("service_error") from None
    if not _sms_accepted(r.status_code, body):
        state = body.get("state") if isinstance(body, dict) else None
        log.warning("SMS code not accepted", http=r.status_code, state=str(state)[:40],
                    fields=sorted(body)[:10] if isinstance(body, dict) else None)
        raise CodeNotSent("service_error")


# --------------------------------------------------------------- send, check

def _address(store: LawyerStore, user_id: str, channel: str) -> str:
    me = store.get_me(user_id)
    if me is None:
        raise StoreRefusal("role_not_answered")
    sent_to = me["email"] if channel == EMAIL else me["phone"]
    if not sent_to:
        raise StoreRefusal("contact_missing")
    if me["email_confirmed_at" if channel == EMAIL else "phone_confirmed_at"]:
        raise StoreRefusal("already_confirmed")
    return sent_to


def send_code(store: LawyerStore, user_id: str, channel: str) -> None:
    """A new code to the address on file. Blocking: call it in a thread."""
    if not ready(channel):
        log.error("Code asked for, but the service is not set up", channel=channel)
        raise CodeNotSent("not_set_up")
    sent_to = _address(store, user_id, channel)
    code = f"{secrets.randbelow(1_000_000):06d}"
    code_id = store.reserve_code(
        user_id=user_id, channel=channel, sent_to_hash=_address_hash(channel, sent_to),
        code_hash=_code_hash(user_id, channel, sent_to, code), valid_s=text.CODE_MINUTES * 60, gap_s=RESEND_GAP_S,
        per_hour=PER_HOUR, per_day_all=int(getattr(_settings, "LAWYER_SMS_DAILY_MAX", 0)) if channel == SMS else 0)
    try:
        (send_email_code if channel == EMAIL else send_sms_code)(sent_to, code)
    except CodeNotSent:
        store.code_not_sent(code_id)
        raise
    log.info("Code sent", user=user_id[:8], channel=channel)


def check_code(store: LawyerStore, user_id: str, channel: str, code: str) -> None:
    if not _setting("LAWYER_CODE_SECRET"):
        raise CodeNotSent("not_set_up")
    sent_to = _address(store, user_id, channel)
    store.check_code(user_id=user_id, channel=channel, sent_to=sent_to, sent_to_hash=_address_hash(channel, sent_to),
                     code_hash=_code_hash(user_id, channel, sent_to, code), max_tries=MAX_TRIES)
    log.info("Address confirmed", user=user_id[:8], channel=channel)
