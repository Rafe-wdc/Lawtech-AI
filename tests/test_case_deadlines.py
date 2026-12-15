"""Deadline arithmetic (B3): the code counts, the model only supplies anchors.
Fast suite: no database, no AWS, no network."""
from __future__ import annotations

from datetime import date

import pytest

from core.case_deadlines import add_period, compute_deadlines, dates_in, month_only, other_dates, parse_iso_date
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
    assert p.status == "computed_uncertain" and any("client's word only" in f for f in p.flags)
    c = rows["complaint_1_month"]
    assert c.status == "computed_uncertain" and any("the step before it is" in f for f in c.flags)


def test_unknown_anchor_kinds_and_bad_dates_are_ignored(pb):
    anchors = [{"kind": "moon_phase", "date": "2026-01-01"}, _a("cheque_date", "not a date"),
               _a("cheque_date", "2026-02-01")]
    rows = {r.deadline_id: r for r in compute_deadlines(pb, anchors, TODAY)}
    assert rows["validity"].counted_from_date == "2026-02-01"


# ---- two dates for one event, Sundays, plain wording (review of a live brief, 15 Dec 2026)

def _side(statement, label="D3", page=2, quote=""):
    return {"statement": statement, "cites": [{"doc_id": "x", "label": label, "page": page, "quote": quote}]}


def _receipt(d="2026-03-17"):
    return _a("notice_receipt_date", d, cites=[{"doc_id": "x", "label": "D2", "page": 2},
                                               {"doc_id": "y", "label": "D3", "page": 2}])


DELIVERED = _side("Tracking shows the article delivered to the addressee on 17.03.2026.")
REFUSED = _side("The same report shows it returned to sender, refused, on 21/03/2026.")


@pytest.mark.parametrize("sides", [(DELIVERED, REFUSED), (REFUSED, DELIVERED)])
def test_a_reported_contradiction_makes_the_row_uncertain_and_shows_both_ends(pb, sides):
    con = [{"topic": "Delivery of the notice", "source_a": sides[0], "source_b": sides[1]}]
    rows = {r.deadline_id: r for r in compute_deadlines(pb, [_receipt()], TODAY, con)}
    p = rows["payment_15_days"]
    assert (p.counted_from_date, p.computed_date) == ("2026-03-17", "2026-04-01")     # the count itself is unchanged
    assert p.status == "computed_uncertain"
    assert p.flags == ["The papers also show 21 Mar 2026 for the date the notice was received or refused (D3 p.2). "
                       "Counted from 21 Mar 2026, the last date would be 5 Apr 2026."]
    c = rows["complaint_1_month"]
    assert c.computed_date == "2026-05-02" and c.status == "computed_uncertain"
    assert any("If that step ended on 5 Apr 2026, the last date here would be 6 May 2026." in f for f in c.flags)


def test_two_dated_anchors_of_one_kind_are_both_reported(pb):
    rows = {r.deadline_id: r for r in compute_deadlines(pb, [_receipt(), _receipt("2026-03-21")], TODAY)}
    p = rows["payment_15_days"]
    assert p.counted_from_date == "2026-03-17" and p.status == "computed_uncertain"
    assert "21 Mar 2026" in p.flags[0] and "D2 p.2, D3 p.2" in p.flags[0]


@pytest.mark.parametrize("a,b", [
    # same date on both sides: the dispute is about something else
    (_side("Article delivered on 17.03.2026."), _side("Article refused on 17.03.2026.")),
    # two dates, but one side does not speak about delivery
    (_side("Article delivered on 17.03.2026."), _side("The ledger closes on 21.03.2026.")),
    # neither side gives the date the row counts from
    (_side("Article delivered on 18.03.2026."), _side("Article refused on 21.03.2026.")),
    # the other date already belongs to another event
    (_side("Article delivered on 17.03.2026."), _side("Article sent for delivery on 12.03.2026.")),
    # a document the start date was not read from
    (_side("Article delivered on 17.03.2026.", label="D7"), _side("Article refused on 21.03.2026.", label="D7")),
])
def test_unrelated_contradictions_leave_the_deadline_alone(pb, a, b):
    anchors = [_receipt(), _a("notice_sent_date", "2026-03-12")]
    assert other_dates(anchors, [{"topic": "x", "source_a": a, "source_b": b}]) == {}
    rows = {r.deadline_id: r for r in compute_deadlines(pb, anchors, TODAY, [{"topic": "x", "source_a": a, "source_b": b}])}
    assert rows["payment_15_days"].status == "computed" and rows["payment_15_days"].flags == []


def test_a_sunday_is_flagged_for_the_court_filing_only(pb):
    # received 17 Mar -> 15 days end 1 Apr -> complaint by 2 May 2026 (Saturday); one day later is a Sunday
    sat = {r.deadline_id: r for r in compute_deadlines(pb, [_receipt()], TODAY)}["complaint_1_month"]
    assert date.fromisoformat(sat.computed_date).weekday() == 5 and not any("Sunday" in f for f in sat.flags)
    anchors = [_receipt("2026-03-18")]
    rows = {r.deadline_id: r for r in compute_deadlines(pb, anchors, TODAY)}
    c = rows["complaint_1_month"]
    assert c.computed_date == "2026-05-03" and c.status == "computed"           # the date itself is not moved
    assert any(f.startswith("3 May 2026 is a Sunday.") and "court holidays" in f for f in c.flags)
    filed = compute_deadlines(pb, anchors + [_a("complaint_filed_date", "2026-04-20")], TODAY)
    assert not any("Sunday" in f for r in filed for f in r.flags)               # filed in time: nothing to warn about
    v = {r.deadline_id: r for r in compute_deadlines(pb, [_a("cheque_date", "2026-02-03")], TODAY)}["validity"]
    assert date.fromisoformat(v.computed_date).weekday() == 6 and not any("Sunday" in f for f in v.flags)


def test_flags_never_show_internal_names(pb):
    cases = [[_a("cheque_date", "2026-01-10"), _a("memo_date", "2026-04-16")],
             [_a("notice_receipt_date", "2026-05-14", certainty="inferred")], [_receipt(), _receipt("2026-03-21")], []]
    for anchors in cases:
        for r in compute_deadlines(pb, anchors, TODAY):
            assert not any("_" in f or "D1 row" in f for f in r.flags), r.flags


def test_dates_are_read_day_first_in_the_forms_indian_papers_use():
    assert dates_in("on 17.03.2026, 18/3/2026 and 2026-03-19") == {date(2026, 3, 17), date(2026, 3, 18), date(2026, 3, 19)}
    assert dates_in("21st March, 2026; March 22, 2026; 23 Mar. 2026") == {date(2026, 3, 21), date(2026, 3, 22), date(2026, 3, 23)}
    assert dates_in("No. 000123, Rs. 5,000/-, 31.02.2026, March 2026, p.2") == set()
    assert month_only(date(2024, 8, 1), "advanced between August 2024 and September 2024")
    assert not month_only(date(2024, 8, 1), "paid on 01.08.2024, in August 2024")
    assert not month_only(date(2024, 8, 5), "in August 2024") and not month_only(None, "August 2024")
