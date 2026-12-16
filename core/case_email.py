"""Emails the client their upload link ("Send link").

The lawyer clicks; the link goes from our address to the client's. The text is
in ``config/case_client_email.py``. One Lawttorney mailbox on Outlook (Microsoft
365) does the sending, with its app password; the connection is always encrypted.
Microsoft switches that kind of login off by default at the end of December 2026
(an administrator can switch it back on) and will name its last day in the second
half of 2027: ``LinkMailer`` is the only thing to replace then.

Off unless ``CASE_CLIENT_EMAIL_ENABLED`` is on **and** every setting is there
(``missing_settings``). The lawyer can then still copy the link.

The sender is our address under the lawyer's name ("Adv. S. Rao via
Lawttorney"), and a reply goes to the lawyer's own address when the app gives
one. It cannot come *from* that address: mail services refuse or bin a message
that claims a Gmail sender without that person's login.

The address of the upload page comes from our settings, never from the request:
otherwise our own email could carry someone else's link. The code sits after
``#``, as on the copied link.

"Sent" means the mail service took it. A bounce comes back later and is not
seen here; ``first_opened_at`` on the link is the proof that it arrived.

Logging rule: never the address, the code, or the mail server's own words,
which usually quote the address. The kind of failure only.
"""
from __future__ import annotations

import html
import re
import smtplib
import ssl
import unicodedata
from email.headerregistry import Address
from email.message import EmailMessage
from email.utils import formatdate, make_msgid
from typing import Optional

from config import case_client_email as text
from core import settings as _settings
from core.case_models import EMAIL_RE
from core.case_uploads import cfg
from core.logger import get_logger

log = get_logger("case_email")

ADDRESS_REFUSED = "address_refused"            # the mail service will not send to this address
SERVICE_ERROR = "mail_service_error"           # unreachable, wrong password, over its limits
_TIMEOUT_S = 15
_PAGE_RE = re.compile(r"(?:https://|http://localhost[:/])[^\s#<>\"']+")


class EmailNotSent(Exception):
    """``str()`` is the reason code, and nothing else."""


def _setting(name: str) -> str:
    return str(getattr(_settings, name, "") or "")


def missing_settings() -> list[str]:
    """Names of the settings that are empty or cannot be used."""
    ok = {"CASE_CLIENT_UPLOAD_PAGE_URL": _PAGE_RE.fullmatch(_setting("CASE_CLIENT_UPLOAD_PAGE_URL")),
          "CASE_EMAIL_USER": EMAIL_RE.fullmatch(_setting("CASE_EMAIL_USER")),
          "CASE_EMAIL_PASSWORD": _setting("CASE_EMAIL_PASSWORD")}
    return [name for name, good in ok.items() if not good]


def email_enabled() -> bool:
    return bool(getattr(_settings, "CASE_CLIENT_EMAIL_ENABLED", False))


def email_ready() -> bool:
    return email_enabled() and not missing_settings()


def _clean(name: str) -> str:
    """Control and direction marks out (they can hide what a name really says);
    the joiners Marathi needs stay."""
    return "".join(c for c in name if c in "\u200c\u200d" or unicodedata.category(c)[0] != "C").strip()


def build_link_email(*, to: str, code: str, from_name: str, days: int, reply_to: str = "") -> EmailMessage:
    name = _clean(from_name)
    which = "named" if name else "unnamed"
    link = f"{_setting('CASE_CLIENT_UPLOAD_PAGE_URL')}#{code}"
    plain, blocks = [], []
    for lang in text.LANGUAGES:
        asks = text.ASKS[lang][which].format(name=name)
        reply = text.REPLY[lang]["to_advocate" if reply_to else "nobody"]
        notes = [n.format(days=days, reply=reply) for n in text.NOTES[lang]]
        plain += [asks, "", f"{text.BUTTON[lang]}: {link}", "", *notes, "", ""]
        blocks.append(
            f'<div lang="{lang}" style="padding:24px 0;border-top:1px solid #e2e2e2">'
            f'<p style="margin:0 0 20px;font-size:17px">{html.escape(asks)}</p>'
            f'<p style="margin:0 0 20px"><a href="{html.escape(link)}" style="display:inline-block;'
            f'background:#1f3a5f;color:#ffffff;text-decoration:none;font-weight:bold;padding:12px 22px;'
            f'border-radius:6px">{html.escape(text.BUTTON[lang])}</a></p>'
            + "".join(f'<p style="margin:0 0 8px;font-size:14px;color:#555555">{html.escape(n)}</p>' for n in notes)
            + "</div>")
    msg = EmailMessage()
    sender = _setting("CASE_EMAIL_USER")                       # Outlook refuses any other address
    msg["Subject"] = text.SUBJECT[which].format(name=name)
    msg["From"] = Address(text.SENDER[which].format(name=name), addr_spec=sender)
    msg["To"] = to
    if reply_to:
        msg["Reply-To"] = reply_to
    msg["Date"] = formatdate()
    msg["Message-ID"] = make_msgid(domain=sender.rpartition("@")[2])     # not this server's own name
    msg["Auto-Submitted"] = "auto-generated"
    msg.set_content("\n".join(plain).rstrip() + "\n")
    msg.add_alternative(
        '<!doctype html><html><body style="margin:0;background:#ffffff"><div style="max-width:560px;margin:0 auto;'
        'padding:8px 20px;font-family:Arial,\'Nirmala UI\',sans-serif;line-height:1.5;color:#222222">'
        + "".join(blocks) + "</div></body></html>", subtype="html")
    return msg


def mailbox_ready() -> bool:
    """The mailbox itself is set up, whatever the email is for."""
    return not {"CASE_EMAIL_USER", "CASE_EMAIL_PASSWORD"} & set(missing_settings())


def deliver(msg: EmailMessage) -> None:
    """Returns once the mail service has taken it; ``EmailNotSent`` if not."""
    taken = False
    try:
        with smtplib.SMTP(_setting("CASE_EMAIL_HOST"), cfg("CASE_EMAIL_PORT", 587), timeout=_TIMEOUT_S) as server:
            server.starttls(context=ssl.create_default_context())        # no TLS on offer: it stops here
            server.login(_setting("CASE_EMAIL_USER"), _setting("CASE_EMAIL_PASSWORD"))
            server.send_message(msg)
            taken = True
    except smtplib.SMTPRecipientsRefused as e:
        codes = [c for c, _ in e.recipients.values()]
        lasting = bool(codes) and all(500 <= c < 600 for c in codes)           # 4xx: "not now", the address may be fine
        log.warning("Email refused", code=codes[0] if codes else 0)
        raise EmailNotSent(ADDRESS_REFUSED if lasting else SERVICE_ERROR) from None
    except (smtplib.SMTPException, OSError) as e:
        if taken:                                          # only the goodbye failed: the email is on its way
            return
        log.warning("Email not sent", error=type(e).__name__, code=getattr(e, "smtp_code", 0))
        raise EmailNotSent(SERVICE_ERROR) from None


class LinkMailer:
    """One connection per email: a lawyer sends a handful a day."""

    def send_link(self, *, to: str, code: str, from_name: str, days: int, reply_to: str = "") -> None:
        deliver(build_link_email(to=to, code=code, from_name=from_name, days=days, reply_to=reply_to))


def get_link_mailer() -> Optional[LinkMailer]:
    """None while sending is off or not set up (FastAPI dependency)."""
    return LinkMailer() if email_ready() else None
