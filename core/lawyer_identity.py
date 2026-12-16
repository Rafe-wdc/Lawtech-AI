"""Who is asking, for the lawyer recommendation.

The user id is read from the platform's access token and checked the way the
case workspace checks it (core/case_auth.py, ``CASE_AUTH_MODE``). A user id
sent on its own is never used: anyone can type another person's.

The token also carries the login email. It shows which account this is, not
that the address is real, so it only pre-fills a form; the person still
confirms it with a code.
"""
from __future__ import annotations

import asyncio
from typing import Mapping, NamedTuple, Optional

from fastapi import HTTPException, Request

from core import case_auth
from core.case_models import EMAIL_MAX, EMAIL_RE
from core.logger import get_logger
from core.user_role import ROLE_NO_LOGIN

log = get_logger("LawyerIdentity")

# A chat answer waits no longer than this to learn whether to ask a question after it.
CHAT_LOOKUP_S = 2.5


class User(NamedTuple):
    user_id: str
    login_email: str = ""


def _login_email(headers: Mapping[str, str]) -> str:
    payload = case_auth._payload(case_auth._header(headers, "Authorization")[7:].strip()) or {}
    email = payload.get("username")
    return email if isinstance(email, str) and len(email) <= EMAIL_MAX and EMAIL_RE.fullmatch(email) else ""


def resolve_user(request: Request) -> User:
    """FastAPI dependency: the signed-in user, or an HTTP error."""
    user_id, status = case_auth.verify_bearer(request.headers)
    if status == case_auth.AUTH_OK and user_id:
        return User(user_id, _login_email(request.headers))
    if status == case_auth.AUTH_UNCONFIGURED:
        log.error("LAWYER_DIRECTORY=db but the sign-in check is not configured (CASE_AUTH_MODE)")
        raise HTTPException(status_code=503, detail={"code": "auth_unavailable",
                                                     "message": "The sign-in check is not set up on this server"})
    raise case_auth.sign_in_error(status)


async def role_for_chat(request: Request, sent_role: Optional[str]) -> Optional[str]:
    """What the chat pipeline should know about this user's role.

    With our own tables: the saved role; None when the user has not answered
    yet; ROLE_NO_LOGIN when there is no valid sign-in, so the question is left
    out (its answer could not be saved). Without them: what the app sent.
    Never raises, and never holds an answer up for long.
    """
    from core import lawyer_directory, lawyer_offer, user_role
    if not lawyer_directory.is_db() or not (user_role.enabled() or lawyer_offer.enabled()):
        return sent_role

    def look_up() -> Optional[str]:
        from core.lawyer_store import get_lawyer_store
        user_id, status = case_auth.verify_bearer(request.headers)
        return get_lawyer_store().get_role(user_id) if status == case_auth.AUTH_OK and user_id else ROLE_NO_LOGIN

    try:
        return await asyncio.wait_for(asyncio.to_thread(look_up), CHAT_LOOKUP_S)
    except Exception as e:
        log.warning("Role not looked up; question left out", error=type(e).__name__)
        return ROLE_NO_LOGIN
