"""Blind label sheet and scorer for the judgment facts table (core/judgment_facts_eval.py,
scripts/judgment_facts_sheet.py)."""

from __future__ import annotations

import importlib.util
from datetime import datetime
from pathlib import Path

import pytest
from openpyxl import load_workbook

from core import judgment_facts_eval as ev
from core.judgment_facts import FactRow, FieldValue

RECORDS = [
    ev.RecordMeta("judgments", "HCBM010262992025_2025-11-25_8", 1, "bombay high court",
                  "RAMESH NIWAS CO OP. HSG. SOC. LTD v. DIVISIONAL JOINT REGISTRAR", "WP/6822/2025", "2025-11-25",
                  "https://indian-high-court-judgments.s3.ap-south-1.amazonaws.com/x.pdf"),
    ev.RecordMeta("sci_judgments", "39194", 1, "Supreme Court of India",
                  "SATINDER SINGH BHASIN VS GOVERNMENT OF NCT OF DELHI", "W.P.(Crl.) No. 242/2019", "2019-11-06", None),
]


@pytest.fixture
def sheet(tmp_path):
    path = str(tmp_path / "Judgment_Facts_Label_Check.xlsx")
    ev.build_label_sheet(RECORDS, path)
    return path


# ---------------------------------------------------------------------------
# The sheet
# ---------------------------------------------------------------------------

def test_sheet_is_blind_and_has_an_empty_answer_cell_for_every_field(sheet):
    wb = load_workbook(sheet)
    assert wb.sheetnames == [ev.HOWTO_NAME, ev.SHEET_NAME]
    ws = wb[ev.SHEET_NAME]
    codes = [c.value for c in ws[2]]
    assert codes[:5] == ["#", "Court", "Case", "Date (index)", "PDF"]
    assert codes[5:5 + len(ev.SHEET_FIELDS)] == list(ev.SHEET_FIELDS)
    assert codes[-3:] == ["index_key", "record_id", "opinion_no"]
    assert ws.row_dimensions[2].hidden
    for code in ("index_key", "record_id", "opinion_no"):
        assert ws.column_dimensions[ws.cell(row=1, column=codes.index(code) + 1).column_letter].hidden
    for r in range(ev.FIRST_ROW, ev.FIRST_ROW + len(RECORDS)):
        assert all(ws.cell(row=r, column=codes.index(f) + 1).value is None for f in ev.SHEET_FIELDS)
    first = ev.FIRST_ROW
    assert ws.cell(row=first, column=5).hyperlink.target == RECORDS[0].pdf_url
    assert ws.cell(row=first, column=codes.index("record_id") + 1).value == "HCBM010262992025_2025-11-25_8"
    assert "court" not in codes[5:]                      # the court is shown, not asked


def test_dropdowns_offer_the_allowed_values_and_cant_tell(sheet):
    ws = load_workbook(sheet)[ev.SHEET_NAME]
    formulas = {dv.formula1.strip('"') for dv in ws.data_validations.dataValidation}
    assert "allowed,dismissed,partly_allowed,remanded,withdrawn,disposed_other,can't tell" in formulas
    assert "appeal,revision,application,writ,can't tell" in formulas
    assert "yes,no,can't tell" in formulas
    assert len(formulas) == 7       # opinion_type, matter_type, posture, filed_by, outcome, result_for_accused, is_substantive


def test_how_to_fill_sheet_has_instructions_allowed_values_and_an_example(sheet):
    how = load_workbook(sheet)[ev.HOWTO_NAME]
    text = " ".join(str(c.value) for row in how.iter_rows() for c in row if c.value is not None)
    assert "Do not look at any answer the system produced" in text
    assert "can't tell" in text and "partly_allowed" in text and "IPC 307; CrPC 439" in text
    assert "Checked by" in text


def test_read_back_a_filled_sheet(sheet, tmp_path):
    wb = load_workbook(sheet)
    ws = wb[ev.SHEET_NAME]
    codes = [c.value for c in ws[2]]
    ws.cell(row=ev.FIRST_ROW, column=codes.index("outcome") + 1, value="allowed")
    ws.cell(row=ev.FIRST_ROW, column=codes.index("decision_date") + 1, value=datetime(2025, 11, 25))
    ws.cell(row=ev.FIRST_ROW + 1, column=codes.index("posture") + 1, value="can't tell")
    filled = str(tmp_path / "filled.xlsx")
    wb.save(filled)
    rows = ev.read_label_sheet(filled)
    assert [r["key"] for r in rows] == [("judgments", "HCBM010262992025_2025-11-25_8", 1), ("sci_judgments", "39194", 1)]
    assert rows[0]["outcome"] == "allowed" and rows[0]["decision_date"] == datetime(2025, 11, 25)
    assert rows[1]["posture"] == "can't tell" and rows[1]["outcome"] is None


def test_record_details_come_from_the_index(monkeypatch):
    from core import judgment_index as _jx
    hc_src = {"petitioner_names": "RAMESH NIWAS CO OP. HSG. SOC. LTD", "respondent_names": "DIVISIONAL JOINT REGISTRAR",
              _jx.CASE_NO_FIELD: "WP/6822/2025", "judgment_date": "25-11-2025", "court_name": "bombay high court"}
    sc_src = {"parties": "SATINDER SINGH BHASIN VS GOVERNMENT OF NCT OF DELHI", "case_no": "W.P.(Crl.) No. 242/2019",
              "judgment_date": "06-11-2019", "pdf_links": [{"url": "https://sc/39194.pdf"}]}

    class _ES:
        def __init__(self):
            self.bodies = []

        def search(self, index, body, request_timeout=None):
            self.bodies.append((index, body))
            src = sc_src if "supreme" in index else hc_src
            return {"hits": {"hits": [{"_id": i, "_source": src} for i in body["query"]["ids"]["values"]
                                      if i in ("HCBM010262992025_2025-11-25_8", "39194")]}}

    monkeypatch.setattr(_jx, "pdf_url", lambda src, title="", check_exists=True: "https://open/x.pdf")
    es = _ES()
    got = ev.load_record_meta([("judgments", "HCBM010262992025_2025-11-25_8", 1), ("sci_judgments", "39194", 2),
                               ("judgments", "missing", 1)], es=es)
    assert (got[0].court, got[0].case_no, got[0].date, got[0].pdf_url) == \
        ("bombay high court", "WP/6822/2025", "2025-11-25", "https://open/x.pdf")
    assert got[0].title == "RAMESH NIWAS CO OP. HSG. SOC. LTD v. DIVISIONAL JOINT REGISTRAR"
    assert (got[1].court, got[1].date, got[1].pdf_url, got[1].opinion_no) == \
        ("Supreme Court of India", "2019-11-06", "https://sc/39194.pdf", 2)
    assert got[2].court == "" and got[2].record_id == "missing"
    # the text is never fetched
    assert all(set(b["_source"]["excludes"]) >= {"*embedding*"} for _, b in es.bodies)


# ---------------------------------------------------------------------------
# Comparing answers
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("name, answer, stored, same", [
    ("outcome", "Partly allowed", "partly_allowed", True),
    ("outcome", "allowed", "dismissed", False),
    ("is_substantive", "yes", True, True),
    ("bench_size", 2, 2, True),
    ("bench_size", "1", 2, False),
    ("decision_date", datetime(2025, 11, 25), "2025-11-25", True),
    ("decision_date", "25-11-2025", "2025-11-25", True),
    ("decision_date", "25/11/2025", "2025-11-26", False),
    ("coram", "HON'BLE SHRI JUSTICE AMIT BORKAR", ["AMIT BORKAR"], True),
    ("coram", "A.S. GADKARI; DR. NEELA GOKHALE", ["NEELA GOKHALE", "A. S. GADKARI"], True),
    ("coram", "A.S. GADKARI", ["A.S. GADKARI", "NEELA GOKHALE"], False),
    ("author", "M.R. Shah, J.", "M.R. SHAH", True),
    ("author", "R.M. JOSHI", "M.T. JOSHI", False),
    ("statutes", "Section 302 IPC; s.439(2) Cr.P.C.", ["IPC 302", "CrPC 439(2)"], True),
    ("statutes", "Section 103 of the Bharatiya Nyaya Sanhita, 2023", ["BNS 103"], True),
    ("statutes", "BNSS 483", ["BNS 483"], False),
    ("statutes", "IPC 302", ["IPC 302", "IPC 34"], False),
])
def test_answers_match(name, answer, stored, same):
    assert ev.answers_match(name, answer, stored) is same


# ---------------------------------------------------------------------------
# Scoring
# ---------------------------------------------------------------------------

def _key(i):
    return ("judgments", f"r{i}", 1)


def _fact(i, **fields):
    return FactRow("judgments", f"r{i}", 1, "jf-1", fields={k: FieldValue(v, "q", "1", v is not None)
                                                            for k, v in fields.items()})


def test_score_against_the_bars():
    facts, rows = [], []
    for i in range(20):
        facts.append(_fact(i, outcome="dismissed" if i == 0 else "allowed",          # 19 of 20 right
                           posture="appeal" if i < 2 else "application",             # 18 of 20 right
                           filed_by="accused" if i >= 2 else None,                   # 2 nulls (quote not found)
                           relief_sought="regular bail"))
        rows.append({"key": _key(i), "outcome": "allowed", "posture": "application", "filed_by": "accused",
                     "relief_sought": "bail"})
    s = ev.score(rows, facts)
    assert (s["outcome"].compared, s["outcome"].matched, s["outcome"].passed) == (20, 19, True)       # 95% at 95%
    assert (s["posture"].matched, s["posture"].passed) == (18, False)                                 # 90% < 95%
    assert (s["filed_by"].matched, s["filed_by"].stored_null, s["filed_by"].passed) == (18, 2, True)  # 90% at 90%
    assert s["relief_sought"].scored is False and s["relief_sought"].passed is None
    assert s["relief_sought"].compared == 20
    lo, hi = s["outcome"].range95
    assert 0.75 < lo < 0.95 < hi <= 1.0


def test_cant_tell_blank_and_missing_rows_are_not_counted():
    facts = [_fact(1, outcome="allowed"), _fact(2, outcome="allowed")]
    rows = [{"key": _key(1), "outcome": "can't tell"},
            {"key": _key(2), "outcome": None},
            {"key": _key(3), "outcome": "allowed"},                 # no stored row for r3
            {"key": _key(2), "decision_date": "next week"}]         # an unreadable date
    s = ev.score(rows, facts)
    assert (s["outcome"].compared, s["outcome"].cant_tell, s["outcome"].unanswered, s["outcome"].not_extracted) == \
        (0, 1, 2, 1)
    assert s["outcome"].passed is None
    facts[1].fields["decision_date"] = FieldValue("2025-11-25", "q", "1", True)
    assert ev.score(rows, facts)["decision_date"].bad_answer == 1


def test_report_names_each_field_and_its_verdict():
    facts = [_fact(i, outcome="allowed", posture="writ") for i in range(10)]
    rows = [{"key": _key(i), "outcome": "allowed", "posture": "appeal" if i < 3 else "writ"} for i in range(10)]
    report = ev.format_report(ev.score(rows, facts), "jf-1", len(rows))
    line = {ln.split()[0]: ln for ln in report.splitlines() if ln and ln.split()[0] in ev.SHEET_FIELDS}
    assert "PASS" in line["outcome"] and "below the bar" in line["posture"]
    assert "no answers" in line["coram"] and "compare by hand" in line["relief_sought"]


def test_cli_record_parsing():
    spec = importlib.util.spec_from_file_location(
        "judgment_facts_sheet", Path(__file__).resolve().parent.parent / "scripts" / "judgment_facts_sheet.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    assert mod.parse_record("judgments:HCBM010262992025_2025-11-25_8") == \
        ("judgments", "HCBM010262992025_2025-11-25_8", 1)
    assert mod.parse_record("sci_judgments:39194:2") == ("sci_judgments", "39194", 2)
    for bad in ("39194", "other:1", "judgments:"):
        with pytest.raises(ValueError):
            mod.parse_record(bad)
