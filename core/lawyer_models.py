"""What the lawyer recommendation's routes accept (core/lawyer_routes.py).

Messages never repeat what the person typed.
"""
from __future__ import annotations

import re
import unicodedata
from datetime import datetime
from typing import Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, field_validator

from config.lawyer_listing import BAR_COUNCILS, LANGUAGES, LISTING_CONSENT_VERSION, PRACTICE_AREAS, TOP_CASES_MAX
from core.case_deadlines import india_today
from core.case_models import PHONE_MAX, _email, _phone
from core.lawyer_offer import PIN_CODE_PATTERN

NAME_MAX, CITY_MAX, ENROLMENT_MAX, REASON_MAX = 120, 80, 40, 500
CASE_TITLE_MAX, COURT_MAX, CASE_NUMBER_MAX = 200, 120, 60
FIRST_ENROLMENT_YEAR = 1950


def _one_line(value: str) -> str:
    """Control and direction marks out (they can hide what a name really says);
    the joiners Indian scripts need stay."""
    kept = "".join(c if c in "‌‍" or unicodedata.category(c)[0] != "C" else " " for c in value)
    return " ".join(kept.split())


def _has_letters(value: str) -> str:
    value = _one_line(value)
    if sum(c.isalpha() for c in value) < 2:
        raise ValueError("this does not look right; please check it")
    return value


def _known(values: list[str], pairs: list[tuple[str, str]]) -> list[str]:
    known = [v for v, _label in pairs]
    if set(values) - set(known):
        raise ValueError("unknown choice")
    return [v for v in known if v in values]


class _In(BaseModel):
    model_config = ConfigDict(extra="forbid")


class RoleIn(_In):
    role: Literal["lawyer", "non_lawyer"]


class ListingAnswerIn(_In):
    answer: Literal["yes", "no"]


class ContactIn(_In):
    name: str = Field(max_length=NAME_MAX)
    email: str
    phone: str = Field(max_length=PHONE_MAX)

    _name = field_validator("name")(_has_letters)

    @field_validator("email")
    @classmethod
    def _valid_email(cls, value: str) -> str:
        value = _email(value)
        if not value:
            raise ValueError("enter an email address")
        return value

    @field_validator("phone")
    @classmethod
    def _valid_phone(cls, value: str) -> str:
        value = _phone(value)
        if not value.startswith("+91"):          # the SMS service is registered for India only
            raise ValueError("enter a 10-digit Indian mobile number")
        return value


class CodeSendIn(_In):
    channel: Literal["email", "sms"]


class CodeCheckIn(CodeSendIn):
    code: str = Field(pattern="^[0-9]{6}$")


def _past_year(value: int) -> int:
    if not FIRST_ENROLMENT_YEAR <= value <= india_today().year:
        raise ValueError("this year does not look right; please check it")
    return value


class TopCaseIn(_In):
    """A case the lawyer argued. Court and number let our team look it up; there
    is no field for the result, since claiming wins is advertising (Rule 36)."""
    title: str = Field(max_length=CASE_TITLE_MAX)
    court: str = Field(max_length=COURT_MAX)
    case_number: str = Field(max_length=CASE_NUMBER_MAX)
    year: int

    _texts = field_validator("title", "court")(_has_letters)
    _year = field_validator("year")(_past_year)

    @field_validator("case_number")
    @classmethod
    def _number(cls, value: str) -> str:
        value = _one_line(value)
        if not re.search(r"[0-9]", value):
            raise ValueError("enter the case number as in the court's record")
        return value


class ListingIn(_In):
    bar_council: str
    enrolment_number: str = Field(max_length=ENROLMENT_MAX)
    enrolment_year: int
    case_types: list[str] = Field(min_length=1, max_length=len(PRACTICE_AREAS))
    languages: list[str] = Field(default_factory=list, max_length=len(LANGUAGES))
    top_cases: list[TopCaseIn] = Field(default_factory=list, max_length=TOP_CASES_MAX)
    office_pin_code: str = Field(pattern=PIN_CODE_PATTERN)
    office_city: str = Field(max_length=CITY_MAX)
    consent: Literal[True]
    consent_version: str

    _city = field_validator("office_city")(_has_letters)
    _year = field_validator("enrolment_year")(_past_year)

    @field_validator("bar_council")
    @classmethod
    def _council(cls, value: str) -> str:
        return _known([value], BAR_COUNCILS)[0]

    @field_validator("enrolment_number")
    @classmethod
    def _enrolment(cls, value: str) -> str:
        """One spelling for one number: MAH-1234-2012 and "mah/1234/2012" match."""
        value = re.sub(r"[^A-Z0-9]+", "/", value.upper()).strip("/")
        if not re.search(r"[0-9]", value):
            raise ValueError("enter the enrolment number as on your Bar Council ID card")
        return value

    @field_validator("case_types")
    @classmethod
    def _areas(cls, value: list[str]) -> list[str]:
        return _known(value, PRACTICE_AREAS)

    @field_validator("languages")
    @classmethod
    def _languages(cls, value: list[str]) -> list[str]:
        return _known(value, LANGUAGES)

    @field_validator("consent_version")
    @classmethod
    def _current(cls, value: str) -> str:
        if value != LISTING_CONSENT_VERSION:
            raise ValueError("the consent text has changed; reload the form")
        return value


class DecisionIn(_In):
    decision: Literal["approved", "rejected", "removed"]
    reviewer: str = Field(max_length=NAME_MAX)
    reason: str = Field("", max_length=REASON_MAX)       # shown to the lawyer
    called: bool = False                                 # we spoke to the lawyer by phone
    submitted_at: Optional[datetime] = None              # as the reviewer saw it

    _reviewer = field_validator("reviewer")(_has_letters)

    @field_validator("reason")
    @classmethod
    def _reason(cls, value: str) -> str:
        return _one_line(value)
