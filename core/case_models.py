"""Request and response schemas for the case workspace (slice 1: cases).

``matter_type``, ``stage`` and ``our_side`` are free text bounded by length and
normalised to lower-case slugs; ``config/case_types.py`` only supplies
suggestions for the UI. Nothing here is a hard-coded enum.
"""
from __future__ import annotations

import re
import unicodedata
from datetime import datetime
from typing import Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, field_validator

TITLE_MAX = 200
SHORT_MAX = 200
SLUG_MAX = 64
LIST_MAX_LIMIT = 200
CASE_NUMBER_MAX = 100
CNR_MAX = 32
OBJECTIVE_MAX = 2000
EMAIL_MAX = 254
PHONE_MAX = 40                # as typed; stored as +<country><number>, 16 at most

_SLUG_RE = re.compile(r"[^a-z0-9]+")
_CNR_RE = re.compile(r"^[A-Z0-9]{0,32}$")
_ATOM = r"[A-Za-z0-9!#$%&'*+/=?^_`{|}~-]+"
_LABEL = r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
EMAIL_RE = re.compile(rf"{_ATOM}(?:\.{_ATOM})*@(?:{_LABEL}\.)+[A-Za-z]{{2,24}}")
_INDIAN_MOBILE_RE = re.compile(r"[6-9][0-9]{9}")


def _strip(v: Optional[str]) -> Optional[str]:
    if v is None:
        return None
    return " ".join(str(v).split())


def _slug(v: Optional[str]) -> Optional[str]:
    if v is None:
        return None
    s = _SLUG_RE.sub("_", str(v).strip().lower()).strip("_")
    return s[:SLUG_MAX]


def _cnr(v: Optional[str]) -> Optional[str]:
    if v is None:
        return None
    s = re.sub(r"[\s\-/]", "", str(v)).upper()
    if not _CNR_RE.match(s):
        raise ValueError("cnr must be letters and digits only (up to 32 characters)")
    return s


def _email(v: Optional[str]) -> Optional[str]:
    """One address, or empty. The message never repeats what was typed."""
    if v is None:
        return None
    s = str(v).strip()
    if not s:
        return ""
    local, _, domain = s.rpartition("@")
    if len(s) > EMAIL_MAX or len(local) > 64 or not EMAIL_RE.fullmatch(s):
        raise ValueError("this is not a valid email address")
    return f"{local}@{domain.lower()}"


def _phone(v: Optional[str]) -> Optional[str]:
    """A mobile number as ``+919876543210``, or empty. Ten digits are taken as
    Indian; any other country needs its ``+`` code."""
    if v is None:
        return None
    s = re.sub(r"[\s().\-\u2010-\u2015\u200b-\u200f\u202a-\u202e]", "", str(v))
    s = "".join(str(unicodedata.decimal(c, c)) for c in s)             # Devanagari digits too
    if not s:
        return ""
    if s.startswith("00"):
        s = "+" + s[2:]
    if not s.startswith("+"):
        for lead in ("", "0", "91"):
            if s.startswith(lead) and _INDIAN_MOBILE_RE.fullmatch(s[len(lead):]):
                return "+91" + s[len(lead):]
    elif (_INDIAN_MOBILE_RE.fullmatch(s[3:]) if s.startswith("+91") else re.fullmatch(r"\+[1-9][0-9]{7,14}", s)):
        return s
    raise ValueError("this is not a valid mobile number; outside India, start with + and the country code")


class CaseCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: str = Field(..., min_length=1, max_length=TITLE_MAX)
    client_name: str = Field("", max_length=SHORT_MAX)
    client_email: str = Field("", max_length=EMAIL_MAX)        # where "Send link" goes
    client_phone: str = Field("", max_length=PHONE_MAX)        # kept for the later OTP; nothing uses it yet
    opposite_party: str = Field("", max_length=SHORT_MAX)
    our_side: str = Field("", max_length=SLUG_MAX)
    matter_type: str = Field("", max_length=SLUG_MAX)
    stage: str = Field("", max_length=SLUG_MAX)
    forum: str = Field("", max_length=SHORT_MAX)
    case_number: str = Field("", max_length=CASE_NUMBER_MAX)
    cnr: str = Field("", max_length=CNR_MAX)
    objective: str = Field("", max_length=OBJECTIVE_MAX)

    _v_text = field_validator("title", "client_name", "opposite_party", "forum", "case_number", "objective",
                              mode="before")(_strip)
    _v_slug = field_validator("our_side", "matter_type", "stage", mode="before")(_slug)
    _v_cnr = field_validator("cnr", mode="before")(_cnr)
    _v_email = field_validator("client_email", mode="before")(_email)
    _v_phone = field_validator("client_phone", mode="before")(_phone)

    @field_validator("title")
    @classmethod
    def _title_not_blank(cls, v: str) -> str:
        if not v.strip():
            raise ValueError("title must not be blank")
        return v


class CaseUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: Optional[str] = Field(None, min_length=1, max_length=TITLE_MAX)
    client_name: Optional[str] = Field(None, max_length=SHORT_MAX)
    client_email: Optional[str] = Field(None, max_length=EMAIL_MAX)        # "" clears it
    client_phone: Optional[str] = Field(None, max_length=PHONE_MAX)
    opposite_party: Optional[str] = Field(None, max_length=SHORT_MAX)
    our_side: Optional[str] = Field(None, max_length=SLUG_MAX)
    matter_type: Optional[str] = Field(None, max_length=SLUG_MAX)
    stage: Optional[str] = Field(None, max_length=SLUG_MAX)
    forum: Optional[str] = Field(None, max_length=SHORT_MAX)
    case_number: Optional[str] = Field(None, max_length=CASE_NUMBER_MAX)
    cnr: Optional[str] = Field(None, max_length=CNR_MAX)
    objective: Optional[str] = Field(None, max_length=OBJECTIVE_MAX)
    status: Optional[str] = Field(None, pattern=r"^(active|archived)$")

    _v_text = field_validator("title", "client_name", "opposite_party", "forum", "case_number", "objective",
                              mode="before")(_strip)
    _v_slug = field_validator("our_side", "matter_type", "stage", mode="before")(_slug)
    _v_cnr = field_validator("cnr", mode="before")(_cnr)
    _v_email = field_validator("client_email", mode="before")(_email)
    _v_phone = field_validator("client_phone", mode="before")(_phone)

    def changes(self) -> dict:
        """Only the fields the client actually sent."""
        return {k: v for k, v in self.model_dump(exclude_unset=True).items() if v is not None}


class CaseOut(BaseModel):
    case_id: str
    title: str
    client_name: str
    client_email: str = ""
    client_phone: str = ""
    opposite_party: str
    our_side: str
    matter_type: str
    stage: str
    forum: str
    case_number: str
    cnr: str
    objective: str
    status: str
    doc_count: int
    bytes_total: int
    created_at: datetime
    updated_at: datetime


class CaseListItem(CaseOut):
    """A case as one row of the list screen."""
    brief: Optional[dict] = None                  # latest brief {brief_id, version, status, finished_at}
    documents_processing: int = 0
    documents_failed: int = 0
    missing_documents_pending: int = 0
    conflicts_pending: int = 0
    suggestions_pending: int = 0                  # every kind, the two above included
    next_deadline: Optional[dict] = None          # {deadline_id, rule, date, uncertain, days_left}; may be past
    needs_attention: bool = False
    has_checklist: bool = False                   # False: no checklist exists for this matter type


class CaseSearchIn(BaseModel):
    q: str = Field("", max_length=SHORT_MAX)
    view: Optional[str] = Field(None, max_length=20)
    matter_type: Optional[str] = Field(None, max_length=SLUG_MAX)
    limit: int = Field(50, ge=1, le=LIST_MAX_LIMIT)
    offset: int = Field(0, ge=0)


class CaseListOut(BaseModel):
    items: list[CaseListItem]
    total: int                                    # cases in the requested view
    limit: int
    offset: int
    counts: dict[str, int]                        # per view, under the same search and matter type


class Suggestion(BaseModel):
    value: str
    label: str


class MatterTypeOut(Suggestion):
    has_checklist: bool = False                   # False: the brief has no missing documents or deadlines


class CaseMetaOut(BaseModel):
    matter_types: list[MatterTypeOut]
    stages: list[Suggestion]
    sides: list[Suggestion]
    limits: dict


# --- slice 2: documents, status, soft delete ---------------------------------

FILENAME_MAX = 255
SPEAKER_NAME_MAX = 120
_SHA256_RE = r"^(?:[a-fA-F0-9]{64})?$"


class DocumentPresignIn(BaseModel):
    """What the browser knows before the upload: name, size, optional MIME and
    an optional client-side SHA-256 (a hint for duplicate warnings, never
    trusted; the worker computes the authoritative hash)."""
    model_config = ConfigDict(extra="forbid")

    filename: str = Field(..., min_length=1, max_length=FILENAME_MAX)
    size_bytes: int = Field(..., ge=1)
    content_type: str = Field("", max_length=128)
    client_sha256: str = Field("", pattern=_SHA256_RE)

    _v_text = field_validator("filename", "content_type", mode="before")(_strip)


class UploadInstructions(BaseModel):
    url: str
    method: str = "PUT"
    headers: dict[str, str]
    expires_at: datetime


class SpeakerOut(BaseModel):
    """A voice in a recording. ``name`` is what the advocate typed; empty until then."""
    id: str                                   # S1, S2, ...
    label: str                                # "Speaker 1"
    name: str = ""
    first_at: float = 0                       # seconds from the start: where to listen to tell who it is
    seconds: float = 0                        # how long this voice speaks


class RecordingOut(BaseModel):
    duration_s: int
    speakers: list[SpeakerOut] = Field(default_factory=list)
    languages: list[str] = Field(default_factory=list)      # hi, mr, gu, en ... the most spoken first
    labels_may_repeat: bool = False           # one person may have two labels (recordings over 14 minutes)
    unheard_s: int = 0                        # seconds of sound no words were written down for
    amounts_to_check: int = 0                 # lines marked "Check this amount" by the second listening


class DocumentOut(BaseModel):
    doc_id: str
    case_id: str
    filename: str
    ext: str
    declared_mime: str = ""
    sniffed_mime: str = ""
    size_bytes: int
    sha256: Optional[str] = None
    sse: Optional[str] = None
    status: str
    error_code: Optional[str] = None
    duplicate_of: Optional[str] = None
    kind: str = ""
    kind_confidence: float = 0
    page_count: Optional[int] = None
    chars_total: Optional[int] = None
    ocr_pages: int = 0
    extractor: Optional[str] = None
    stored: bool = False                      # object accepted at complete; counted; downloadable
    created_at: datetime
    updated_at: datetime
    ready_at: Optional[datetime] = None
    source: str = "lawyer"                    # lawyer | client (sent through the case's upload link)
    recording: Optional[RecordingOut] = None  # audio and video that was read


class AmountCheckOut(BaseModel):
    """A line that names an amount, heard a second time by another model that
    was not shown the words. The words are never changed."""
    status: str                               # same | differs | not_checked
    note: str = ""                            # "Check this amount" when differs or not_checked
    second_listening: list[str] = Field(default_factory=list)   # what was heard again: ["₹4,500"]


class TranscriptLine(BaseModel):
    n: int                                    # what a brief's cite calls ``segment``
    at: str                                   # "12:30"
    start: float
    end: float
    speaker: str = ""                         # speaker id; "" when nobody was heard
    text: str
    amount_check: Optional[AmountCheckOut] = None   # only on lines that name an amount


class TranscriptOut(BaseModel):
    doc_id: str
    recording: RecordingOut
    lines: list[TranscriptLine]
    notes: list[str]                          # shown above the words
    names_in_case: list[str]                  # names given in this case so far, to pick from


class SpeakerNamesIn(BaseModel):
    """``{"S1": "Ramesh Verma", "S2": ""}``: an empty name takes it off again."""
    model_config = ConfigDict(extra="forbid")
    names: dict[str, str] = Field(..., min_length=1, max_length=40)

    @field_validator("names")
    @classmethod
    def _names(cls, v: dict[str, str]) -> dict[str, str]:
        out = {k: " ".join(re.sub(r"[\[\]|]", " ", name).split()) for k, name in v.items()}
        if any(len(name) > SPEAKER_NAME_MAX for name in out.values()):
            raise ValueError(f"a name is at most {SPEAKER_NAME_MAX} characters")
        return out


class DocumentPresignOut(DocumentOut):
    upload: UploadInstructions
    duplicate_hint: Optional[str] = None      # client sha256 matched a sibling (hint only)


# --- client upload link --------------------------------------------------------

class UploadLinkIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    from_name: str = Field("", max_length=SHORT_MAX)     # shown to the client: "Adv. ... asked for your documents"

    _v_text = field_validator("from_name", mode="before")(_strip)


class UploadLinkSendIn(UploadLinkIn):
    """``email`` is what the lawyer typed in the pop-up; it is saved on the
    case unless the mail service refuses it. Left out, the case's own ``client_email`` is used. ``reply_to`` is the
    lawyer's own address, where the client's reply goes; it is not stored."""
    email: str = Field("", max_length=EMAIL_MAX)
    reply_to: str = Field("", max_length=EMAIL_MAX)

    _v_email = field_validator("email", "reply_to", mode="before")(_email)


class UploadLinkOut(BaseModel):
    link_id: str
    case_id: str
    state: str                                # active | expired | off (switched off, replaced, or case archived)
    from_name: str
    created_at: datetime
    expires_at: datetime
    max_files: int
    max_bytes: int
    files_received: int
    bytes_received: int
    last_received_at: Optional[datetime] = None
    first_opened_at: Optional[datetime] = None
    consent_at: Optional[datetime] = None
    sent_to: str = ""                         # the address we emailed it to; empty: it was never emailed
    sent_at: Optional[datetime] = None        # when the mail service took it, which is not yet "delivered"
    send_error: Optional[str] = None          # address_refused | mail_service_error


class UploadLinkCreatedOut(UploadLinkOut):
    code: str                                 # shown once; page address = <app>/<upload page>#<code>


class ClientConsentIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    version: str = Field(..., max_length=SLUG_MAX)
    lang: Literal["en", "mr"]                 # the paragraph the client read


class ClientFileOut(BaseModel):
    file_id: str
    filename: str
    size_bytes: int
    status: str                               # uploading | received | rejected
    error_code: Optional[str] = None
    sent_at: datetime


class ClientUploadOut(ClientFileOut):
    upload: UploadInstructions


class ClientUploadPageOut(BaseModel):
    from_name: str
    expires_at: datetime
    consent: dict                             # {agreed, version, text: {en, mr}}
    limits: dict                              # {max_file_bytes, files_left, bytes_left, extensions}
    files: list[ClientFileOut]                # sent through this link only


class DocumentCompleteOut(DocumentOut):
    """``complete`` answer. ``duplicate_hint`` names a stored sibling with the
    same S3 ETag and size; it is advisory. Only the worker marks a document
    ``duplicate``, after confirming the sha256 of the bytes."""
    duplicate_hint: Optional[str] = None


class DocumentListOut(BaseModel):
    items: list[DocumentOut]
    total: int
    limit: int
    offset: int
    counts: dict[str, int]


class DownloadOut(BaseModel):
    url: str
    expires_at: datetime
    filename: str
    size_bytes: int
    content_type: str


class DocumentDeleteOut(BaseModel):
    doc_id: str
    case_id: str
    status: str
    jobs_cancelled: int


class CaseDeleteOut(BaseModel):
    case_id: str
    status: str
    documents: int
    jobs_cancelled: int


class CaseStatusOut(BaseModel):
    case_id: str
    status: str
    doc_count: int
    bytes_total: int
    documents: dict[str, int]
    pending: int
    updated_at: datetime
    brief: Optional[dict] = None                  # slice 4: latest brief {brief_id, version, status, ...}
    suggestions_pending: int = 0


# --- slice 4: brief + suggestions --------------------------------------------

# Which AI model wrote a brief stays in the database (case_briefs.model_requested,
# model_version and meta) and never reaches the browser: the user's decision of
# 16-17 Dec 2026 is that no screen names the AI companies or their models.
HIDDEN_FROM_BROWSER = frozenset({"model_requested", "model_version"})
_MODEL_NAMES = re.compile(r"(?:models/)?\b(?:gemini|gemma|claude|gpt)[\w.\-]*", re.I)
_COMPANY_NAMES = re.compile(r"\b(?:google|anthropic|openai)\b", re.I)


def without_model_names(text: Optional[str]) -> Optional[str]:
    """An error detail as the browser may see it: model and company names out."""
    return _COMPANY_NAMES.sub("the provider", _MODEL_NAMES.sub("the AI model", text)) if text else text


class BriefSummaryOut(BaseModel):
    """A brief without its body (lists, status polling)."""
    model_config = ConfigDict(extra="ignore")
    brief_id: str
    case_id: str
    version: int
    status: str                                   # queued | running | ready | failed
    job_id: Optional[str] = None
    requested_by: str
    playbook_id: Optional[str] = None
    error_code: Optional[str] = None
    error_detail: Optional[str] = None
    inputs: dict = Field(default_factory=dict)
    meta: dict = Field(default_factory=dict)

    @field_validator("meta", mode="before")
    @classmethod
    def _meta(cls, v):
        return {k: x for k, x in (v or {}).items() if k not in HIDDEN_FROM_BROWSER}

    @field_validator("error_detail", mode="before")
    @classmethod
    def _detail(cls, v):
        return without_model_names(v)
    created_at: datetime
    started_at: Optional[datetime] = None
    finished_at: Optional[datetime] = None
    updated_at: datetime


class BriefOut(BriefSummaryOut):
    brief: Optional[dict] = None                  # sections in C1 order, deadlines, parties, anchors, footer
    checks: list[dict] = Field(default_factory=list)


class BriefRequestOut(BriefSummaryOut):
    pass


class BriefListOut(BaseModel):
    items: list[BriefSummaryOut]
    total: int


class SuggestionOut(BaseModel):
    model_config = ConfigDict(extra="ignore")
    suggestion_id: str
    case_id: str
    brief_id: str
    kind: str                                     # missing_document | next_step | client_question | conflict
    key: str
    payload: dict
    involves_filing_or_deadline: bool = False
    status: str                                   # pending | approved | rejected | closed
    choice: Optional[str] = None                  # conflict only: a | b | both
    decided_by: Optional[str] = None
    decided_role: Optional[str] = None
    decided_at: Optional[datetime] = None
    decision_note: Optional[str] = None
    created_at: datetime
    updated_at: datetime


class SuggestionListOut(BaseModel):
    items: list[SuggestionOut]
    total: int
    counts: dict[str, int]


class SuggestionDecisionIn(BaseModel):
    choice: Optional[Literal["a", "b", "both"]] = None     # required to approve a conflict, refused otherwise
    note: Optional[str] = Field(None, max_length=500)

    @field_validator("note")
    @classmethod
    def _n(cls, v):
        return _strip(v) or None

