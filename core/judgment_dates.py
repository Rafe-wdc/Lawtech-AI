"""The decision date of a High Court judgment, checked.

The High Court index's `judgment_date` is wrong on a few percent of
records: the day of the month stored as the year ("26 November 2010" as
2026-11-10), impossible years, or a date that belongs to another order.
So the date is resolved in this order:

1. the date printed in the judgment's own header ("Date : 21/12/2020",
   "DATED : 5th July, 2005", "MONDAY, THE 19TH MAY 2008",
   "Pronounced on : 13.06.2017");
2. if the header has none: the index date (read in either stored format,
   yyyy-MM-dd or dd-MM-yyyy), if its year fits the year in the case number
   (a case decided in or after the year it was filed); else only the
   case-number year, marked approximate;
3. then a flag if the result falls outside the judge's tenure in that court.

Nothing here reads the network; callers pass the text and the index fields.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path

HEADER_CHARS = 5000             # the header is in the first page or two
CASE_TITLE_CHARS = 1500         # where the case number is printed
MIN_YEAR = 1950
CASE_YEAR_SLACK = 15            # years a case may take from filing to decision

MONTHS = {m: i for i, m in enumerate(
    ["january", "february", "march", "april", "may", "june", "july", "august",
     "september", "october", "november", "december"], 1)}
MONTHS.update({k[:3]: v for k, v in list(MONTHS.items())})
MONTHS["sept"] = 9

_MONTH = r"(january|february|march|april|may|june|july|august|september|october|november|december" \
         r"|jan|feb|mar|apr|jun|jul|aug|sept|sep|oct|nov|dec)\.?"
_DAY = r"(\d{1,2})\s*(?:st|nd|rd|th)?"
_YEAR = r"((?:19|20)\d{2})"
# 21/12/2020 · 22.06.2021 · 04 .06 .2021 (Orissa OCR spacing) · 5th July, 2005 ·
# 23rd day of June, 2022 · July 5, 2005
_DATE = (rf"(?:(\d{{1,2}})\s*[./-]\s*(\d{{1,2}})\s*[./-]\s*{_YEAR}"
         rf"|{_DAY}\s*(?:day\s+of\s+)?{_MONTH}\s*,?\s*{_YEAR}"
         rf"|{_MONTH}\s+{_DAY}\s*,?\s*{_YEAR})")

_WEEKDAY = r"(?:MONDAY|TUESDAY|WEDNESDAY|THURSDAY|FRIDAY|SATURDAY|SUNDAY)"
# Most specific first. "Reserved on" is never a decision date.
_HEADER_PATTERNS = [
    # label forms only: "Pronounced on : ...", not "the Sessions Judge decided on 12.03.2019"
    ("pronounced", re.compile(
        rf"\b(?:pronounced|delivered|decided|decision)\s*(?:on)?\s*[:\-]\s*{_DATE}"
        rf"|\bdate\s+of\s+(?:decision|judgment|order|pronouncement|hearing\s+and\s+(?:judgment|order))"
        rf"\s*[:\-]?\s*{_DATE}", re.I)),
    ("dated", re.compile(rf"\bdated?\s*:\s*{_DATE}|\bdated\s+this\s+(?:the\s+)?{_DATE}", re.I)),
    ("weekday", re.compile(rf"\b{_WEEKDAY}\s*,?\s*(?:the\s+)?{_DATE}", re.I)),
    ("order_line", re.compile(rf"\bORDER\s+{_DATE}|%\s*{_DATE}")),
]
_TRIPLED_RE = re.compile(r"\b(DATED|DATE|CORAM)(?:\1)+", re.I)   # Bombay bold headings printed three times


def _to_iso(groups: tuple) -> str | None:
    g = [x for x in groups]
    # numeric dd mm yyyy
    if g[0] and g[1] and g[2]:
        d, m, y = int(g[0]), int(g[1]), int(g[2])
    elif g[3] and g[4] and g[5]:
        d, m, y = int(g[3]), MONTHS.get(g[4].lower().rstrip(".")), int(g[5])
    elif g[6] and g[7] and g[8]:
        m, d, y = MONTHS.get(g[6].lower().rstrip(".")), int(g[7]), int(g[8])
    else:
        return None
    try:
        return date(y, m, d).isoformat()
    except (TypeError, ValueError):
        return None


def header_date(text: str | None, today: date | None = None,
                min_year: int | None = None) -> tuple[str | None, str]:
    """(ISO date, which label found it) from the judgment's header, or (None, '').
    Dates before `min_year` (the year the case was filed) are skipped."""
    if not text:
        return None, ""
    today = today or date.today()
    head = _TRIPLED_RE.sub(lambda m: m.group(1), re.sub(r"\s+", " ", text[:HEADER_CHARS]))
    head = re.sub(r"(?<=\d) (?=\d)", "", head)          # OCR spacing: "04 .0 6 .202 1"
    # An explicit "pronounced / date of decision" label wins; otherwise the date
    # printed first: the header's date line comes before any "dated :" in the prayer.
    best = None
    for rank, (label, rx) in enumerate(_HEADER_PATTERNS):
        for m in rx.finditer(head):
            if re.search(r"reserved\s*(?:on)?\s*[:\-]?\s*$", head[max(0, m.start() - 25): m.start()], re.I):
                continue
            groups = [x for x in m.groups()]
            # each alternative of a pattern holds the 9 date groups once
            for k in range(0, len(groups), 9):
                iso = _to_iso(tuple(groups[k: k + 9]))
                if (iso and max(MIN_YEAR, min_year or 0) <= int(iso[:4])
                        and date.fromisoformat(iso) <= today):
                    key = (0 if rank == 0 else 1, m.start())
                    if best is None or key < best[0]:
                        best = (key, iso, label)
                    break
    return (best[1], best[2]) if best else (None, "")


_CASE_YEAR_RES = [
    re.compile(r"\bNo\s*\.?\s*:?\s*\d+\s*(?:of|/)\s*((?:19|20)\d{2})\b", re.I),     # Bail Appl.No. 3237 of 2008
    re.compile(r"\b[A-Z][A-Za-z.()]*/\d+/((?:19|20)\d{2})\b"),                     # R/CR.MA/19375/2020
    re.compile(r"\b\d+\s*/\s*((?:19|20)\d{2})\b"),                                 # W.P.(C) 985/2014
]


def case_number_year(case_no: str | None, text: str | None = None) -> int | None:
    """Year in the case number (the index field, else the case title at the top of the text)."""
    for src in (case_no or "", (text or "")[:CASE_TITLE_CHARS]):
        s = re.sub(r"\s+", " ", src)
        for rx in _CASE_YEAR_RES:
            m = rx.search(s)
            if m:
                return int(m.group(1))
    return None


@dataclass
class DateResolution:
    date: str | None            # ISO date when known
    year: int | None            # always set when anything is known
    source: str                 # header | index | case_number_year | none
    index_date: str | None = None   # the index date as ISO (as stored, if it can't be read)
    flags: list[str] = field(default_factory=list)

    @property
    def changed(self) -> bool:
        """The resolved date is not the index date."""
        return self.date != self.index_date


_DMY_RE = re.compile(r"(\d{1,2})-(\d{1,2})-(\d{4})")


def read_index_date(value) -> str | None:
    """An index `judgment_date` as ISO yyyy-mm-dd, or None if it is not a date.

    judgements_v2 stores it in two formats: "2025-01-27" on most records and
    "29-10-2026" (dd-MM-yyyy) on the newest Bombay loads. A time part
    ("2025-01-27T00:00:00") is ignored."""
    s = str(value or "").strip()[:10]
    if not s:
        return None
    try:
        return date.fromisoformat(s).isoformat()
    except ValueError:
        pass
    m = _DMY_RE.fullmatch(s)
    if m:
        try:
            return date(int(m.group(3)), int(m.group(2)), int(m.group(1))).isoformat()
        except ValueError:
            return None
    return None


def resolve_decision_date(index_date, text: str | None, case_no: str | None = None,
                          tenure: tuple[str | None, str | None] | None = None,
                          today: date | None = None) -> DateResolution:
    """Header date, else the index date checked against the case-number year,
    else that year alone; then a tenure flag (see module doc). The index date
    is read first, in either stored format."""
    today = today or date.today()
    iso = read_index_date(index_date)
    raw = iso or (str(index_date).strip()[:10] if index_date else None)
    idx = iso if iso and MIN_YEAR <= int(iso[:4]) and date.fromisoformat(iso) <= today else None
    flags = []
    if raw and not idx:
        flags.append("index_date_impossible")
    cy = case_number_year(case_no, text)
    hd, _label = header_date(text, today, min_year=cy)
    if hd:
        res = DateResolution(hd, int(hd[:4]), "header", raw, flags)
        if idx and idx != hd:
            flags.append("index_date_differs")
    elif idx and (cy is None or cy <= int(idx[:4]) <= cy + CASE_YEAR_SLACK):
        res = DateResolution(idx, int(idx[:4]), "index", raw, flags)
        if cy is None:
            flags.append("unchecked")
    elif cy is not None:
        res = DateResolution(None, cy, "case_number_year", raw, flags)
        if idx:
            flags.append("index_year_outside_case_year")
    else:
        res = DateResolution(None, None, "none", raw, flags)
    if tenure and res.year is not None:
        start, end = tenure
        when = res.date or f"{res.year}-07-01"
        if res.date is None:          # a year only: outside if the whole year is
            if (start and res.year < int(start[:4])) or (end and res.year > int(end[:4])):
                flags.append("outside_tenure")
        elif (start and when < start) or (end and when > end):
            flags.append("outside_tenure")
    return res


TENURE_PATH = Path(__file__).resolve().parent.parent / "config" / "judge_tenure.json"


_COURT_ALIASES = {"odisa high court": "odisha high court", "orissa high court": "odisha high court"}


def _court_key(court: str) -> str:
    c = (court or "").strip().lower()
    return _COURT_ALIASES.get(c, c)


def load_tenure(path: Path | str = TENURE_PATH) -> dict[tuple[str, str], tuple[str | None, str | None]]:
    """{(judge_id, court): (from, to)}; `to` is None while sitting. Look up with tenure_for()."""
    with open(path, encoding="utf-8") as f:
        data = json.load(f)
    out = {}
    for jid, courts in (data.get("judges") or {}).items():
        for court, span in courts.items():
            out[(jid, _court_key(court))] = (span.get("from"), span.get("to"))
    return out


def tenure_for(tenures: dict, judge_id: str, court: str) -> tuple[str | None, str | None] | None:
    """The judge's (from, to) in that court, whatever spelling the index uses (Odisha/odisa)."""
    return tenures.get((judge_id, _court_key(court)))
