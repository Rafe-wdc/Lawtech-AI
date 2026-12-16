"""Routes of the lawyer recommendation (mounted only with LAWYER_DIRECTORY=db).

``/pyapi/lawyer-reco``   the signed-in person: their answer, contact details,
                         codes, and, for a lawyer, the listing form.
``/pyapi/lawyer-review`` our team: look at who is waiting, approve or refuse.

The person is whoever the access token says (core/lawyer_identity.py). Every
change answers with the same picture as ``GET /me``, so the app never has to
guess what comes next. The team has a key of its own (``LAWYER_REVIEW_KEY``),
not the server's admin key.

Errors carry ``detail.code``. No route writes a name, email, phone, pin code,
enrolment number or code to the log.
"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
from pathlib import Path
from typing import Literal, Optional

from fastapi import APIRouter, Depends, File, Header, HTTPException, Query, Request, Response, UploadFile
from fastapi.responses import HTMLResponse

from config import lawyer_listing as text
from core import lawyer_codes, lawyer_photo, settings as _settings
from core.auth import require_user_key
from core.lawyer_codes import CodeNotSent
from core.lawyer_identity import User, resolve_user
from core.lawyer_models import (
    CodeCheckIn, CodeSendIn, ContactIn, DecisionIn, ListingAnswerIn, ListingIn, RoleIn,
)
from core.lawyer_store import APPROVED, EMAIL, SMS, STATUSES, LawyerStore, StoreRefusal, get_lawyer_store
from core.logger import get_logger

log = get_logger("LawyerRoutes")

CARD_MAX_BYTES = 5 * 1024 * 1024
_CARD_TYPES = ((b"\xff\xd8\xff", "image/jpeg"), (b"\x89PNG\r\n\x1a\n", "image/png"), (b"%PDF-", "application/pdf"))
_PHOTO_TYPES = ("image/jpeg", "image/png")
_REVIEW_PAGE = Path(__file__).resolve().parent.parent / "config" / "lawyer_review_page.html"

PER_PERSON = "60/minute"
PER_PERSON_CODES = "10/minute"
PER_PERSON_SEARCH = "30/hour"          # the replies carry phone numbers: nobody collects the whole list

_HTTP = {
    "not_found": 404, "too_many_codes": 429, "wait_before_resend": 429, "codes_paused": 503,
    "wrong_code": 422, "code_expired": 422, "too_many_tries": 422,
}                                                              # anything else: 409, it does not fit the saved state


def _refused(e: StoreRefusal) -> HTTPException:
    after = e.extra.get("retry_after")
    return HTTPException(status_code=_HTTP.get(e.code, 409), detail={"code": e.code, **e.extra},
                         headers={"Retry-After": str(after)} if after else None)


async def _upload(file: UploadFile) -> bytes:
    content = await file.read(CARD_MAX_BYTES + 1)
    if len(content) > CARD_MAX_BYTES:
        raise HTTPException(status_code=413, detail={"code": "file_too_large", "max_bytes": CARD_MAX_BYTES})
    return content


async def _do(fn, *args, **kwargs):
    """Store and senders block: run them in a thread, and turn a refusal into
    its HTTP answer."""
    try:
        return await asyncio.to_thread(fn, *args, **kwargs)
    except StoreRefusal as e:
        raise _refused(e) from None
    except CodeNotSent as e:
        refused = str(e) == "address_refused"
        raise HTTPException(status_code=422 if refused else 503, detail={
            "code": "address_refused" if refused else "code_not_sent"}) from None


def person_key(request: Request) -> str:
    """Per sign-in. The gateway's default key is the app's API key, which every
    user of the app shares."""
    token = request.headers.get("Authorization", "")
    if token:
        return f"lawyer:{hashlib.sha256(token.encode()).hexdigest()[:24]}"
    return f"lawyer-ip:{request.client.host if request.client else 'unknown'}"


def _limited(limiter, value: str):
    return (lambda fn: limiter.limit(value, key_func=person_key)(fn)) if limiter is not None else (lambda fn: fn)


def _me_out(user: User, me: Optional[dict]) -> dict:
    """What the person may see about themselves."""
    if me is None:
        return {"role": None, "login_email": user.login_email, "listing_question": None, "listing_answer": None,
                "contact": None, "pin_code": None, "listing": None}
    row = me["listing"]
    listing = row and {
        **{k: row[k] for k in ("bar_council", "enrolment_number", "enrolment_year", "case_types", "languages",
                               "top_cases", "office_pin_code", "office_city", "status", "submitted_at", "decided_at",
                               "has_id_card")},
        "photo": lawyer_photo.data_url(row["photo"]),
        "shown_to_users": bool(row["status"] == APPROVED and me["email_confirmed_at"] and me["phone_confirmed_at"]),
        "reason": row["last_reason"] if row["status"] == "rejected" else None,
    }
    ask = me["role"] == "lawyer" and not me["listing_answer"]
    return {
        "role": me["role"], "login_email": user.login_email,
        "listing_question": text.LISTING_CARD if ask else None, "listing_answer": me["listing_answer"],
        "contact": {"name": me["name"], "email": me["email"], "phone": me["phone"],
                    "email_confirmed": bool(me["email_confirmed_at"]),
                    "phone_confirmed": bool(me["phone_confirmed_at"])},
        "pin_code": me["pin_code"] or None, "listing": listing,
    }


def build_lawyer_router(limiter=None) -> APIRouter:
    router = APIRouter(prefix="/pyapi/lawyer-reco", tags=["lawyer recommendation"],
                       dependencies=[Depends(require_user_key)])
    rl, rl_codes = _limited(limiter, PER_PERSON), _limited(limiter, PER_PERSON_CODES)

    async def picture(user: User, store: LawyerStore) -> dict:
        return _me_out(user, await _do(store.get_me, user.user_id))

    @router.get("/meta")
    @rl
    async def meta(request: Request, user: User = Depends(resolve_user)):
        """Everything the forms need: choices, wording, limits."""
        return {
            "case_types": text.options(text.PRACTICE_AREAS), "bar_councils": text.options(text.BAR_COUNCILS),
            "languages": text.options(text.LANGUAGES),
            "top_cases": {"max": text.TOP_CASES_MAX, "hint": text.TOP_CASES_HINT},
            "consent": {"version": text.LISTING_CONSENT_VERSION, "text": text.LISTING_CONSENT},
            "codes": {"digits": 6, "valid_minutes": text.CODE_MINUTES, "resend_after_s": lawyer_codes.RESEND_GAP_S,
                      "email": lawyer_codes.ready(EMAIL), "sms": lawyer_codes.ready(SMS)},
            "id_card": {"max_bytes": CARD_MAX_BYTES, "types": [t for _magic, t in _CARD_TYPES]},
            "photo": {"max_bytes": CARD_MAX_BYTES, "types": list(_PHOTO_TYPES)},
        }

    @router.get("/me")
    @rl
    async def get_me(request: Request, user: User = Depends(resolve_user),
                     store: LawyerStore = Depends(get_lawyer_store)):
        return await picture(user, store)

    @router.put("/role")
    @rl
    async def put_role(request: Request, body: RoleIn, user: User = Depends(resolve_user),
                       store: LawyerStore = Depends(get_lawyer_store)):
        await _do(store.set_role, user.user_id, body.role)
        return await picture(user, store)

    @router.put("/contact")
    @rl
    async def put_contact(request: Request, body: ContactIn, user: User = Depends(resolve_user),
                          store: LawyerStore = Depends(get_lawyer_store)):
        """A changed email or phone has to be confirmed again."""
        await _do(store.set_contact, user.user_id, body.name, body.email, body.phone)
        return await picture(user, store)

    @router.post("/codes")
    @rl_codes
    async def send_code(request: Request, body: CodeSendIn, user: User = Depends(resolve_user),
                        store: LawyerStore = Depends(get_lawyer_store)):
        await _do(lawyer_codes.send_code, store, user.user_id, body.channel)
        return {"sent": True, "channel": body.channel, "valid_minutes": text.CODE_MINUTES,
                "resend_after_s": lawyer_codes.RESEND_GAP_S}

    @router.post("/codes/check")
    @rl_codes
    async def check_code(request: Request, body: CodeCheckIn, user: User = Depends(resolve_user),
                         store: LawyerStore = Depends(get_lawyer_store)):
        await _do(lawyer_codes.check_code, store, user.user_id, body.channel, body.code)
        return await picture(user, store)

    @router.put("/listing-answer")
    @rl
    async def put_listing_answer(request: Request, body: ListingAnswerIn, user: User = Depends(resolve_user),
                                 store: LawyerStore = Depends(get_lawyer_store)):
        """"Do you want to be listed?" A "no" later takes the lawyer off the list."""
        await _do(store.set_listing_answer, user.user_id, body.answer)
        return await picture(user, store)

    @router.put("/listing")
    @rl
    async def put_listing(request: Request, body: ListingIn, user: User = Depends(resolve_user),
                          store: LawyerStore = Depends(get_lawyer_store)):
        await _do(store.save_listing, user.user_id, body.model_dump(exclude={"consent", "consent_version"}),
                  body.consent_version)
        return await picture(user, store)

    @router.put("/listing/id-card")
    @rl
    async def put_id_card(request: Request, file: UploadFile = File(...), user: User = Depends(resolve_user),
                          store: LawyerStore = Depends(get_lawyer_store)):
        content = await _upload(file)
        kind = next((t for magic, t in _CARD_TYPES if content.startswith(magic)), None)    # what it is, not its name
        if kind is None:
            raise HTTPException(status_code=422, detail={"code": "file_type", "types": [t for _m, t in _CARD_TYPES]})
        await _do(store.save_id_card, user.user_id, content, kind)
        return await picture(user, store)

    @router.put("/listing/photo")
    @rl
    async def put_photo(request: Request, file: UploadFile = File(...), user: User = Depends(resolve_user),
                        store: LawyerStore = Depends(get_lawyer_store)):
        """Shown to users once our team has approved it. Optional."""
        photo = await asyncio.to_thread(lawyer_photo.clean, await _upload(file))
        if photo is None:
            raise HTTPException(status_code=422, detail={"code": "file_type", "types": list(_PHOTO_TYPES)})
        await _do(store.save_photo, user.user_id, photo)
        return await picture(user, store)

    @router.delete("/listing/photo")
    @rl
    async def delete_photo(request: Request, user: User = Depends(resolve_user),
                           store: LawyerStore = Depends(get_lawyer_store)):
        await _do(store.save_photo, user.user_id, None)
        return await picture(user, store)

    @router.post("/listing/submit")
    @rl
    async def submit(request: Request, user: User = Depends(resolve_user),
                     store: LawyerStore = Depends(get_lawyer_store)):
        """To our team. 409 ``not_complete`` names what is missing."""
        await _do(store.submit, user.user_id)
        return await picture(user, store)

    @router.delete("/me", status_code=204)
    @rl
    async def delete_me(request: Request, user: User = Depends(resolve_user),
                        store: LawyerStore = Depends(get_lawyer_store)):
        await _do(store.delete_person, user.user_id)
        return Response(status_code=204)

    return router


# ------------------------------------------------------------------- our team

def require_review_key(x_review_key: Optional[str] = Header(None)) -> None:
    key = str(getattr(_settings, "LAWYER_REVIEW_KEY", "") or "")
    if not key:
        raise HTTPException(status_code=501, detail={"code": "not_set_up"})
    if not x_review_key or not hmac.compare_digest(x_review_key.encode(), key.encode()):
        raise HTTPException(status_code=401, detail={"code": "wrong_key"})


def _review_item(row: dict) -> dict:
    return {**{k: v for k, v in row.items() if k != "user_id"}, "id": str(row["public_id"]),
            "bar_council": dict(text.BAR_COUNCILS).get(row["bar_council"], row["bar_council"])}


def build_review_router(limiter=None) -> APIRouter:
    router = APIRouter(prefix="/pyapi/lawyer-review", tags=["lawyer review"])
    keyed = [Depends(require_review_key)]
    # Before the key is known to be right: guesses per address stay few.
    rl = ((lambda fn: limiter.limit("120/minute", key_func=lambda request: "lawyer-review:" + (
        request.client.host if request.client else "unknown"))(fn)) if limiter is not None else (lambda fn: fn))

    @router.get("/page", response_class=HTMLResponse, include_in_schema=False)
    async def page():
        """The page itself holds no data; it asks for the key."""
        return HTMLResponse(_REVIEW_PAGE.read_text(encoding="utf-8"), headers={
            "Cache-Control": "no-store", "X-Frame-Options": "DENY", "Referrer-Policy": "no-referrer"})

    @router.get("/lawyers", dependencies=keyed)
    @rl
    async def review_list(request: Request, status: Literal[STATUSES] = "waiting",
                          limit: int = Query(50, ge=1, le=200), offset: int = Query(0, ge=0),
                          store: LawyerStore = Depends(get_lawyer_store)):
        found = await _do(store.review_list, status, limit, offset)
        return {"counts": found["counts"], "items": [_review_item(r) for r in found["items"]]}

    @router.get("/lawyers/{lawyer_id}", dependencies=keyed)
    @rl
    async def review_one(request: Request, lawyer_id: str, store: LawyerStore = Depends(get_lawyer_store)):
        row = await _do(store.review_get, _uuid(lawyer_id))
        if row is None:
            raise HTTPException(status_code=404, detail={"code": "not_found"})
        areas, languages = dict(text.PRACTICE_AREAS), dict(text.LANGUAGES)
        return {**_review_item(row), "photo": lawyer_photo.data_url(row["photo"]),
                "case_types": [areas.get(v, v) for v in row["case_types"]],
                "languages": [languages.get(v, v) for v in row["languages"]]}

    @router.get("/lawyers/{lawyer_id}/id-card", dependencies=keyed)
    @rl
    async def review_card(request: Request, lawyer_id: str, store: LawyerStore = Depends(get_lawyer_store)):
        card = await _do(store.review_card, _uuid(lawyer_id))
        if card is None:
            raise HTTPException(status_code=404, detail={"code": "not_found"})
        return Response(bytes(card["content"]), media_type=card["content_type"], headers={
            "Cache-Control": "no-store", "X-Content-Type-Options": "nosniff", "Content-Disposition": "inline"})

    @router.post("/lawyers/{lawyer_id}/decision", dependencies=keyed)
    @rl
    async def decide(request: Request, lawyer_id: str, body: DecisionIn,
                     store: LawyerStore = Depends(get_lawyer_store)):
        if body.decision == "approved" and not body.called:
            raise HTTPException(status_code=422, detail={"code": "call_first"})
        if body.decision != "approved" and not body.reason:
            raise HTTPException(status_code=422, detail={"code": "reason_missing"})
        status = await _do(store.decide, _uuid(lawyer_id), **body.model_dump())
        return {"status": status}

    return router


def _uuid(value: str) -> str:
    import uuid
    try:
        return str(uuid.UUID(value))
    except ValueError:
        raise HTTPException(status_code=404, detail={"code": "not_found"}) from None
