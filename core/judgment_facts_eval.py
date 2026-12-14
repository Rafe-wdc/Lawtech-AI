"""The lawyer check of the judgment facts table: a blind label sheet, and a
scorer that compares the filled sheet with judgment_facts rows field by field.

Blind: the sheet shows only what identifies the judgment (court, case,
date from the index, PDF link) and empty answer cells. No value the
extractor produced is on it.

Scoring, per field:
- a row counts when the lawyer gave an answer other than "can't tell" and
  the record has a judgment_facts row for the chosen extractor version;
- the extractor's null (its quote was not found) counts as wrong;
- accuracy is reported with its Wilson 95% range and checked against the
  bar: 95% for outcome and posture, 90% for the other fields;
- relief_sought is free text: answers are counted, not scored by code.

Repeat runs (score_runs, at the end): evaluation output of several runs of
one model on the same orders, never stored in judgment_facts. Per model and
field: agreement (every run gave the same answer) and the accuracy of the
majority answer against the key.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any, Iterable

from core.judge_registry import normalize_name
from core.judgment_facts import ALLOWED, FIELDS, KIND, FactRow, normalize_value

SHEET_FIELDS = tuple(f for f in FIELDS if f != "court")     # court is shown, not asked
NOT_SCORED = frozenset({"relief_sought"})
PASS_MARKS = {"outcome": 0.95, "posture": 0.95}
DEFAULT_PASS_MARK = 0.90
CANT_TELL = "can't tell"

LABELS = {
    "coram": "Judges on the bench (separate with ;)",
    "author": "Who wrote this opinion",
    "opinion_type": "Opinion type",
    "bench_size": "Number of judges",
    "decision_date": "Date of decision (dd-mm-yyyy)",
    "matter_type": "Matter type",
    "posture": "Posture",
    "filed_by": "Filed by",
    "relief_sought": "Relief sought (short)",
    "outcome": "Outcome",
    "result_for_accused": "Result for the accused",
    "statutes": "Sections in issue (separate with ;)",
    "is_substantive": "Substantive (not a routine one-page order)?",
}
SHEET_NAME, HOWTO_NAME = "Labels", "How to fill"
FIRST_ROW = 3            # row 1: headings, row 2 (hidden): field codes


@dataclass
class RecordMeta:
    index_key: str
    record_id: str
    opinion_no: int = 1
    court: str = ""
    title: str = ""
    case_no: str = ""
    date: str | None = None
    pdf_url: str | None = None


# ---------------------------------------------------------------------------
# What the sheet shows about each record (read-only index lookup)
# ---------------------------------------------------------------------------

def load_record_meta(keys: Iterable[tuple[str, str, int]], es=None) -> list[RecordMeta]:
    """Court, case, date and PDF link of each (index_key, record_id, opinion_no),
    in the order given. A record the index does not have keeps empty fields."""
    from core import judgment_index as _jx
    from core.judge_registry import LAYOUTS
    from core.judgment_dates import read_index_date
    if es is None:
        from core.clients import get_es_client
        es = get_es_client()
    keys = list(keys)
    found: dict[tuple[str, str], dict] = {}
    by_index: dict[str, list[str]] = {}
    for index_key, record_id, _ in keys:
        by_index.setdefault(index_key, []).append(record_id)
    for index_key, ids in by_index.items():
        lay = LAYOUTS[index_key]
        for k in range(0, len(ids), 100):
            chunk = ids[k: k + 100]
            body = {"size": len(chunk), "query": {"ids": {"values": chunk}},
                    "_source": {"excludes": [lay.text_field, "*embedding*", "*vector*"]}}
            for h in es.search(index=lay.index, body=body, request_timeout=60)["hits"]["hits"]:
                found[(index_key, str(h["_id"]))] = h.get("_source") or {}
    out = []
    for index_key, record_id, opinion_no in keys:
        src = found.get((index_key, record_id))
        meta = RecordMeta(index_key, record_id, opinion_no)
        if src is not None:
            meta.date = read_index_date(src.get("judgment_date"))
            if index_key == "sci_judgments":
                meta.court = "Supreme Court of India"
                meta.title = src.get("parties") or ""
                meta.case_no = src.get("case_no") or ""
                links = src.get("pdf_links") or []
                meta.pdf_url = links[0].get("url") if links else None
            else:
                pet, res = _jx.names(src.get("petitioner_names")), _jx.names(src.get("respondent_names"))
                meta.title = f"{pet[0] if pet else ''} v. {res[0] if res else ''}".strip(" v.")
                meta.court = str(src.get("court_name") or "")
                meta.case_no = _jx.case_number(src)
                meta.pdf_url = _jx.pdf_url(src, meta.title, check_exists=False)
        out.append(meta)
    return out


# ---------------------------------------------------------------------------
# The sheet
# ---------------------------------------------------------------------------

def _choices(name: str) -> list[str] | None:
    if KIND[name] == "choice":
        return [*ALLOWED[name], CANT_TELL]
    if KIND[name] == "bool":
        return ["yes", "no", CANT_TELL]
    return None


def build_label_sheet(records: list[RecordMeta], path: str) -> None:
    """Write the blind label workbook: a "How to fill" sheet and a "Labels"
    sheet with one row per record and empty answer cells."""
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
    from openpyxl.worksheet.datavalidation import DataValidation

    font, bold = Font(name="Arial", size=10), Font(name="Arial", size=10, bold=True)
    white = Font(name="Arial", size=10, bold=True, color="FFFFFF")
    link = Font(name="Arial", size=10, color="1155CC", underline="single")
    head_fill, answer_fill = PatternFill("solid", fgColor="1D5C63"), PatternFill("solid", fgColor="FFF2CC")
    thin = Side(style="thin", color="BFBFBF")
    box = Border(left=thin, right=thin, top=thin, bottom=thin)
    wrap = Alignment(wrap_text=True, vertical="top")

    wb = Workbook()
    how = wb.active
    how.title = HOWTO_NAME
    ws = wb.create_sheet(SHEET_NAME)

    info = [("#", 5), ("Court", 18), ("Case", 38), ("Date (index)", 12), ("PDF", 10)]
    answers = [(f, 22 if KIND[f] in ("choice", "bool", "int", "date") else 34) for f in SHEET_FIELDS]
    keys = [("index_key", 12), ("record_id", 30), ("opinion_no", 8)]
    columns = [(c, LABELS.get(c, c), w) for c, w in info] + [(f, LABELS[f], w) for f, w in answers] \
        + [("notes", "Notes", 30)] + [(c, c, w) for c, w in keys]
    for col, (code, label, width) in enumerate(columns, 1):
        top = ws.cell(row=1, column=col, value=label)
        top.font, top.alignment, top.border = white, Alignment(wrap_text=True, vertical="center"), box
        top.fill = head_fill
        ws.cell(row=2, column=col, value=code).font = font
        ws.column_dimensions[top.column_letter].width = width
    ws.row_dimensions[1].height = 45
    ws.row_dimensions[2].hidden = True
    for code, _, _ in columns[-3:]:
        letter = ws.cell(row=1, column=[c for c, _, _ in columns].index(code) + 1).column_letter
        ws.column_dimensions[letter].hidden = True

    for i, r in enumerate(records):
        row = FIRST_ROW + i
        vals = [i + 1, r.court, f"{r.title}\n{r.case_no}".strip(), r.date or "", "Open" if r.pdf_url else ""]
        for col, v in enumerate(vals, 1):
            c = ws.cell(row=row, column=col, value=v)
            c.font, c.alignment, c.border = font, wrap, box
        if r.pdf_url:
            c = ws.cell(row=row, column=5)
            c.hyperlink, c.font = r.pdf_url, link
        for col in range(len(info) + 1, len(info) + len(answers) + 2):
            c = ws.cell(row=row, column=col)
            c.fill, c.font, c.alignment, c.border = answer_fill, font, wrap, box
        for j, v in enumerate((r.index_key, r.record_id, r.opinion_no)):
            ws.cell(row=row, column=len(columns) - 2 + j, value=v).font = font
    last = FIRST_ROW + max(len(records), 1) - 1
    for k, (f, _) in enumerate(answers):
        opts = _choices(f)
        if not opts:
            continue
        letter = ws.cell(row=1, column=len(info) + 1 + k).column_letter
        dv = DataValidation(type="list", formula1='"' + ",".join(opts) + '"', allow_blank=True,
                            showErrorMessage=True, errorTitle="Not on the list",
                            error="Pick a value from the list, or \"can't tell\".")
        ws.add_data_validation(dv)
        dv.add(f"{letter}{FIRST_ROW}:{letter}{last}")
    ws.freeze_panes = ws.cell(row=FIRST_ROW, column=len(info) + 1)

    how.column_dimensions["A"].width = 46
    how.column_dimensions["B"].width = 70
    lines = [
        ("Label check: judgment facts", Font(name="Arial", size=14, bold=True)),
        ("Read each judgment (PDF link in the Labels sheet) and fill the yellow cells. Do not look at any "
         "answer the system produced: this sheet measures how often it agrees with you.", font),
        ("Fill only what the judgment itself says. If it does not say, or you cannot decide, choose "
         "\"can't tell\" (or leave a text cell empty).", font),
        ("Lists (judges, sections): separate items with a semicolon, e.g. \"IPC 302; CrPC 439\".", font),
        ("", font),
    ]
    row = 1
    for text, f in lines:
        c = how.cell(row=row, column=1, value=text)
        c.font, c.alignment = f, Alignment(wrap_text=True, vertical="top")
        how.merge_cells(start_row=row, start_column=1, end_row=row, end_column=2)
        how.row_dimensions[row].height = 15 * (1 + len(text) // 95) + 4
        row += 1
    example = {"coram": "ABHAY S. OKA", "author": "ABHAY S. OKA", "opinion_type": "sole", "bench_size": "1",
               "decision_date": "20-01-2006", "matter_type": "bail", "posture": "application",
               "filed_by": "accused", "relief_sought": "regular bail", "outcome": "dismissed",
               "result_for_accused": "unfavourable", "statutes": "IPC 307; CrPC 439", "is_substantive": "yes"}
    for title, rows in (("Column", [(LABELS[f], ", ".join(_choices(f)) if _choices(f) else
                                     ("a whole number" if KIND[f] == "int" else "a date" if KIND[f] == "date"
                                      else "text")) for f in SHEET_FIELDS]),
                        ("Example (a regular bail application, refused)", [(LABELS[f], example[f])
                                                                           for f in SHEET_FIELDS])):
        c = how.cell(row=row, column=1, value=title)
        c.font = bold
        how.cell(row=row, column=2, value="Allowed values" if title == "Column" else "Value").font = bold
        row += 1
        for a, b in rows:
            how.cell(row=row, column=1, value=a).font = font
            cb = how.cell(row=row, column=2, value=b)
            cb.font, cb.alignment = font, Alignment(wrap_text=True)
            row += 1
        row += 1
    for label in ("Checked by", "Date"):
        how.cell(row=row, column=1, value=label).font = bold
        how.cell(row=row, column=2).fill = answer_fill
        row += 1
    # printed: one page wide, the label sheet in landscape with its headings repeated
    for sheet, landscape in ((how, False), (ws, True)):
        sheet.page_setup.orientation = "landscape" if landscape else "portrait"
        sheet.page_setup.fitToWidth, sheet.page_setup.fitToHeight = 1, 0
        sheet.sheet_properties.pageSetUpPr.fitToPage = True
    ws.print_title_rows = "1:1"
    wb.active = 1
    wb.save(path)


def read_label_sheet(path: str) -> list[dict]:
    """The filled rows: {"key": (index_key, record_id, opinion_no), field: answer, ...}."""
    from openpyxl import load_workbook
    ws = load_workbook(path, data_only=True)[SHEET_NAME]
    codes = [c.value for c in ws[2]]
    out = []
    for row in ws.iter_rows(min_row=FIRST_ROW, values_only=True):
        rec = dict(zip(codes, row))
        if not rec.get("record_id"):
            continue
        item = {"key": (str(rec["index_key"]), str(rec["record_id"]), int(rec.get("opinion_no") or 1))}
        for f in SHEET_FIELDS:
            item[f] = rec.get(f)
        out.append(item)
    return out


# ---------------------------------------------------------------------------
# Comparing a lawyer's answer with a stored value
# ---------------------------------------------------------------------------

def _blank(v: Any) -> bool:
    return v is None or (isinstance(v, str) and not v.strip())


def is_cant_tell(v: Any) -> bool:
    return isinstance(v, str) and v.strip().lower().replace("’", "'") in (CANT_TELL, "cant tell", "can't tell")


def parse_date(v: Any) -> str | None:
    if isinstance(v, datetime):
        return v.date().isoformat()
    if isinstance(v, date):
        return v.isoformat()
    s = str(v).strip()
    m = re.fullmatch(r"(\d{4})-(\d{1,2})-(\d{1,2})", s)
    if m:
        return date(int(m[1]), int(m[2]), int(m[3])).isoformat()
    m = re.fullmatch(r"(\d{1,2})[-/.](\d{1,2})[-/.](\d{4})", s)
    if m:
        return date(int(m[3]), int(m[2]), int(m[1])).isoformat()
    raise ValueError(f"not a date: {v!r}")


def _split_list(v: Any) -> list[str]:
    if isinstance(v, (list, tuple)):
        return [str(x) for x in v if str(x).strip()]
    return [x for x in re.split(r"\s*;\s*|\n", str(v)) if x.strip()]


def _surname_key(name: str) -> tuple[str, str]:
    toks = normalize_name(name).split()
    return (toks[-1], toks[0][0]) if len(toks) >= 2 else ((toks[-1], "") if toks else ("", ""))


def _same_judge(a: str, b: str) -> bool:
    sa, sb = _surname_key(a), _surname_key(b)
    return bool(sa[0]) and sa[0] == sb[0] and (not sa[1] or not sb[1] or sa[1] == sb[1])


_ACTS = [
    (r"\bB\.?\s*N\.?\s*S\.?\s*S\b|Bharatiya\s+Nagarik\s+Suraksha\s+Sanhita", "BNSS"),
    (r"\bB\.?\s*N\.?\s*S\b|Bharatiya\s+Nyaya\s+Sanhita", "BNS"),
    (r"\bB\.?\s*S\.?\s*A\b|Bharatiya\s+Sakshya", "BSA"),
    (r"\bI\.?\s*P\.?\s*C\b|Penal\s+Code", "IPC"),
    (r"\bCr\.?\s*P\.?\s*C\b|Code\s+of\s+Criminal\s+Procedure|Criminal\s+Procedure\s+Code", "CrPC"),
    (r"\bN\.?\s*D\.?\s*P\.?\s*S\b|Narcotic", "NDPS"),
    (r"\bN\.?\s*I\.?\s*Act\b|Negotiable\s+Instruments", "NI Act"),
    (r"\bUAPA\b|Unlawful\s+Activities", "UAPA"),
    (r"\bPMLA\b|Money\s+Laundering", "PMLA"),
    (r"\bPOCSO\b|Protection\s+of\s+Children", "POCSO"),
    (r"\bSC\s*/\s*ST\b|Atrocities", "SC/ST Act"),
    (r"\bMCOCA\b", "MCOCA"),
    (r"\bConstitution\b|\bArt(?:icle)?\.?\s*\d", "Constitution"),
]
# Section numbers run to three digits; a four-digit number is the Act's year ("BNS, 2023").
_SECTION_RE = re.compile(r"(?<![\d/])(\d{1,3}[A-Z]{0,2}(?:\s*\(\s*[0-9a-z]{1,3}\s*\))*)(?!\d)", re.I)


def canonical_statutes(v: Any) -> frozenset[str]:
    """{"IPC 302", "CRPC 439(2)", ...} from items like "Section 302 IPC",
    "s.439(2) Cr.P.C.", "BNSS 483"; an item naming no known Act is kept as
    written (upper-case, single-spaced)."""
    out = set()
    for item in _split_list(v):
        act = next((name for rx, name in _ACTS if re.search(rx, item, re.I)), None)
        sections = [re.sub(r"\s+", "", m.group(1)).upper() for m in _SECTION_RE.finditer(item)]
        if act and sections:
            out.update(f"{act.upper()} {s}" for s in sections)
        else:
            out.add(re.sub(r"\s+", " ", item.strip().upper()))
    return frozenset(out)


def answers_match(name: str, answer: Any, stored: Any) -> bool:
    """Does the lawyer's answer agree with the stored value? (Both present.)"""
    kind = KIND[name]
    if kind in ("choice", "bool", "int"):
        return normalize_value(name, answer) == normalize_value(name, stored)
    if kind == "date":
        return parse_date(answer) == str(stored)[:10]
    if name == "coram":
        a, b = _split_list(answer), _split_list(stored)
        return len(a) == len(b) and all(any(_same_judge(x, y) for y in b) for x in a)
    if name == "author":
        return _same_judge(str(answer), str(stored))
    if name == "statutes":
        return canonical_statutes(answer) == canonical_statutes(stored)
    return re.sub(r"\s+", " ", str(answer)).strip().lower() == re.sub(r"\s+", " ", str(stored)).strip().lower()


# ---------------------------------------------------------------------------
# Scoring
# ---------------------------------------------------------------------------

def wilson(k: int, n: int, z: float = 1.96) -> tuple[float, float]:
    if n == 0:
        return (0.0, 0.0)
    p = k / n
    d = 1 + z * z / n
    centre = (p + z * z / (2 * n)) / d
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / d
    return (max(0.0, centre - half), min(1.0, centre + half))


@dataclass
class FieldScore:
    field: str
    compared: int = 0
    matched: int = 0
    stored_null: int = 0          # extractor left it null (quote not found): counted wrong
    cant_tell: int = 0
    unanswered: int = 0
    not_extracted: int = 0        # no judgment_facts row for the record
    bad_answer: int = 0           # lawyer's answer not readable (e.g. a non-date)
    pass_mark: float = DEFAULT_PASS_MARK
    scored: bool = True
    mismatches: list[tuple] = field(default_factory=list)

    @property
    def accuracy(self) -> float | None:
        return self.matched / self.compared if self.compared else None

    @property
    def range95(self) -> tuple[float, float]:
        return wilson(self.matched, self.compared)

    @property
    def passed(self) -> bool | None:
        if not self.scored or not self.compared:
            return None
        return self.accuracy >= self.pass_mark

    def as_dict(self) -> dict:
        lo, hi = self.range95
        return {"field": self.field, "scored": self.scored, "compared": self.compared, "matched": self.matched,
                "accuracy": self.accuracy, "range95": [round(lo, 4), round(hi, 4)], "pass_mark": self.pass_mark,
                "passed": self.passed, "stored_null": self.stored_null, "cant_tell": self.cant_tell,
                "unanswered": self.unanswered, "not_extracted": self.not_extracted, "bad_answer": self.bad_answer,
                "mismatches": [list(m) for m in self.mismatches[:20]]}


def score(sheet_rows: list[dict], facts: list[FactRow]) -> dict[str, FieldScore]:
    """Field-by-field agreement of a filled sheet with judgment_facts rows."""
    by_key = {r.key: r for r in facts}
    out = {f: FieldScore(f, pass_mark=PASS_MARKS.get(f, DEFAULT_PASS_MARK), scored=f not in NOT_SCORED)
           for f in SHEET_FIELDS}
    for row in sheet_rows:
        fact = by_key.get(row["key"])
        for f in SHEET_FIELDS:
            s, answer = out[f], row.get(f)
            if _blank(answer):
                s.unanswered += 1
                continue
            if is_cant_tell(answer):
                s.cant_tell += 1
                continue
            if fact is None:
                s.not_extracted += 1
                continue
            if not s.scored:
                s.compared += 1
                continue
            stored = fact.get(f).value
            s.compared += 1
            if stored is None:
                s.stored_null += 1
                s.mismatches.append((*row["key"], answer, None))
                continue
            try:
                ok = answers_match(f, answer, stored)
            except (ValueError, TypeError):
                s.bad_answer += 1
                s.compared -= 1
                continue
            if ok:
                s.matched += 1
            else:
                s.mismatches.append((*row["key"], answer, stored))
    return out


def format_report(scores: dict[str, FieldScore], extractor_version: str, n_rows: int) -> str:
    lines = [f"Label check against extractor version {extractor_version}: {n_rows} sheet rows", "",
             f"{'field':20s} {'n':>4s} {'right':>6s} {'accuracy':>9s} {'95% range':>14s} {'bar':>5s}  result"]
    for s in scores.values():
        if not s.scored:
            lines.append(f"{s.field:20s} {s.compared:4d} {'':>6s} {'':>9s} {'':>14s} {'':>5s}  "
                         f"free text: compare by hand")
            continue
        if not s.compared:
            lines.append(f"{s.field:20s} {0:4d} {'':>6s} {'':>9s} {'':>14s} {s.pass_mark:5.0%}  no answers to compare")
            continue
        lo, hi = s.range95
        verdict = "PASS" if s.passed else "below the bar: not used in counts"
        lines.append(f"{s.field:20s} {s.compared:4d} {s.matched:6d} {s.accuracy:9.1%} {lo:6.1%}-{hi:6.1%} "
                     f"{s.pass_mark:5.0%}  {verdict}")
    lines.append("")
    lines.append("Not counted: \"can't tell\" answers, unanswered cells, records with no stored row. "
                 "A stored null (quote not found) counts as wrong.")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Repeat runs (evaluation only; never stored in judgment_facts)
# ---------------------------------------------------------------------------
#
# The model is run several times on the same orders (scripts/bail_form_extract.py
# --runs N). Gemini 3.x ignores temperature, so its answers can change from run
# to run. Per model and field this reports:
#   agreement  share of orders where ALL runs gave the same answer;
#   accuracy   the MAJORITY answer (given by more than half the runs) against
#              the answer key. An order with no majority counts as wrong.
# The runs file is JSON lines, one per order per run:
#   {"index_key", "record_id", "opinion_no", "model_version", "extractor_version",
#    "run", "answers": {field: answer}}

DEFAULT_MIN_AGREEMENT = 0.90
_LIST_SEP = re.compile(r"\s*;\s*")
_WORDS = re.compile(r"[a-z][a-z _\-']*")


def canonical_answer(v: Any) -> str:
    """One spelling per answer, for comparing runs: case, spaces and "_"/"-"
    in answer words, the order of ";"-separated items, and 52 vs 52.0."""
    if v is None:
        return ""
    if isinstance(v, bool):
        return "yes" if v else "no"
    if isinstance(v, (list, tuple, set, frozenset)):
        return "; ".join(sorted({canonical_answer(x) for x in v} - {""}))
    s = re.sub(r"\s+", " ", str(v)).strip().lower()
    if ";" in s:
        return "; ".join(sorted({canonical_answer(p) for p in _LIST_SEP.split(s)} - {""}))
    if _WORDS.fullmatch(s):
        return re.sub(r"[ \-]+", "_", s)
    try:
        n = float(s)
    except ValueError:
        return s
    return str(int(n)) if n.is_integer() else str(n)


def majority_answer(answers: list[Any]) -> Any | None:
    """The answer more than half the runs gave (as one run spelled it), else None."""
    counts: dict[str, list] = {}
    for a in answers:
        counts.setdefault(canonical_answer(a), []).append(a)
    best = max(counts.values(), key=len) if counts else []
    return best[0] if len(best) * 2 > len(answers) else None


def _key_readable(name: str, key_answer: Any) -> bool:
    if name not in KIND or KIND[name] in ("text", "list"):
        return True
    try:
        if KIND[name] == "date":
            parse_date(key_answer)
        else:
            normalize_value(name, key_answer)
        return True
    except (ValueError, TypeError):
        return False


def key_matches(name: str, key_answer: Any, run_answer: Any) -> bool:
    """Does a run's answer agree with the answer key? Facts-table fields are
    compared as score() compares them; other fields by canonical_answer. An
    answer the field does not allow is wrong."""
    if name in KIND:
        try:
            return answers_match(name, key_answer, run_answer)
        except (ValueError, TypeError):
            return False
    return canonical_answer(key_answer) == canonical_answer(run_answer)


@dataclass
class RunFieldScore:
    model: str
    field: str
    orders: int = 0               # orders with at least two runs
    agreed: int = 0               # ... where every run gave the same answer
    no_majority: int = 0          # ... where no answer had more than half the runs
    compared: int = 0             # orders with a usable key answer
    matched: int = 0              # ... where the majority answer matches it
    cant_tell: int = 0
    bad_key: int = 0              # key answer not readable for this field
    disagreements: list[tuple] = field(default_factory=list)   # (record_id, [answers by run])

    @property
    def agreement(self) -> float | None:
        return self.agreed / self.orders if self.orders else None

    @property
    def accuracy(self) -> float | None:
        return self.matched / self.compared if self.compared else None

    def as_dict(self) -> dict:
        lo, hi = wilson(self.matched, self.compared)
        return {"model": self.model, "field": self.field, "orders": self.orders, "agreed": self.agreed,
                "agreement": self.agreement, "no_majority": self.no_majority, "compared": self.compared,
                "matched": self.matched, "accuracy": self.accuracy, "range95": [round(lo, 4), round(hi, 4)],
                "cant_tell": self.cant_tell, "bad_key": self.bad_key,
                "disagreements": [[r, list(a)] for r, a in self.disagreements[:20]]}


def load_runs(paths: Iterable[str]) -> list[dict]:
    import json
    out = []
    for p in paths:
        with open(p, encoding="utf-8") as fh:
            out += [json.loads(line) for line in fh if line.strip()]
    return out


def score_runs(runs: list[dict], key_rows: list[dict] | None = None) -> dict[str, dict[str, RunFieldScore]]:
    """{model label: {field: RunFieldScore}}. A model label is
    "<model_version> / <extractor_version>"; two extractor versions of one
    model are scored apart. key_rows are read_label_sheet() rows (or dicts of
    the same shape); fields the key does not have are scored for agreement only."""
    grouped: dict[str, dict[tuple, dict[int, dict]]] = {}
    fields: dict[str, list[str]] = {}
    for r in runs:
        label = f"{r.get('model_version') or '(no model)'} / {r.get('extractor_version') or '-'}"
        key = (str(r["index_key"]), str(r["record_id"]), int(r.get("opinion_no") or 1))
        by_run = grouped.setdefault(label, {}).setdefault(key, {})
        run = int(r["run"])
        if run in by_run:
            raise ValueError(f"{label}: run {run} of {key[1]} appears twice")
        by_run[run] = r.get("answers") or {}
        seen = fields.setdefault(label, [])
        seen += [f for f in by_run[run] if f not in seen]
    key_by = {row["key"]: row for row in (key_rows or [])}
    out: dict[str, dict[str, RunFieldScore]] = {}
    for label, orders in grouped.items():
        scores = {f: RunFieldScore(label, f) for f in fields[label]}
        for key, by_run in sorted(orders.items()):
            answers_by_field = {f: [by_run[k].get(f) for k in sorted(by_run)] for f in scores}
            krow = key_by.get(key)
            for f, s in scores.items():
                answers = answers_by_field[f]
                if len(answers) >= 2:
                    s.orders += 1
                    if len({canonical_answer(a) for a in answers}) == 1:
                        s.agreed += 1
                    else:
                        s.disagreements.append((key[1], answers))
                maj = majority_answer(answers)
                if maj is None and len(answers) >= 2:
                    s.no_majority += 1
                if krow is None or f not in krow or _blank(krow[f]):
                    continue
                if is_cant_tell(krow[f]):
                    s.cant_tell += 1
                    continue
                if not _key_readable(f, krow[f]):
                    s.bad_key += 1
                    continue
                s.compared += 1
                if maj is not None and key_matches(f, krow[f], maj):
                    s.matched += 1
        out[label] = scores
    return out


def low_agreement(scores: dict[str, dict[str, RunFieldScore]],
                  min_agreement: float = DEFAULT_MIN_AGREEMENT) -> dict[str, list[str]]:
    return {label: [f for f, s in by_field.items() if s.agreement is not None and s.agreement < min_agreement]
            for label, by_field in scores.items()}


def format_runs_report(scores: dict[str, dict[str, RunFieldScore]],
                       min_agreement: float = DEFAULT_MIN_AGREEMENT) -> str:
    lines = []
    for label, by_field in scores.items():
        lines += [f"Repeat runs: {label}", "",
                  f"{'field':24s} {'orders':>6s} {'all runs agree':>15s} {'no majority':>12s} "
                  f"{'key n':>6s} {'accuracy (majority)':>20s} {'95% range':>14s}"]
        for f, s in by_field.items():
            agr = f"{s.agreed}/{s.orders} {s.agreement:5.0%}" if s.orders else "-"
            if s.compared:
                lo, hi = wilson(s.matched, s.compared)
                acc, rng = f"{s.matched}/{s.compared} {s.accuracy:5.0%}", f"{lo:6.1%}-{hi:6.1%}"
            else:
                acc, rng = "no key", ""
            lines.append(f"{f:24s} {s.orders:6d} {agr:>15s} {s.no_majority:12d} {s.compared:6d} {acc:>20s} {rng:>14s}")
        low = low_agreement({label: by_field}, min_agreement)[label]
        lines += ["", f"Agreement below {min_agreement:.0%}: " + (", ".join(low) if low else "none"), ""]
    lines.append("Agreement: orders where every run gave the same answer. Accuracy: the answer more than half "
                 "the runs gave, against the answer key; an order with no such answer counts as wrong.")
    return "\n".join(lines)
