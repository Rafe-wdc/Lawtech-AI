"""Offer a non-lawyer with a real case to recommend a lawyer.

The steps, all in one card the app shows after the answer:
  1. "Do you want us to recommend a lawyer for your case?"  Yes / No
  2. On Yes: a dropdown of case types in plain words, with the one this chat
     is about already selected, and where the case is: the pin code on the
     user's profile with "Is your case in this area?", or a box to type one
     when the profile has none or the case is elsewhere.
Finding the lawyers by case type and pin code is the next step, in
core/lawyer_directory.py.

One small model call decides two things: does this person have a case of their
own (a general question gets no offer), and which case type to pre-select. It
runs only for a user who is, or may be, a non-lawyer. The user's own choice in
the dropdown is what counts; the suggestion only saves a tap.

Two ways the card reaches the app (see `attach_offer`):
  - the profile already says non_lawyer -> its own `lawyer_offer` event;
  - the role is being asked in this same turn -> inside `role_question`, as
    `if_non_lawyer`, so the app can show it the moment the user taps "No".

No answer changes because of any of this. Off unless LAWYER_OFFER=1.
"""

from __future__ import annotations

import asyncio
import os

from pydantic import BaseModel, Field

from config.case_types import CLIENT_CASE_TYPES, as_suggestions
from core.logger import get_logger
from core.user_role import ROLE_NON_LAWYER, normalise_role

log = get_logger("LawyerOffer")

# The reading runs while the follow-up suggestions are worked out. This is how
# much longer than them the stream waits for it: when the model is slow both
# are, and giving up after a fixed time dropped the card for nothing
# (15 Dec 2026: cut at 6 s while the suggestions took 28 s).
EXTRA_WAIT_S = 6.0
QUERY_CHARS = 4_000
EARLIER_CHARS = 3_000
ANSWER_CHARS = 1_500
EARLIER_TURNS = 5

OTHER = "other"
PIN_CODE_PATTERN = "^[1-9][0-9]{5}$"      # Indian PIN codes: six digits, never starting with 0

_VALUES = frozenset(value for value, _label in CLIENT_CASE_TYPES)


class CaseReading(BaseModel):
    """What the chat says about the person's own case."""
    has_case: bool = Field(description="True only if the person has a legal problem of their own.")
    case_type: str = Field(description="One value from the list of case types.")


PROMPT = """A person who is not a lawyer is using an Indian legal assistant. Decide whether they have a real legal problem that a lawyer could take up for them, and what kind of case it is.

has_case is TRUE when the person's own words show a problem, dispute, case, notice, arrest, claim or legal step of their own, or of their family, friend or business. Examples: "my husband filed for divorce", "police mere bhai ko le gayi", "the builder is not giving possession", "how do I get my deposit back from my landlord", "draft a complaint against my neighbour".

has_case is FALSE when they are only asking for information, with nothing that shows it is about them. Examples: "what is Section 420", "explain anticipatory bail", "what is the punishment for theft", "difference between IPC and BNS", "latest Supreme Court judgments on GST", a student's or news question, a greeting. If the words do not show whose problem it is, answer FALSE.

Judge has_case from the PERSON'S words only. The assistant's answer is given only to help you choose the case type, for example when the person wrote "what should I do now?" or uploaded a paper.

case_type is the one value below that fits the problem best. It is about the dispute itself, not the paper they ask for: a legal notice to a tenant is property. If none fits or you cannot tell, use "other".
{case_types}

The person may write in any Indian language or in Hindi with English letters.

WHAT THE PERSON WROTE EARLIER IN THIS CHAT:
{earlier}

WHAT THE PERSON WROTE NOW:
{query}

START OF THE ASSISTANT'S ANSWER:
{answer}
"""


def enabled() -> bool:
    return os.getenv("LAWYER_OFFER", "").strip().lower() in ("1", "true", "yes", "on")


def offer_card(suggested: str | None) -> dict:
    """What the app shows. `suggested` pre-selects the dropdown; an unclear
    case pre-selects nothing, so the user chooses."""
    return {
        "question": "Do you want us to recommend a lawyer for your case?",
        "options": [
            {"value": "yes", "label": "Yes, recommend a lawyer"},
            {"value": "no", "label": "No, thanks"},
        ],
        "case_type": {
            "label": "What is your case about?",
            "options": as_suggestions(CLIENT_CASE_TYPES),
            "suggested": suggested if suggested in _VALUES and suggested != OTHER else None,
        },
        "pin_code": {
            "label": "Your pin code",
            "help": ("We will recommend lawyers for this type of case based on your location. "
                     "Please share your pin code so we can give you better recommendations. "
                     "If your case is in another city, enter that area's pin code."),
            "pattern": PIN_CODE_PATTERN,
            "error": "Enter a 6-digit pin code.",
            # Used instead of the empty box when the profile has a pin code.
            # Only the app knows it; this backend never sees the profile.
            "from_profile": {
                "help": "We will recommend lawyers for this type of case based on your location.",
                "label": "Pin code on your profile",
                "question": "Is your case in this area?",
                "options": [
                    {"value": "yes", "label": "Yes"},
                    {"value": "no", "label": "No, it is in another area"},
                ],
                "other_label": "Pin code of the area where your case is",
                "error": "Choose Yes or No.",
            },
        },
        "submit_label": "Find lawyers",
    }


def _read_case_sync(query: str, earlier: str, answer: str) -> CaseReading:
    from langchain_core.prompts import ChatPromptTemplate

    from config.prompts import INJECTION_GUARD_PREAMBLE, wrap_untrusted
    from core.clients import get_gemini_flash_lite

    llm = get_gemini_flash_lite(temperature=0.0).with_structured_output(CaseReading)
    prompt = ChatPromptTemplate.from_template(INJECTION_GUARD_PREAMBLE + PROMPT)
    out = (prompt | llm).invoke({
        "case_types": "\n".join(f"- {value}: {label}" for value, label in CLIENT_CASE_TYPES),
        "earlier": wrap_untrusted(earlier[-EARLIER_CHARS:] or "(nothing)"),
        "query": wrap_untrusted(query[:QUERY_CHARS]),
        "answer": wrap_untrusted(answer[:ANSWER_CHARS]),
    })
    if out is None:
        raise ValueError("case reading did not parse")
    return out


async def _earlier_words(thread_id: str) -> str:
    """The person's earlier messages in this chat, oldest first."""
    from core.chat_store import chat_store
    history = await chat_store.load_history(thread_id, EARLIER_TURNS)
    return "\n".join(str(m.content) for m in history.chat_history if m.type == "human")


async def lawyer_offer(*, query: str, answer: str, user_role: str | None, role_asked: bool,
                       thread_id: str, is_first_turn: bool) -> dict | None:
    """The card for this turn, or None when there is nothing to offer.

    `role_asked`: the role question goes out in this same turn. Never raises:
    without a reading there is no offer.
    """
    if not enabled() or not (query or "").strip():
        return None
    if normalise_role(user_role) != ROLE_NON_LAWYER and not role_asked:
        return None
    try:
        earlier = "" if is_first_turn else await _earlier_words(thread_id)
        reading = await asyncio.to_thread(_read_case_sync, query, earlier, answer or "")
    except Exception as e:
        log.warning("Lawyer offer skipped", error=f"{type(e).__name__}: {str(e)[:200]}")
        return None
    log.info("Case read for lawyer offer", has_case=reading.has_case, case_type=reading.case_type)
    return offer_card(reading.case_type) if reading.has_case else None


async def wait_for_card(reading: asyncio.Task) -> dict | None:
    """The card from a running `lawyer_offer` task, or None if it is still not
    there after EXTRA_WAIT_S."""
    try:
        return await asyncio.wait_for(reading, EXTRA_WAIT_S)
    except TimeoutError:
        log.warning("Lawyer offer skipped", error=f"no reading {EXTRA_WAIT_S:.0f}s after the suggestions")
        return None


def attach_offer(role_question: dict | None, card: dict | None) -> list[dict]:
    """The events to send: the role question, with the card inside it when
    both apply, or the card on its own."""
    if role_question and card:
        return [{**role_question, "data": {**role_question["data"], "if_non_lawyer": card}}]
    if role_question:
        return [role_question]
    return [{"type": "lawyer_offer", "data": card}] if card else []
