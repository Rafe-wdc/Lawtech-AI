"""Deadline arithmetic (B3): the code counts, the model only supplies anchors.
Fast suite: no database, no AWS, no network."""
from __future__ import annotations

from datetime import date

import pytest

from core.case_deadlines import add_period, compute_deadlines, parse_iso_date
from core.case_playbook import load_playbook

TODAY = date(2026, 6, 1)


@pytest.fixture(scope="module")
def pb():
    return load_playbook("cheque_dishonour_ni138")


def _a(kind, d, certainty="document", basis="", cites=None):
    return {"kind": kind, "date": d, "certainty": certainty, "basis": basis,
            "cites": cites or [{"doc_id": "x", "label": "D1", "page": 1}]}


def test_period_arithmetic_calendar_months_and_days():
    assert add_period(date(2026, 1, 31), months=1) == date(2026, 2, 28)     # clamped
    assert add_period(date(2026, 1, 10), months=3) == date(2026, 4, 10)
    assert add_period(date(2026, 4, 16), days=30) == date(2026, 5, 16)
    assert parse_iso_date("2026-04-16") == date(2026, 4, 16)
    assert parse_iso_date("16/04/2026") is None and parse_iso_date(None) is None


def test_full_chain_from_documented_anchors(pb):
    anchors = [
        _a("cheque_date", "2026-01-10"), _a("presentation_date", "2026-04-15"),
        _a("memo_date", "2026-04-16"), _a("memo_receipt_date", "2026-04-18"),
        _a("notice_sent_date", "2026-05-10"), _a("notice_receipt_date", "2026-05-14"),
        _a("complaint_filed_date", "2026-07-05"),
    ]
    rows = {r.deadline_id: r for r in compute_deadlines(pb, anchors, TODAY)}
    assert list(rows) == ["validity", "notice_30_days", "payment_15_days", "complaint_1_month"]
    v = rows["validity"]
    assert (v.counted_from_date, v.computed_date, v.status) == ("2026-01-10", "2026-04-10", "computed")
    assert v.checked_against_kind == "presentation_date" and v.overrun is True
    assert any("more than 3 months" in f for f in v.flags)
    n = rows["notice_30_days"]
    assert (n.counted_from_kind, n.counted_from_date, n.computed_date) == ("memo_receipt_date", "2026-04-18", "2026-05-18")
    assert n.overrun is False and n.status == "computed"
    p = rows["payment_15_days"]
    assert (p.counted_from_date, p.computed_date, p.status) == ("2026-05-14", "2026-05-29", "computed")
    c = rows["complaint_1_month"]
    assert c.counted_from_kind == "end of payment_15_days + 1 day(s)"
    assert (c.counted_from_date, c.computed_date) == ("2026-05-30", "2026-06-30")
    assert c.overrun is True and any("condonation" in f for f in c.flags)
    assert c.days_left == (date(2026, 6, 30) - TODAY).days
    assert all(r.mode == "flag" for r in rows.values())
    assert all(r.counted_from_date and r.computed_date for r in rows.values())


def test_fallback_anchor_is_flagged_as_uncertain_and_proxies_are_named(pb):
    anchors = [_a("cheque_date", "2026-01-10"), _a("memo_date", "2026-04-16")]
    rows = {r.deadline_id: r for r in compute_deadlines(pb, anchors, TODAY)}
    v = rows["validity"]
    assert v.checked_against_kind == "memo_date" and v.overrun is True
    assert any("latest possible date" in f for f in v.flags)
    n = rows["notice_30_days"]
    assert n.counted_from_kind == "memo_date" and n.status == "computed_uncertain"
    assert n.computed_date == "2026-05-16"
    assert any("uncertain" in f.lower() for f in n.flags)
    assert n.overrun is None                                   # nothing to check against


def test_unknown_start_carries_the_advocates_when_unknown_line(pb):
    rows = {r.deadline_id: r for r in compute_deadlines(pb, [], TODAY)}
    p = rows["payment_15_days"]
    assert p.status == "unknown" and p.computed_date is None
    assert p.flags == ["Flag: no proof of when the notice was received."]
    c = rows["complaint_1_month"]
    assert c.status == "unknown" and "could not be computed" in c.counted_from_basis
    assert any("could not be fixed" in f for f in c.flags)


def test_inferred_and_client_word_dates_are_uncertain(pb):
    anchors = [_a("notice_receipt_date", "2026-05-14", certainty="client_word")]
    rows = {r.deadline_id: r for r in compute_deadlines(pb, anchors, TODAY)}
    p = rows["payment_15_days"]
    assert p.status == "computed_uncertain" and any("client_word" in f for f in p.flags)
    c = rows["complaint_1_month"]
    assert c.status == "computed_uncertain" and any("inherits" in f for f in c.flags)


def test_unknown_anchor_kinds_and_bad_dates_are_ignored(pb):
    anchors = [{"kind": "moon_phase", "date": "2026-01-01"}, _a("cheque_date", "not a date"),
               _a("cheque_date", "2026-02-01")]
    rows = {r.deadline_id: r for r in compute_deadlines(pb, anchors, TODAY)}
    assert rows["validity"].counted_from_date == "2026-02-01"
