"""What the labeller records about one judgment, and what a judge profile holds.

A label says what kind of case it was, who brought it, how it ended and
which side won, with the sentence of the judgment that says so. The AI fills
JudgmentLabel; code then checks it (the quoted sentence must be in the text,
the winner must fit the outcome) and decides whether it can be counted.

Mixed outcomes are recorded as they are (partly allowed, remanded, withdrawn
...). How they count in a win rate is decided later, by the prediction step,
so changing that rule never needs the judgments read again.
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field

# Bump when the label fields or the labelling prompt change in a way that
# makes older labels not comparable; stored labels are keyed by it.
LABEL_VERSION = "jl-2"     # jl-2: settled and mixed outcomes defined more closely

CaseType = Literal[
    "bail_regular", "bail_anticipatory", "bail_cancellation", "suspension_of_sentence",
    "criminal_appeal_conviction_or_acquittal", "criminal_quashing", "cheque_bounce",
    "criminal_other",
    "matrimonial_family", "property_civil", "landlord_tenant", "contract_commercial", "arbitration",
    "motor_accident", "insurance_consumer", "banking_recovery", "company_insolvency",
    "intellectual_property", "civil_other",
    "service_employment", "labour_industrial", "tax", "land_acquisition", "education_admission",
    "election", "environment", "constitutional_pil", "contempt", "transfer_or_procedural",
    "writ_administrative_other", "other",
]

Proceeding = Literal[
    "appeal", "special_leave_petition", "writ_petition", "bail_application", "revision", "review",
    "original_suit_or_petition", "reference", "transfer_petition", "contempt_petition", "other",
]

PartyKind = Literal[
    "state_or_government", "public_body_or_psu", "accused", "complainant_or_victim",
    "private_individual", "company_or_business", "employee", "employer", "landlord", "tenant",
    "insurer", "bank_or_lender", "borrower", "other",
]

Outcome = Literal[
    "allowed",                    # the filer got what they asked (bail granted, appeal allowed)
    "partly_allowed",
    "dismissed",                  # the filer's request refused (bail refused, appeal dismissed)
    "remanded",                   # sent back to a lower court or authority to decide again
    "disposed_with_directions",   # closed with directions, without plainly allowing or dismissing
    "withdrawn",
    "infructuous_or_abated",
    "settled",                    # compromise between the parties
    "mixed",                      # connected matters decided differently
    "not_final",                  # interim order, notice, adjournment: nothing decided yet
    "unclear",
]

Winner = Literal["filer", "other_side", "partly", "neither", "unclear"]
Side = Literal["filer", "other_side"]


class Party(BaseModel):
    name: str = Field(description="Main party name as written, shortened if long (max 80 chars)")
    kind: PartyKind


class Factor(BaseModel):
    factor: str = Field(description="A fact or reason the court relied on, max 15 words, in English")
    favoured: Side = Field(description="Which side this factor helped")


class JudgmentLabel(BaseModel):
    """Filled by the AI from the judgment text."""
    case_type: CaseType
    proceeding: Proceeding
    filer: Party = Field(description="The party who brought THIS proceeding before this court "
                                     "(appellant / petitioner / applicant)")
    other_side: Party = Field(description="The main opposing party (respondent)")
    outcome: Outcome
    winner: Winner = Field(description="Who won in this court: 'filer', 'other_side', 'partly' "
                                       "(each got part), 'neither' (withdrawn, infructuous, settled, "
                                       "not final) or 'unclear'")
    operative_quote: str = Field(description="The sentence(s) of the judgment that state the result, "
                                             "copied exactly from the text, max 300 characters")
    summary: str = Field(description="One or two plain-English sentences: who asked for what, and the result")
    sections: list[str] = Field(default_factory=list,
                                description="Main statutory provisions in issue, like 'IPC 302', "
                                            "'CrPC 439', 'NI Act 138', 'Constitution Art 226'; max 8")
    deciding_factors: list[Factor] = Field(default_factory=list, description="Up to 5")
    custody_months: int | None = Field(default=None, description="Bail and sentence matters only: "
                                       "months the accused had been in custody, if stated")
    prior_cases: bool | None = Field(default=None, description="Bail matters only: does the accused "
                                     "have other criminal cases? null if not stated")
    multiple_matters: bool = Field(default=False, description="True if the judgment decides several "
                                   "connected cases together")
    judgment_date_in_text: str | None = Field(default=None, description="Date the judgment was "
                                              "delivered, as written in the text, as YYYY-MM-DD; null "
                                              "if not stated")
    confidence: Literal["high", "medium", "low"]


# What each outcome implies about the winner. A label whose winner is not in
# this set is inconsistent and goes to review instead of being counted.
WINNERS_FOR_OUTCOME: dict[str, set[str]] = {
    "allowed": {"filer"},
    "partly_allowed": {"partly", "filer"},
    "dismissed": {"other_side"},
    "remanded": {"filer", "partly"},
    "disposed_with_directions": {"filer", "other_side", "partly", "neither"},
    "withdrawn": {"neither"},
    "infructuous_or_abated": {"neither"},
    "settled": {"neither", "partly"},
    "mixed": {"partly", "unclear"},
    "not_final": {"neither"},
    "unclear": {"unclear"},
}

# Outcomes that say nothing about how the judge decides a dispute.
NOT_A_DECISION = {"withdrawn", "infructuous_or_abated", "settled", "not_final", "unclear"}


class LabelCheck(BaseModel):
    """Code's verdict on one label."""
    quote_found: bool
    consistent: bool
    countable: bool           # usable in win rates
    problems: list[str] = Field(default_factory=list)


class StoredLabel(BaseModel):
    """One judgment's label as stored: the AI's answer, the checks, and where it came from."""
    index_key: str
    db_id: str
    label_version: str = LABEL_VERSION
    model: str = ""
    status: Literal["labelled", "skipped", "failed"] = "labelled"
    skip_reason: str = ""
    label: JudgmentLabel | None = None
    check: LabelCheck | None = None
    input_chars: int = 0
    cost_usd: float = 0.0
    # context copied from the index, so reports don't need another lookup
    date: str | None = None
    court: str = ""
    title: str = ""
    case_no: str = ""
    bench: list[str] = Field(default_factory=list)
    pdf_url: str | None = None
    source: str = ""
