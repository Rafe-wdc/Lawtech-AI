"""Is the user a lawyer / advocate, or not?

The user's own answer is the only source of truth. With LAWYER_DIRECTORY=db it
is kept in our own tables under the signed-in user (core/lawyer_store.py) and
looked up for each chat request (core/lawyer_identity.role_for_chat). Without
those tables this backend stores nothing and reads what the app sends.

The classifier decides one thing: whether the question is worth asking. A
query that carries a strong lawyer signal ("my client", a reporter citation,
court shorthand) is treated as coming from a lawyer and the question is left
out for that turn. Everything else gets the question, both a query that reads
like a layperson's and one with no signal, because a lawyer who types casually
cannot be told from a layperson on the text alone.

Contract with the client (when the app keeps the answer):
  - The client sends `user_role` ("lawyer" or "non_lawyer") with every request
    once the profile has it. A sent role means the question is never asked.
  - Without it, the stream may carry one `role_question` event after the
    answer. The client shows it, saves the tap on the user's profile and sends
    it from then on. There is no "skip": until the user answers, the question
    comes back after later answers.

Deterministic, no LLM call. Nothing in the answer changes on the role.
Off unless USER_ROLE_QUESTION=1.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field

ROLE_LAWYER = "lawyer"
ROLE_NON_LAWYER = "non_lawyer"
ROLE_UNKNOWN = "unknown"
# Set by core/lawyer_identity.py, never by the app: nobody is signed in, so an
# answer could not be saved and the question is left out.
ROLE_NO_LOGIN = "no_login"

# At or above this, a lawyer guess is trusted enough not to ask.
LAWYER_CONFIDENT = 0.6

_ALIASES = {
    "lawyer": ROLE_LAWYER, "advocate": ROLE_LAWYER, "attorney": ROLE_LAWYER,
    "non_lawyer": ROLE_NON_LAWYER, "non-lawyer": ROLE_NON_LAWYER,
    "nonlawyer": ROLE_NON_LAWYER, "non_advocate": ROLE_NON_LAWYER,
}

_PARTY = r"(?:petitioner|respondent|applicant|accused|complainant|plaintiff|defendant|appellant|client)"

# (label, weight, pattern). One strong signal (0.6+) is enough on its own.
_LAWYER_SIGNALS: tuple[tuple[str, float, re.Pattern], ...] = tuple(
    (label, weight, re.compile(pattern, re.I)) for label, weight, pattern in (
        ("speaks of a client", 0.7,
         r"\b(?:my|our)\s+clients?\b|\bthe\s+client(?:'s)?\b|\bclient\s+is\b"),
        ("acts on behalf of a party", 0.6,
         rf"\bon\s+behalf\s+of\s+(?:the\s+|my\s+)?{_PARTY}\b"),
        ("cites a law reporter", 0.6,
         r"\(\d{4}\)\s*\d+\s*SCC\b|\bAIR\s+\d{4}\s+(?:SC|SUPREME|BOM|DEL|MAD|CAL|ALL)\b"
         r"|\b\d{4}\s+INSC\s+\d+\b|\bSCC\s*OnLine\b|\bMh\.?L\.?J\b|\bBom\.?C\.?R\b|\bALL\s?MR\b"
         r"|\b\d{4}\s*\(\d+\)\s*(?:SCC|SCALE|BOMCR|MHLJ)\b"),
        ("court shorthand", 0.6,
         r"\bu/s\.?\s*\d|\br/w\b|\bvakalatnama\b|\bcause\s+title\b|\bpara-?wise\b"
         r"|\bS\.?L\.?P\.?\s*\((?:C|Crl)"),
        ("asks for a court pleading", 0.4,
         r"\b(?:draft|prepare)\b.{0,40}\b(?:writ\s+petition|written\s+statement|plaint\b|rejoinder"
         r"|bail\s+application|revision\s+application|appeal\s+memo|special\s+leave\s+petition"
         r"|affidavit[- ]in[- ]reply|quashing\s+petition)"),
        ("pleading vocabulary", 0.3,
         r"\b(?:preliminary\s+objections?|interim\s+relief|prayer\s+clause|grounds?\s+of\s+appeal"
         r"|maintainab(?:le|ility)|locus\s+standi|res\s+judicata|cognizance)\b"),
        ("procedural provision cited", 0.3,
         r"\b(?:section|sec\.?|s\.)\s*(?:482|438|439|156\(3\)|528|483)\b"
         r"|\border\s+[IVXL]+\s+rule\s+\d+"),
    )
)

_RELATION = (r"(?:husband|wife|landlord|tenant|boss|employer|neighbou?r|brother|sister|father"
             r"|mother|son|daughter|in-?laws?|builder|bank|company|friend|relative)")

_NON_LAWYER_SIGNALS: tuple[tuple[str, float, re.Pattern], ...] = tuple(
    (label, weight, re.compile(pattern, re.I)) for label, weight, pattern in (
        ("own personal matter", 0.4, rf"\bmy\s+(?:ex-?)?{_RELATION}\b"),
        ("asks what to do", 0.4,
         r"\bwhat\s+(?:can|should|do)\s+i\s+do\b|\bwhat\s+are\s+my\s+(?:rights|options)\b"
         r"|\bcan\s+i\s+(?:file|sue|complain|claim|go\s+to)\b|\bhow\s+(?:do|can)\s+i\s+(?:file|get|apply)\b"),
        ("asks about hiring a lawyer", 0.6,
         r"\b(?:do|should)\s+i\s+need\s+a\s+(?:lawyer|advocate)\b|\b(?:hire|find|afford)\s+a\s+(?:lawyer|advocate)\b"
         r"|\bwithout\s+a\s+(?:lawyer|advocate)\b"),
        ("asks if something is legal", 0.3, r"\bis\s+(?:it|this|that)\s+(?:legal|illegal|allowed|a\s+crime)\b"),
        ("help-seeking tone", 0.3,
         r"\bplease\s+help\b|\bi\s+am\s+(?:worried|scared|confused)\b|\bpolice\s+(?:is|are)\s+not\b"),
    )
)


@dataclass(frozen=True)
class RoleGuess:
    role: str = ROLE_UNKNOWN
    confidence: float = 0.0
    signals: list[str] = field(default_factory=list)


def enabled() -> bool:
    return os.getenv("USER_ROLE_QUESTION", "").strip().lower() in ("1", "true", "yes", "on")


def normalise_role(value: str | None) -> str | None:
    """The client's `user_role` as lawyer / non_lawyer, else None."""
    if not value:
        return None
    return _ALIASES.get(value.strip().lower().replace(" ", "_"))


def _score(text: str, table) -> tuple[float, list[str]]:
    hits = [(label, weight) for label, weight, rx in table if rx.search(text)]
    return min(0.95, sum(w for _l, w in hits)), [l for l, _w in hits]


def guess_role(query: str | None) -> RoleGuess:
    """Guess from one query. A lawyer signal outranks a lay signal: a lawyer
    describing a client's family dispute uses both."""
    if not query or not query.strip():
        return RoleGuess()
    lawyer, lawyer_signals = _score(query, _LAWYER_SIGNALS)
    lay, lay_signals = _score(query, _NON_LAWYER_SIGNALS)
    if lawyer and lawyer >= lay:
        return RoleGuess(ROLE_LAWYER, round(lawyer, 2), lawyer_signals)
    if lay:
        return RoleGuess(ROLE_NON_LAWYER, round(lay, 2), lay_signals)
    return RoleGuess()


def should_ask(client_role: str | None, guess: RoleGuess) -> bool:
    if normalise_role(client_role) or client_role == ROLE_NO_LOGIN:
        return False
    return not (guess.role == ROLE_LAWYER and guess.confidence >= LAWYER_CONFIDENT)


def role_question_event(query: str | None, client_role: str | None) -> dict | None:
    """The `role_question` SSE event for this turn, or None when not to ask."""
    if not enabled():
        return None
    guess = guess_role(query)
    if not should_ask(client_role, guess):
        return None
    return {
        "type": "role_question",
        "data": {
            "question": "Are you a lawyer or advocate?",
            "options": [
                {"value": ROLE_LAWYER, "label": "Yes, I'm a lawyer / advocate"},
                {"value": ROLE_NON_LAWYER, "label": "No"},
            ],
            "guess": guess.role,
            "confidence": guess.confidence,
            "signals": guess.signals,
        },
    }
