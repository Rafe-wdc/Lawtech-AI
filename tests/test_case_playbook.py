"""The cheque-dishonour playbook says what the advocate said on 2026-12-07.

These tests pin the data, not behaviour: a change to a confirmed row must be a
deliberate edit here too. Fast suite: no database, no AWS, no network.
"""
from __future__ import annotations

import pytest

from core.case_playbook import Playbook, all_playbooks, load_playbook
from core.case_rules import load_rules


@pytest.fixture(scope="module")
def pb() -> Playbook:
    p = load_playbook("cheque_dishonour_ni138")
    assert p is not None
    return p


def test_every_registered_playbook_validates():
    assert "cheque_dishonour_ni138" in all_playbooks()


def test_unknown_or_blank_matter_type_has_no_checklist():
    assert load_playbook("matrimonial") is None
    assert load_playbook("") is None
    assert load_playbook(None) is None


def test_lookup_is_case_and_space_insensitive(pb):
    assert load_playbook("  Cheque_Dishonour_NI138 ") is pb


def test_b1_six_rows_plus_three_confirmed_additions(pb):
    by_status = {}
    for e in pb.elements:
        by_status.setdefault(e.status, []).append(e.id)
    assert by_status["draft"] == ["debt"]
    assert by_status["confirmed"] == [
        "presented_in_time", "dishonoured", "notice_in_time", "not_paid_in_15_days", "complaint_in_time",
        "territorial_jurisdiction", "complainant_standing", "company_drawer_persons",
    ]
    assert "provisional" not in by_status
    additions = [pb.element(i) for i in ("territorial_jurisdiction", "complainant_standing",
                                         "company_drawer_persons")]
    assert all(e.switch == "b1_additions" and e.proof == "advocate_review" for e in additions)
    assert all("11 Dec 2026" in (e.lawyer_answer or "") for e in additions)       # Q1: yes
    assert all(n.status == "confirmed" for e in pb.elements for n in list(e.flags) + list(e.notes))


def test_b1_corrections_are_the_advocates_words(pb):
    assert pb.element("presented_in_time").lawyer_answer == (
        "Keep. Validity is 3 months from the date on the cheque.")
    assert pb.element("notice_in_time").lawyer_answer == (
        "Within 30 days of the payee's receipt of information from the bank")
    assert pb.element("not_paid_in_15_days").lawyer_answer == (
        "The drawer failed to pay within 15 days of receipt of the notice")
    assert "Section 142(1)(b)" in pb.element("complaint_in_time").lawyer_answer
    assert "condone" in pb.element("complaint_in_time").lawyer_answer
    d = pb.element("dishonoured")
    assert d.proof == "document_field" and d.field == "return_memo.reason"
    assert any(f.status == "confirmed" and "advocate review" in f.text for f in d.flags)


def test_provisional_switches_all_exist_in_rules(pb):
    rules = load_rules()
    missing = pb.provisional_switches() - set(rules.provisional)
    assert not missing, missing


def test_switches_off_drop_the_switched_rows(pb):
    on = pb.active_elements(lambda _s: True)
    off = pb.active_elements(lambda _s: False)
    assert [e.id for e in off] == [e.id for e in on][:6]
    assert [e.order for e in on] == list(range(1, 10))


def test_default_switches_include_the_additions(pb):
    rules = load_rules()
    ids = [e.id for e in pb.active_elements(rules.provisional_enabled)]
    assert "territorial_jurisdiction" in ids and len(ids) == 9


def test_b2_every_checklist_row_has_documents_and_often_missing_marks(pb):
    for eid in ["debt", "presented_in_time", "dishonoured", "notice_in_time",
                "not_paid_in_15_days", "complaint_in_time"]:
        assert pb.documents_for(eid), eid
    often = {d.name for g in pb.documents for d in g.items if d.often_missing}
    assert often == {
        "Signed written agreement", "Bank's covering letter",
        "Postal receipt showing the date sent", "Signed acknowledgement due (AD) card",
    }
    # the advocate's additions are labelled as his, our draft items as ours
    names = {d.name: d.status for g in pb.documents for d in g.items}
    assert names["Bank statement of the payee"] == "confirmed"
    assert names["Invoice"] == "draft"
    assert names["Bank return memo stating the reason"] == "draft"


def test_b3_four_deadlines_count_from_what_the_advocate_said(pb):
    ids = [d.id for d in sorted(pb.deadlines, key=lambda d: d.order)]
    assert ids == ["validity", "notice_30_days", "payment_15_days", "complaint_1_month"]
    v = pb.deadline("validity")
    assert v.period.months == 3 and "date written on the cheque" in v.counts_from.lower()
    n = pb.deadline("notice_30_days")
    assert n.period.days == 30
    assert "received" in n.counts_from and "memo date" in n.lawyer_answer
    assert "flag" in n.when_unknown.lower() and "memo" in n.when_unknown.lower()
    p = pb.deadline("payment_15_days")
    assert p.period.days == 15
    assert any("Refusal" in s for s in p.service_rules)
    assert any("tracking" in s for s in p.service_rules)
    c = pb.deadline("complaint_1_month")
    assert c.period.months == 1 and "first day" in c.counts_from.lower()
    assert pb.display.always_show_counted_from_and_computed is True
    assert all(d.status == "confirmed" for d in pb.deadlines)


def test_deadlines_are_flag_only_under_d1(pb):
    rules = load_rules()
    assert rules.statement_mode(pb.display.deadline_statement_rule) == "flag"
    assert pb.display.absent_document_phrase in rules.phrases


def test_b4_defence_frequencies(pb):
    freq = {d.id: d.frequency for d in pb.defences}
    assert freq["security_cheque"] == "common"
    assert freq["no_debt"] == "common"
    assert freq["notice_not_served"] == "common"
    assert freq["blank_cheque_misused"] == "common"
    assert freq["time_barred"] == "occasional"
    assert freq["amount_exceeds_debt"] == "occasional"
    assert freq["altered_after_signing"] == "rare"
    other = [d for d in pb.defences if d.group == "other"]
    assert len(other) == 4 and all(d.frequency == "occasional" for d in other)


def test_b5_seven_stages_in_order_with_known_hints(pb):
    names = [s.name for s in sorted(pb.stages, key=lambda s: s.order)]
    assert names[0] == "Cheque bounced, no notice yet" and names[-1] == "Evidence"
    assert len(names) == 7
    assert any("143A" in a for a in pb.stages[4].next_actions)
    assert any("145" in a for a in pb.stages[6].next_actions)


def test_no_absence_wording_anywhere(pb):
    blob = pb.model_dump_json().lower()
    assert "does not exist" not in blob


def test_dates(pb):
    assert str(pb.answers_dated) == "2026-12-07"
    assert str(pb.proposals_dated) == "2026-12-09"
    assert str(pb.confirmation_due) == "2026-12-15"
    assert str(pb.confirmed_on) == "2026-12-11" and pb.confirmed_by == "Sagar Dipak Giri"
