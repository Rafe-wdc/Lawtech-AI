"""What the brief model returns (``BriefDraft``) and what the case stores (``Brief``).

The model fills ``BriefDraft`` under a JSON schema. Every assertion it makes
about the file carries ``Cite`` entries that name a document by its pack label
(``D1``, ``D2``, ... as given in the prompt) and a page. The filter
(``core/case_brief_filter.py``) resolves labels to document ids, drops or
moves anything it cannot ground, applies the D1 state / flag / never rules and
the D3 phrases, and the deadline engine (``core/case_deadlines.py``) turns the
model's anchor dates into dated rows. The model never computes a deadline and
never decides what a section of law says.

Field text is kept short on purpose: the schema is sent with every call.
"""
from __future__ import annotations

from datetime import datetime
from typing import Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, field_validator

Certainty = Literal["document", "inferred", "client_word"]
Priority = Literal["high", "medium", "low"]
Urgency = Literal["today", "this_week", "before_next_date", "later"]
ElementStatus = Literal["met", "met_flagged", "gap", "review"]

# Anchor dates the deadline engine understands (cheque playbook). The model
# extracts them with a cite; the code counts. Unknown kinds are ignored.
ANCHOR_KINDS: tuple[str, ...] = (
    "cheque_date", "presentation_date", "memo_date", "memo_receipt_date",
    "notice_sent_date", "notice_receipt_date", "complaint_filed_date",
)
AnchorKind = Literal[
    "cheque_date", "presentation_date", "memo_date", "memo_receipt_date",
    "notice_sent_date", "notice_receipt_date", "complaint_filed_date",
]


QUOTE_MAX = 240


def _clip_quote(v):
    """Google does not enforce maxLength in structured output, and on 14 Dec 2026
    two of three live briefs on one cheque file were thrown away whole for a
    single quote of 250-400 characters. An over-long quote is cut at a word
    (still exact words from the page, a prefix) and marked with an ellipsis."""
    if not isinstance(v, str) or len(v) <= QUOTE_MAX:
        return v
    cut = v[:QUOTE_MAX - 1]
    space = cut.rfind(" ")
    if space >= QUOTE_MAX // 2:
        cut = cut[:space]
    return cut.rstrip(" ,;:") + "…"


class Cite(BaseModel):
    """A page in the uploaded file: pack label (D1, D2, ...) and 1-based page."""
    doc: str = Field(..., description="pack label, e.g. D3")
    page: Optional[int] = Field(None, ge=1)
    quote: Optional[str] = Field(None, max_length=QUOTE_MAX, description="short exact words from that page")

    # The limits above stay in the schema the model sees; parsing repairs the
    # two the model breaks instead of failing the whole brief.
    @field_validator("quote", mode="before")
    @classmethod
    def _quote(cls, v):
        return _clip_quote(v)

    @field_validator("page", mode="before")
    @classmethod
    def _page(cls, v):
        return None if isinstance(v, (int, float)) and not isinstance(v, bool) and v < 1 else v


class Party(BaseModel):
    name: str
    role: str = Field(..., description="e.g. drawer, payee, complainant, accused, bank, witness")
    cites: list[Cite] = Field(default_factory=list)


class Anchor(BaseModel):
    kind: AnchorKind
    date: Optional[str] = Field(None, description="YYYY-MM-DD, or null when not in the file")
    certainty: Certainty = "document"
    basis: str = Field("", description="where the date comes from in one line")
    cites: list[Cite] = Field(default_factory=list)


class MissingDocument(BaseModel):
    name: str
    element: Optional[str] = Field(None, description="playbook element id it would prove")
    why_it_matters: str
    who_can_supply: str = ""
    priority: Priority = "medium"


class Event(BaseModel):
    date: Optional[str] = Field(None, description="YYYY-MM-DD or null")
    event: str
    cites: list[Cite] = Field(default_factory=list)


class Fact(BaseModel):
    statement: str
    cites: list[Cite] = Field(default_factory=list)


class Facts(BaseModel):
    proved_by_documents: list[Fact] = Field(default_factory=list)
    disputed: list[Fact] = Field(default_factory=list)
    client_word_only: list[Fact] = Field(default_factory=list)


class Contradiction(BaseModel):
    """Two sources that disagree. Both are shown; nobody picks (D1 rows 7, 8)."""
    topic: str
    source_a: Fact
    source_b: Fact


class NextStep(BaseModel):
    action: str
    owner: str = Field("", description="advocate | associate | clerk | client")
    urgency: Urgency = "later"
    involves_filing_or_deadline: bool = False
    basis: str = ""


class Issue(BaseModel):
    issue: str
    our_position: str = ""
    their_likely_position: str = ""
    evidence_have: list[Cite] = Field(default_factory=list)
    evidence_lack: list[str] = Field(default_factory=list)


class LawReference(BaseModel):
    """A provision named for the reader. No quotation: statute text is only
    stated from retrieved text (D1 row 4), which the filter attaches."""
    provision: str
    why_relevant: str = ""


class EvidenceRow(BaseModel):
    element: str = Field(..., description="playbook element id")
    status: ElementStatus
    documents: list[Cite] = Field(default_factory=list)
    gap: str = ""
    flags: list[str] = Field(default_factory=list)


class Point(BaseModel):
    kind: Literal["strength", "risk"]
    point: str
    cites: list[Cite] = Field(default_factory=list)


class ClientQuestion(BaseModel):
    question: str = Field(..., description="in English; plain words, one question, with its reason")
    question_local: Optional[str] = Field(None, description="the same question in the client's language "
                                                            "(Marathi or Hindi) when the file shows it")
    settles_fact: str = ""
    cites: list[Cite] = Field(default_factory=list)


class UnverifiedClaim(BaseModel):
    claim: str
    source: str = Field("", description="client | other side | unknown")
    why: str = ""


class InventoryRow(BaseModel):
    doc: str = Field(..., description="pack label")
    what_it_is: str
    date: Optional[str] = None
    language: str = ""
    quality_flags: list[str] = Field(default_factory=list)


class ReturnMemo(BaseModel):
    """B1a: the reason exactly as written on the memo, with its page."""
    reason_verbatim: Optional[str] = None
    readable: bool = True
    cites: list[Cite] = Field(default_factory=list)


class BriefDraft(BaseModel):
    """The model's output. Section order and wording rules are enforced after."""
    model_config = ConfigDict(extra="ignore")

    snapshot: list[str] = Field(default_factory=list, description="at most five short lines")
    parties: list[Party] = Field(default_factory=list)
    anchors: list[Anchor] = Field(default_factory=list)
    return_memo: Optional[ReturnMemo] = None
    missing_documents: list[MissingDocument] = Field(default_factory=list)
    chronology: list[Event] = Field(default_factory=list)
    executive_summary: str = ""
    facts: Facts = Field(default_factory=Facts)
    contradictions: list[Contradiction] = Field(default_factory=list)
    next_steps: list[NextStep] = Field(default_factory=list)
    issues: list[Issue] = Field(default_factory=list)
    applicable_law: list[LawReference] = Field(default_factory=list)
    evidence_table: list[EvidenceRow] = Field(default_factory=list)
    strengths_and_risks: list[Point] = Field(default_factory=list)
    questions_for_client: list[ClientQuestion] = Field(default_factory=list)
    unverified_claims: list[UnverifiedClaim] = Field(default_factory=list)
    document_inventory: list[InventoryRow] = Field(default_factory=list)


# ---------------------------------------------------------------- stored brief

class Check(BaseModel):
    """One thing the filter did or noticed. Shown to the advocate, never hidden."""
    rule: str                      # d1_03, cite_unresolved, summary_length, ...
    action: Literal["removed", "rewritten", "moved", "flagged", "noted"]
    section: str
    detail: str = ""


class DeadlineRow(BaseModel):
    """A computed deadline. Always a flag (D1 row 1), always both dates (B3)."""
    deadline_id: str
    rule: str
    counted_from_kind: Optional[str] = None
    counted_from_date: Optional[str] = None
    counted_from_basis: str = ""
    counted_from_cites: list[dict] = Field(default_factory=list)
    computed_date: Optional[str] = None
    days_left: Optional[int] = None
    checked_against_kind: Optional[str] = None
    checked_against_date: Optional[str] = None
    overrun: Optional[bool] = None
    still_open: bool = False          # the papers do not show this step as done
    status: Literal["computed", "computed_uncertain", "unknown"] = "unknown"
    flags: list[str] = Field(default_factory=list)
    mode: Literal["flag"] = "flag"


class BriefMeta(BaseModel):
    brief_id: str
    case_id: str
    version: int
    generated_at: datetime
    playbook_id: Optional[str] = None
    matter_type: str = ""
    model_requested: str
    model_version: str
    thinking_level: str = ""
    footer: str
    documents_used: list[dict] = Field(default_factory=list)   # doc_id, label, pages, unread_pages
    unread_pages_total: int = 0
    chars_in: int = 0
    usage: dict = Field(default_factory=dict)
    usd: Optional[float] = None


__all__ = [
    "ANCHOR_KINDS", "Anchor", "BriefDraft", "BriefMeta", "Check", "Cite", "ClientQuestion",
    "Contradiction", "DeadlineRow", "Event", "EvidenceRow", "Fact", "Facts", "InventoryRow", "Issue",
    "LawReference", "MissingDocument", "NextStep", "Party", "Point", "ReturnMemo", "UnverifiedClaim",
]
