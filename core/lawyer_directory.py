"""Lawyers for a case type and a pin code: the step after the card in
core/lawyer_offer.py.

LAWYER_DIRECTORY chooses the list:
  off (default)  no list, and the endpoint answers 503;
  db             lawyers who asked to be listed and were approved by our team
                 (core/lawyer_store.py); the caller must be signed in;
  mock           config/mock_lawyers.json: invented people, every name marked
                 "(Sample)", and every reply says `mock: true`. Never on prod.

Who is returned:
  - only lawyers who are verified AND agreed to be recommended;
  - only those who practise the case type (any practice for "other", where the
    user could not say what the case is about);
  - nearest first, at most MAX_RESULTS. Lawyers equally near take turns: the
    order changes every day and says nothing about who is better. Ranking
    lawyers is what courts and the Bar Council object to (Madras High Court,
    P.N. Vignesh v. Bar Council of India, 3 July 2024).

Nearness comes from the pin code itself: the first three digits are a sorting
district, the first two a part of a state. That is a rough guide, not a
distance (two sides of a state border never match). Further away than that,
nobody is returned: a lawyer in another state is seldom of use.

The pin code is where the person's case is. It is used for this one search and
neither stored nor logged.
"""

from __future__ import annotations

import hashlib
import json
import os
from datetime import date
from functools import lru_cache
from pathlib import Path

from pydantic import BaseModel, Field, field_validator

from config.case_types import CLIENT_CASE_TYPES
from config.lawyer_listing import BAR_COUNCILS, LANGUAGES
from core.case_deadlines import india_today
from core.lawyer_offer import OTHER, PIN_CODE_PATTERN
from core.logger import get_logger

log = get_logger("LawyerDirectory")

MOCK = "mock"
DB = "db"
MOCK_FILE = Path(__file__).resolve().parent.parent / "config" / "mock_lawyers.json"
MAX_RESULTS = 5
NONE_FOUND = "We do not have a lawyer for this type of case in your area yet."

_LABELS = dict(CLIENT_CASE_TYPES)
_BAR_COUNCILS = dict(BAR_COUNCILS)
_LANGUAGES = dict(LANGUAGES)

# (leading digits that must match, value, what the user reads), nearest first.
_NEARNESS = (
    (6, "same_pin_code", "In your pin code area"),
    (3, "nearby", "Near you"),
    (2, "same_region", "In your region"),
)


class TopCase(BaseModel):
    title: str
    court: str
    case_number: str
    year: int


class Lawyer(BaseModel):
    """One lawyer, from either list. How to reach them is added only for the
    few who are shown (`_with_contact`)."""
    id: str
    name: str
    profile_url: str | None = None
    practice_areas: list[str]
    pin_code: str
    city: str
    languages: list[str] = []
    years_experience: int | None = None
    bar_council: str | None = None
    enrolled_since: int | None = None
    top_cases: list[TopCase] = []
    verified: bool = False
    consent: bool = False


class RecommendRequest(BaseModel):
    case_type: str
    pin_code: str = Field(pattern=PIN_CODE_PATTERN)
    # The person lives there (not only the case is there): kept for next time.
    own_area: bool = False

    @field_validator("case_type")
    @classmethod
    def _known(cls, value: str) -> str:
        if value not in _LABELS:
            raise ValueError("unknown case type")
        return value


class LawyerOut(BaseModel):
    id: str
    name: str
    profile_url: str | None
    city: str
    practice_areas: list[str]         # labels, as in the dropdown
    languages: list[str]
    years_experience: int | None
    bar_council: str | None
    enrolled_since: int | None
    top_cases: list[TopCase]          # empty unless show_cases()
    nearness: str
    nearness_label: str
    phone: str | None = None
    email: str | None = None
    photo: str | None = None          # a data: address for <img src>, see core/lawyer_photo.py


class RecommendResponse(BaseModel):
    mock: bool
    case_type: str
    case_type_label: str
    lawyers: list[LawyerOut]
    message: str | None = None        # set when there is nobody to show


class DirectoryUnavailable(Exception):
    """No lawyer list is connected."""


@lru_cache(maxsize=1)
def _mock_lawyers() -> tuple[Lawyer, ...]:
    return tuple(Lawyer(**row) for row in json.loads(MOCK_FILE.read_text(encoding="utf-8")))


def _source() -> str:
    return os.getenv("LAWYER_DIRECTORY", "").strip().lower()


def is_mock() -> bool:
    return _source() == MOCK


def is_db() -> bool:
    return _source() == DB


def show_cases() -> bool:
    """Off by default. Bar Council Rule 36 lets an advocate put only a fixed
    list of details online, and past cases are not on it: until an advocate
    clears it, only our team sees them."""
    return os.getenv("LAWYER_SHOW_CASES", "").strip().lower() in ("1", "true", "yes", "on")


def _approved_lawyers(case_type: str, pin_code: str) -> tuple[Lawyer, ...]:
    from core.lawyer_store import get_lawyer_store
    rows = get_lawyer_store().find_approved(None if case_type == OTHER else case_type, pin_code[:2])
    return tuple(Lawyer(
        id=str(r["public_id"]), name=r["name"], practice_areas=r["case_types"], pin_code=r["office_pin_code"],
        city=r["office_city"], languages=[_LANGUAGES.get(v, v) for v in r["languages"]],
        bar_council=_BAR_COUNCILS.get(r["bar_council"]), enrolled_since=r["enrolment_year"],
        top_cases=r["top_cases"] if show_cases() else [], verified=True, consent=True,
    ) for r in rows)


def load_lawyers(case_type: str, pin_code: str) -> tuple[Lawyer, ...]:
    if is_mock():
        return _mock_lawyers()
    if is_db():
        return _approved_lawyers(case_type, pin_code)
    raise DirectoryUnavailable


def _turn(lawyer_id: str, day: date) -> str:
    """Today's place in the queue among lawyers equally near."""
    return hashlib.sha256(f"{day.isoformat()}|{lawyer_id}".encode()).hexdigest()


def _nearness(lawyer_pin: str, case_pin: str) -> int | None:
    """Index into _NEARNESS, or None when too far."""
    for rank, (digits, _value, _label) in enumerate(_NEARNESS):
        if lawyer_pin[:digits] == case_pin[:digits]:
            return rank
    return None


def find_lawyers(lawyers, case_type: str, pin_code: str, limit: int = MAX_RESULTS,
                 day: date | None = None) -> list[LawyerOut]:
    day = day or india_today()
    found = []
    for lawyer in lawyers:
        if not (lawyer.verified and lawyer.consent):
            continue
        if case_type != OTHER and case_type not in lawyer.practice_areas:
            continue
        rank = _nearness(lawyer.pin_code, pin_code)
        if rank is not None:
            found.append((rank, _turn(lawyer.id, day), lawyer))
    found.sort(key=lambda f: f[:2])
    return [
        LawyerOut(
            **lawyer.model_dump(include={"id", "name", "profile_url", "city", "languages",
                                         "years_experience", "bar_council", "enrolled_since", "top_cases"}),
            practice_areas=[_LABELS.get(a, a) for a in lawyer.practice_areas],
            nearness=_NEARNESS[rank][1], nearness_label=_NEARNESS[rank][2],
        )
        for rank, _turn_key, lawyer in found[:limit]
    ]


def _with_contact(lawyers: list[LawyerOut]) -> list[LawyerOut]:
    if is_mock():                     # a number and an address that reach nobody
        return [l.model_copy(update={"phone": "+910000000000", "email": f"{l.id}@example.com"}) for l in lawyers]
    from core.lawyer_store import get_lawyer_store
    from core.lawyer_photo import data_url
    reach = get_lawyer_store().contacts([l.id for l in lawyers])
    return [l.model_copy(update={**reach[l.id], "photo": data_url(reach[l.id]["photo"])})
            for l in lawyers if l.id in reach]


def recommend(request: RecommendRequest) -> RecommendResponse:
    """Raises DirectoryUnavailable when no list is connected."""
    lawyers = find_lawyers(load_lawyers(request.case_type, request.pin_code), request.case_type, request.pin_code)
    if lawyers:
        lawyers = _with_contact(lawyers)
    log.info("Lawyers recommended", case_type=request.case_type, found=len(lawyers), mock=is_mock())
    return RecommendResponse(
        mock=is_mock(), case_type=request.case_type, case_type_label=_LABELS[request.case_type],
        lawyers=lawyers, message=None if lawyers else NONE_FOUND,
    )
