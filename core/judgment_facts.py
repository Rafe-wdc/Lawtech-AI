"""The judgment facts table: one checked record per opinion.

Plan of 3 Dec 2026 (Judge_Persona_Plan.html). Each opinion of a judgment
(a judgment with a dissent has two) gets one row per extractor_version. Each
field holds a value, the verbatim quote it rests on, the paragraph that
quote is in, and whether code found the quote in the judgment.

Only the common fields are here. The bail fields, and the exact outcome
coding, wait for the meeting with the lawyers; ALLOWED may change then
(bump ALLOWED_VERSION when it does).

The quote check is strict: the quote must appear in the judgment exactly,
apart from whitespace. A field whose quote is not found is set to null.
The paragraph is located by code, not taken from whoever filled the field.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field, replace
from datetime import date
from typing import Any

from core.judgment_paragraphs import Paragraph, split_paragraphs

# Rows are stored per extractor version; bump with every extraction prompt,
# field or model-call change. "jf-0" was the groundwork (no extractor).
# "jf-1" (2026-12-09): the model is set only by BENCH_RESEARCH_MODEL /
# BENCH_RESEARCH_THINKING_LEVEL (core/bench_research_llm.py), the thinking
# level is sent explicitly, and every row records the model that answered
# (model_version), checked equal to the one asked for.
EXTRACTOR_VERSION = "jf-1"
ALLOWED_VERSION = "2026-12-08"

FIELDS = (
    "court", "coram", "author", "opinion_type", "bench_size", "decision_date",
    "matter_type", "posture", "filed_by", "relief_sought", "outcome", "result_for_accused",
    "statutes", "is_substantive",
)
KIND = {
    "court": "text", "coram": "list", "author": "text", "opinion_type": "choice", "bench_size": "int",
    "decision_date": "date", "matter_type": "choice", "posture": "choice", "filed_by": "choice",
    "relief_sought": "text", "outcome": "choice", "result_for_accused": "choice", "statutes": "list",
    "is_substantive": "bool",
}
ALLOWED: dict[str, tuple[str, ...]] = {
    "opinion_type": ("sole", "majority", "concurrence", "dissent"),
    "matter_type": ("bail", "other"),                 # version 1 is bail only
    "posture": ("appeal", "revision", "application", "writ"),
    "filed_by": ("state", "accused", "complainant", "victim", "other"),
    "outcome": ("allowed", "dismissed", "partly_allowed", "remanded", "withdrawn", "disposed_other"),
    "result_for_accused": ("favourable", "unfavourable", "mixed", "unclear"),
}
# Filled by code from the index or the text's length: no quote needed. A
# quote given for one is still checked.
CODE_FIELDS = frozenset({"court", "bench_size", "decision_date", "is_substantive"})


@dataclass
class FieldValue:
    value: Any = None
    quote: str | None = None
    para: str | None = None
    quote_found: bool | None = None


@dataclass
class FactRow:
    index_key: str
    record_id: str
    opinion_no: int = 1
    extractor_version: str = EXTRACTOR_VERSION
    # The model that filled the row, as the API reported it (core/
    # bench_research_llm checks it equals the one asked for). Part of the
    # row's key, so runs of two models under one extractor version (the
    # 3.5 Flash-Lite vs 3.8 Flash comparison) sit side by side. "" = filled
    # without a model.
    model_version: str = ""
    fields: dict[str, FieldValue] = field(default_factory=dict)
    decision_date_source: str | None = None           # header | index | case_number_year | none
    decision_date_flags: list[str] = field(default_factory=list)

    def get(self, name: str) -> FieldValue:
        return self.fields.get(name) or FieldValue()

    @property
    def key(self) -> tuple[str, str, int]:
        return (self.index_key, self.record_id, self.opinion_no)


# ---------------------------------------------------------------------------
# Values
# ---------------------------------------------------------------------------

def normalize_value(name: str, value: Any) -> Any:
    """The value in its stored form, or ValueError if it is not allowed."""
    if name not in KIND:
        raise ValueError(f"unknown field {name!r}")
    if value is None or (isinstance(value, str) and not value.strip()):
        return None
    kind = KIND[name]
    if kind == "choice":
        v = re.sub(r"[\s\-]+", "_", str(value).strip().lower())
        if v not in ALLOWED[name]:
            raise ValueError(f"{name}: {value!r} is not one of {ALLOWED[name]}")
        return v
    if kind == "int":
        n = int(value)
        if n < 1:
            raise ValueError(f"{name}: must be at least 1, got {value!r}")
        return n
    if kind == "bool":
        if isinstance(value, bool):
            return value
        v = str(value).strip().lower()
        if v in ("yes", "true", "1", "y"):
            return True
        if v in ("no", "false", "0", "n"):
            return False
        raise ValueError(f"{name}: {value!r} is not yes or no")
    if kind == "date":
        return date.fromisoformat(str(value)[:10]).isoformat()
    if kind == "list":
        items = json.loads(value) if isinstance(value, str) and value.strip().startswith("[") else value
        if isinstance(items, str):
            items = [items]
        out = [str(x).strip() for x in items if str(x).strip()]
        return out or None
    return str(value).strip()


def validate_row(row: FactRow) -> FactRow:
    """A copy with every value in stored form; ValueError on a value not allowed."""
    fields = {}
    for name, fv in row.fields.items():
        fields[name] = replace(fv, value=normalize_value(name, fv.value))
    return replace(row, fields=fields)


# ---------------------------------------------------------------------------
# The quote check
# ---------------------------------------------------------------------------

def normalize_ws(s: str | None) -> str:
    """Every run of whitespace (including non-breaking spaces) as one space."""
    return re.sub(r"\s+", " ", (s or "").replace("\xa0", " ")).strip()


def quote_in_text(quote: str | None, text: str | None) -> bool:
    """The quote appears in the text exactly, apart from whitespace."""
    q = normalize_ws(quote)
    return bool(q) and q in normalize_ws(text)


def paragraph_of(quote: str, paragraphs: list[Paragraph]) -> str | None:
    """Id of the paragraph the quote starts in, or None if it is not in the text."""
    q = normalize_ws(quote)
    if not q:
        return None
    pieces, offsets, pos = [], [], 0
    for p in paragraphs:
        t = normalize_ws(p.text)
        if not t:
            continue
        offsets.append((pos, p.id))
        pieces.append(t)
        pos += len(t) + 1
    at = " ".join(pieces).find(q)
    if at < 0:
        return None
    pid = None
    for start, i in offsets:
        if start <= at:
            pid = i
        else:
            break
    return pid


def apply_quote_check(row: FactRow, text: str | None) -> FactRow:
    """A copy of the row with every quote checked against the judgment.

    A quote found: quote_found=True and para set by code to the paragraph it
    starts in. A quote not found: quote_found=False and the value set to
    null. A field other than CODE_FIELDS with a value but no quote: null too.
    """
    paragraphs = split_paragraphs(text)
    fields = {}
    for name, fv in row.fields.items():
        if fv.quote and normalize_ws(fv.quote):
            pid = paragraph_of(fv.quote, paragraphs)
            if pid is not None:
                fields[name] = replace(fv, para=pid, quote_found=True)
            else:
                fields[name] = replace(fv, value=None, para=None, quote_found=False)
        elif name in CODE_FIELDS:
            fields[name] = replace(fv, para=None, quote_found=None)
        else:
            fields[name] = replace(fv, value=None, para=None, quote_found=False)
    return replace(row, fields=fields)
