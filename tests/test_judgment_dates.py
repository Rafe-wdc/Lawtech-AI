"""Decision dates of High Court judgments: header first, then the index date
checked against the case-number year, then that year alone; tenure flag."""

from __future__ import annotations

from datetime import date

import pytest

from core import judgment_dates as d

TODAY = date(2026, 12, 3)
BODY = " The learned counsel for the applicant submitted that the applicant is in custody. " * 20


# ---------------------------------------------------------------------------
# The header date, in the formats the courts print
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("text, iso", [
    # Gujarat
    ("R/CR.MA/19375/2020 ORDER IN THE HIGH COURT OF GUJARAT AT AHMEDABAD CORAM: HONOURABLE THE CHIEF "
     "JUSTICE MR. VIKRAM NATH Date : 21/12/2020 ORAL ORDER", "2020-12-21"),
    # Bombay: bold headings printed three times
    ("CORAMCORAMCORAM : ABHAY S. OKA, J. DATEDDATEDDATED : 20th JANUARY, 2006. : 20th JANUARY, 2006.",
     "2006-01-20"),
    # Kerala
    ("PRESENT : THE HONOURABLE MR. JUSTICE HARUN-UL-RASHID MONDAY, THE 19TH MAY 2008 / 29TH VAISAKHA 1930 "
     "Bail ApplNo. 3237 of 2008", "2008-05-19"),
    ("PRESENT: THE HONOURABLE MR. JUSTICE DEVAN RAMACHANDRAN FRIDAY, THE 21ST DAY OF OCTOBER 2016/29TH "
     "ASWINA, 1938 WP(Crl.).No. 338 of 2016", "2016-10-21"),
    # Delhi
    ("IN THE HIGH COURT OF DELHI AT NEW DELHI CRL.A. 384/2000 Decision on : 5th May 2009 PANKAJ", "2009-05-05"),
    ("BAIL APPLN.1139/2017 Date of Decision: 13th June, 2017 ANSHUMAN", "2017-06-13"),
    # Orissa, with OCR spacing inside the numbers
    ("BLAPL No. 9537 of 202 0 CORAM: THE CHIEF JUSTICE Order No. ORDER 04 .0 6 .2021 03 . 1. This matter",
     "2021-06-04"),
    # "Reserved on" is skipped for "Pronounced on"
    ("Reserved on : 10.01.2025 Pronounced on : 15.01.2025 CORAM : X, J.", "2025-01-15"),
])
def test_header_date(text, iso):
    assert d.header_date(text, TODAY)[0] == iso


@pytest.mark.parametrize("text", [
    None, "",
    "CORAM: X, J. 1. Heard. The Sessions Judge decided on 12.03.2019 that the accused be released.",
    "The FIR dated 05.04.2019 was registered at the police station.",
    "Date : 31/02/2020 ORAL ORDER",                 # no such day
    "Date : 21/12/2030 ORAL ORDER",                 # in the future
])
def test_no_header_date(text):
    assert d.header_date(text, TODAY)[0] is None


def test_header_line_beats_a_dated_document_in_the_prayer():
    # real Kerala layout: the weekday line under PRESENT is the decision date; the prayer
    # mentions an order "dated : 30.05.2014"
    text = ("IN THE HIGH COURT OF KERALA AT ERNAKULAM PRESENT: THE HONOURABLE MR. JUSTICE DEVAN RAMACHANDRAN "
            "TUESDAY, THE 28TH DAY OF FEBRUARY 2017/9TH PHALGUNA, 1938 WP(C).No. 1234 of 2016 PETITIONER: X "
            "To quash Ext.P5 order dated : 30.05.2014 issued by the 2nd respondent." + BODY)
    assert d.header_date(text, TODAY)[0] == "2017-02-28"
    # but an explicit "Pronounced on" label anywhere in the header wins
    assert d.header_date("Date : 10/01/2025 ... CORAM : X, J. Pronounced on : 15.01.2025", TODAY)[0] == "2025-01-15"


def test_header_date_before_the_case_was_filed_is_skipped():
    text = "Date : 12/03/2015 ... R/CR.MA/19375/2020 ... Pronounced on : 21.12.2020"
    assert d.header_date(text, TODAY, min_year=2020)[0] == "2020-12-21"


@pytest.mark.parametrize("case_no, text, year", [
    ("R/CR.MA/19375/2020", None, 2020),
    ("", "IN THE HIGH COURT OF KERALA Bail Appl.No. 3237 of 2008()", 2008),
    ("", "IN THE HIGH COURT OF DELHI + W.P.(C) 985/2014 RFN PRAMOD KUMAR", 2014),
    ("", "IN THE HIGH COURT OF ORISSA AT CUTTACK BLAPL No.2820 of 2021 J. Rohit Rao", 2021),
    # judgements_v2 `case_no` of the 2025-26 Bombay loads
    ("BA/3072/2026", None, 2026),
    ("ABA/226/2025", None, 2025),
    # a v2 `case_no` with no separator: the year comes from the case title in the text
    ("133092024", "HIGH COURT FOR THE STATE OF TELANGANA MAIN CASE No:Crl.P.No.13309 of 2024", 2024),
    (None, "no number here", None),
])
def test_case_number_year(case_no, text, year):
    assert d.case_number_year(case_no, text) == year


# ---------------------------------------------------------------------------
# Resolution order and flags
# ---------------------------------------------------------------------------

def test_header_date_wins_over_a_day_as_year_index_date():
    # "26 November 2010" stored as 2026-11-10
    text = "W.P.(C) 1234/2010 ... Date : 26/11/2010 ORAL JUDGMENT" + BODY
    r = d.resolve_decision_date("2026-11-10", text, today=TODAY)
    assert (r.date, r.source) == ("2010-11-26", "header")
    assert "index_date_differs" in r.flags and r.changed


def test_index_date_kept_when_the_case_year_agrees():
    r = d.resolve_decision_date("2019-03-04", "BAIL APPLN. 77/2018 ..." + BODY, today=TODAY)
    assert (r.date, r.source, r.flags) == ("2019-03-04", "index", [])
    assert not r.changed


def test_index_date_before_the_case_year_falls_back_to_the_case_year():
    r = d.resolve_decision_date("2011-05-20", "Criminal Bail Application No. 455 of 2024 ..." + BODY, today=TODAY)
    assert (r.date, r.year, r.source) == (None, 2024, "case_number_year")
    assert "index_year_outside_case_year" in r.flags


def test_impossible_index_date_is_flagged():
    r = d.resolve_decision_date("2031-01-01", "No number" + BODY, today=TODAY)
    assert r.source == "none" and "index_date_impossible" in r.flags
    r = d.resolve_decision_date("2031-01-01", "W.P.(C) 985/2014" + BODY, today=TODAY)
    assert (r.year, r.source) == (2014, "case_number_year")


def test_index_date_without_a_case_number_is_kept_but_unchecked():
    r = d.resolve_decision_date("2017-06-13", "no number" + BODY, today=TODAY)
    assert r.source == "index" and "unchecked" in r.flags


# ---------------------------------------------------------------------------
# judgements_v2 stores judgment_date in two formats
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("value, iso", [
    ("2026-10-29", "2026-10-29"),
    ("29-10-2026", "2026-10-29"),           # newest Bombay loads in judgements_v2
    ("2025-01-27T00:00:00", "2025-01-27"),
    ("5-3-2025", "2025-03-05"),
    ("31-02-2026", None),                    # no such day
    ("2026/10/29", None),
    ("", None),
    (None, None),
])
def test_read_index_date(value, iso):
    assert d.read_index_date(value) == iso


# real case number of a record stored with "29-10-2026"; the text carries no date
NO_HEADER_DATE = ("48-WP-13735-2024=.doc IN THE HIGH COURT OF JUDICATURE AT BOMBAY CIRCUIT BENCH AT KOLHAPUR CIVIL "
                  "APPELLATE JURISDICTION WRIT PETITION NO. 13735 OF 2024 ..." + BODY)


@pytest.mark.parametrize("stored", ["29-10-2026", "2026-10-29"])
def test_no_header_date_keeps_the_stored_date_in_either_format(stored):
    r = d.resolve_decision_date(stored, NO_HEADER_DATE, "WP/13735/2024", today=TODAY)
    assert (r.date, r.year, r.source, r.flags) == ("2026-10-29", 2026, "index", [])
    assert r.index_date == "2026-10-29" and not r.changed


@pytest.mark.parametrize("stored", ["29-10-2026", "2026-10-29"])
def test_header_date_same_as_the_stored_date_in_either_format_is_no_change(stored):
    text = "CORAM : SHIVKUMAR DIGE, J. DATE : 29th OCTOBER, 2026 P.C. : 1." + BODY
    r = d.resolve_decision_date(stored, text, "WP/13735/2024", today=TODAY)
    assert (r.date, r.source, r.flags) == ("2026-10-29", "header", []) and not r.changed


def test_header_date_after_an_earlier_stored_listing_date_in_dd_mm_yyyy():
    # new Bombay loads store an earlier date (from the file name); the header and signature agree on the later one
    text = "CORAM : SHIVKUMAR DIGE, J. DATE : 21st NOVEMBER, 2025 1. Heard." + BODY
    r = d.resolve_decision_date("06-11-2025", text, "IA/5268/2024", today=TODAY)
    assert (r.date, r.source) == ("2025-11-21", "header")
    assert r.flags == ["index_date_differs"] and r.index_date == "2025-11-06"


def test_unreadable_or_impossible_stored_date_in_either_format_is_flagged():
    for stored in ("31-02-2026", "01-01-2031", "2031-01-01"):
        r = d.resolve_decision_date(stored, NO_HEADER_DATE, "WP/13735/2024", today=TODAY)
        assert (r.year, r.source) == (2024, "case_number_year") and "index_date_impossible" in r.flags, stored


def test_outside_tenure_is_flagged():
    tenure = ("2011-02-17", "2022-05-08")
    inside = d.resolve_decision_date(None, "Date : 21/12/2020" + BODY, tenure=tenure, today=TODAY)
    assert "outside_tenure" not in inside.flags
    after = d.resolve_decision_date(None, "Date : 21/12/2023" + BODY, tenure=tenure, today=TODAY)
    assert "outside_tenure" in after.flags
    # a year only is outside only if the whole year is
    year_only = d.resolve_decision_date(None, "W.P.(C) 985/2022" + BODY, tenure=tenure, today=TODAY)
    assert year_only.source == "case_number_year" and "outside_tenure" not in year_only.flags
    sitting = d.resolve_decision_date(None, "Date : 21/12/2025" + BODY, tenure=("2016-10-05", None), today=TODAY)
    assert "outside_tenure" not in sitting.flags


def test_shipped_tenure_file_covers_every_registry_court():
    from core.judge_registry import load_registry
    tenures = d.load_tenure()
    for judge in load_registry().judges:
        for src in judge.sources:
            for court in (src.court_names or ("supreme court of india",)):
                span = d.tenure_for(tenures, judge.judge_id, court)
                assert span and span[0], (judge.judge_id, court)
    # judgements_v2 records say "odisha high court"; the registry (and the old index) say "odisa"
    for court in ("odisha high court", "odisa high court", "Orissa High Court"):
        assert d.tenure_for(tenures, "hc-s-muralidhar", court) == ("2021-01-04", "2023-08-07")


def test_judgements_v2_bombay_order_header():
    # layout of the 2025-26 Bombay loads in judgements_v2
    text = ("50 - BA - 3072 - 2026.docx Rushi IN THE HIGH COURT OF JUDICATURE AT BOMBAY CRIMINAL APPELLATE "
            "JURISDICTION CRIMINAL BAIL APPLICATION NO. 3072 OF 2026 Ganesh Maruti Kathewade ... Applicant "
            "V/s. State of Maharashtra ... Respondent CORAM : MILIND N. JADHAV, J. RESERVED ON : 30 SEPTEMBER 2026 "
            "PRONOUNCED ON : 13 OCTOBER 2026 P.C.: 1. Heard." + BODY)
    r = d.resolve_decision_date("2026-10-13", text, "BA/3072/2026", today=TODAY)
    assert (r.date, r.source, r.flags) == ("2026-10-13", "header", [])
