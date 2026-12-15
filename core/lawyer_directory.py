"""Lawyers for a case type and a pin code: the step after the card in
core/lawyer_offer.py.

The lawyers' profiles belong to the platform, which does not serve them yet.
Until it does, LAWYER_DIRECTORY=mock reads config/mock_lawyers.json: invented
people, every name marked "(Sample)", and every reply says `mock: true`. With
the setting off (the default) there is no list and the endpoint answers 503,
so sample lawyers can never reach a real user by accident. When the platform's
list arrives, `load_lawyers` is the one function to change.

Who is returned:
  - only lawyers who are verified AND agreed to be recommended;
  - only those who practise the case type (any practice for "other", where the
    user could not say what the case is about);
  - nearest first, then by years of experience, at most MAX_RESULTS.

Nearness comes from the pin code itself: the first three digits are a sorting
district, the first two a part of a state. That is a rough guide, not a
distance (two sides of a state border never match). Further away than that,
nobody is returned: a lawyer in another state is seldom of use.

The pin code is where the person's case is. It is used for this one search and
neither stored nor logged.
"""

from __future__ import annotations

import json
import os
from functools import lru_cache
from pathlib import Path

from pydantic import BaseModel, Field, field_validator

from config.case_types import CLIENT_CASE_TYPES
from core.lawyer_offer import OTHER, PIN_CODE_PATTERN
from core.logger import get_logger

log = get_logger("LawyerDirectory")

MOCK = "mock"
MOCK_FILE = Path(__file__).resolve().parent.parent / "config" / "mock_lawyers.json"
MAX_RESULTS = 5
NONE_FOUND = "We do not have a lawyer for this type of case in your area yet."

_LABELS = dict(CLIENT_CASE_TYPES)

# (leading digits that must match, value, what the user reads), nearest first.
_NEARNESS = (
    (6, "same_pin_code", "In your pin code area"),
    (3, "nearby", "Near you"),
    (2, "same_region", "In your region"),
)


class Lawyer(BaseModel):
    """One lawyer as the platform is asked to send them. No phone number or
    email: contact goes through the platform."""
    id: str
    name: str
    profile_url: str | None = None
    practice_areas: list[str]
    pin_code: str
    city: str
    languages: list[str] = []
    years_experience: int | None = None
    verified: bool = False
    consent: bool = False


class RecommendRequest(BaseModel):
    case_type: str
    pin_code: str = Field(pattern=PIN_CODE_PATTERN)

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
    nearness: str
    nearness_label: str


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


def is_mock() -> bool:
    return os.getenv("LAWYER_DIRECTORY", "").strip().lower() == MOCK


def load_lawyers() -> tuple[Lawyer, ...]:
    if is_mock():
        return _mock_lawyers()
    raise DirectoryUnavailable


def _nearness(lawyer_pin: str, case_pin: str) -> int | None:
    """Index into _NEARNESS, or None when too far."""
    for rank, (digits, _value, _label) in enumerate(_NEARNESS):
        if lawyer_pin[:digits] == case_pin[:digits]:
            return rank
    return None


def find_lawyers(lawyers, case_type: str, pin_code: str, limit: int = MAX_RESULTS) -> list[LawyerOut]:
    found = []
    for lawyer in lawyers:
        if not (lawyer.verified and lawyer.consent):
            continue
        if case_type != OTHER and case_type not in lawyer.practice_areas:
            continue
        rank = _nearness(lawyer.pin_code, pin_code)
        if rank is not None:
            found.append((rank, -(lawyer.years_experience or 0), lawyer.id, lawyer))
    found.sort(key=lambda f: f[:3])
    return [
        LawyerOut(
            **lawyer.model_dump(include={"id", "name", "profile_url", "city", "languages",
                                         "years_experience"}),
            practice_areas=[_LABELS.get(a, a) for a in lawyer.practice_areas],
            nearness=_NEARNESS[rank][1], nearness_label=_NEARNESS[rank][2],
        )
        for rank, _years, _id, lawyer in found[:limit]
    ]


def recommend(request: RecommendRequest) -> RecommendResponse:
    """Raises DirectoryUnavailable when no list is connected."""
    lawyers = find_lawyers(load_lawyers(), request.case_type, request.pin_code)
    log.info("Lawyers recommended", case_type=request.case_type, found=len(lawyers), mock=is_mock())
    return RecommendResponse(
        mock=is_mock(), case_type=request.case_type, case_type_label=_LABELS[request.case_type],
        lawyers=lawyers, message=None if lawyers else NONE_FOUND,
    )
