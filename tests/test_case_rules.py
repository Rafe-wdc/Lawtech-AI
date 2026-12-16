"""The brief rules say what the advocate said on 2026-12-07 (C1, C2, C4, D1, D3,
E1) and keep the 9 Dec proposal layer behind switches, each confirmed by him on
2026-12-11 at its 9 Dec value. Fast suite: no database, no AWS, no network."""
from __future__ import annotations

import pytest

from core.case_rules import Rules, load_rules


@pytest.fixture(scope="module")
def rules() -> Rules:
    return load_rules()


def test_section_order_matches_c1(rules):
    order = [s.id for s in rules.sections_in_order()]
    assert order == [
        "snapshot", "deadlines", "missing_documents", "chronology", "executive_summary", "facts",
        "next_steps", "issues", "applicable_law", "evidence_table", "strengths_and_risks",
        "questions_for_client", "unverified_claims", "document_inventory",
    ]
    assert order[:1] == ["snapshot"] and rules.section("snapshot").always_on_top
    assert rules.section("snapshot").limits == {"max_lines": 5}
    assert [s.id for s in rules.sections if s.rank] == ["deadlines", "missing_documents", "chronology"]
    assert rules.section("deadlines").rank == 1
    assert rules.section("missing_documents").rank == 2
    assert rules.section("chronology").rank == 3


def test_summary_facts_and_appendix(rules):
    s = rules.section("executive_summary").limits
    assert (s["min_sentences"], s["max_sentences"]) == (6, 8)
    assert rules.section("facts").subsections == ["proved_by_documents", "disputed", "client_word_only"]
    inv = rules.section("document_inventory")
    assert inv.placement == "appendix" and inv.collapsed and inv.placement_pending_confirmation
    main_only = [s.id for s in rules.sections_in_order(include_appendix=False)]
    assert main_only[-1] == "unverified_claims" and "document_inventory" not in main_only


def test_parties_are_folded_not_a_section(rules):
    p = rules.section("parties")
    assert p.placement == "folded" and p.position is None
    assert set(p.folded_into) == {"snapshot", "chronology"}


def test_d1_matrix_all_twelve_rows(rules):
    expected = {1: "flag", 2: "state", 3: "never", 4: "state", 5: "flag", 6: "never",
                7: "flag", 8: "never", 9: "state", 10: "state", 11: "never", 12: "flag"}
    assert {r.row: r.mode for r in rules.statement_rules} == expected
    assert rules.statement_mode("d1_06") == "never"
    assert "counted_from_date_shown" in rules.statement_rule(1).requires
    assert "phrase:absent_document" in rules.statement_rule(2).requires
    assert "retrieved_text_shown" in rules.statement_rule(4).requires
    assert "both_sources_shown" in rules.statement_rule(7).requires
    assert rules.statement_rule(9).requires == ["approval_status:pending"]
    assert rules.statement_rule(10).requires == ["approval_status:pending"]
    assert "evidence_only_no_conclusion" in rules.statement_rule(12).requires
    assert all(r.status == "confirmed" for r in rules.statement_rules)


def test_d3_phrases_exact(rules):
    assert rules.phrases["absent_document"] == "Not found in the uploaded documents"
    assert rules.phrases["brief_footer"] == (
        "AI-prepared from the uploaded documents only. For advocate review.")
    assert "does not exist" in rules.never_say_absent_as


def test_e1_permissions(rules):
    for kind in ("missing_document", "client_question"):
        for role in ("advocate", "associate"):
            assert rules.can_approve(kind, role) and rules.can_reject(kind, role)
    assert rules.can_approve("next_step", "associate") is True
    assert rules.can_approve("next_step", "associate", involves_filing_or_deadline=True) is False
    assert rules.can_approve("next_step", "advocate", involves_filing_or_deadline=True) is True
    assert rules.can_reject("next_step", "associate", involves_filing_or_deadline=True) is False
    assert rules.can_reject("next_step", "advocate", involves_filing_or_deadline=True) is True
    assert rules.can_approve("missing_document", "clerk") is False
    with pytest.raises(KeyError):
        rules.can_approve("unknown_kind", "advocate")


def test_every_switch_was_confirmed_by_the_advocate_on_11_dec(rules):
    assert rules.provisional, "no switches"
    assert rules.pending_switches() == []
    assert set(rules.confirmed_switches()) == set(rules.provisional)
    for sid, sw in rules.provisional.items():
        assert sw.status == "confirmed", sid
        if sid == "h3_recordings_india_only":       # changed later, see the test below
            continue
        assert sw.decided_by == "Sagar Dipak Giri" and str(sw.decided_on) == "2026-12-11", sid
        assert sw.source.startswith("proposal layer 2026-12-09") and "confirmed" in sw.source, sid
        assert sw.description and sw.if_no, sid


def test_the_three_sign_off_questions_landed(rules):
    assert rules.provisional_enabled("b1_additions") is True                      # Q1 yes
    assert rules.provisional_value("b1a_return_reason_mode") == "met_flagged"      # Q2 option B


def test_the_india_only_rule_for_recordings_was_lifted_on_16_dec(rules):
    sw = rules.switch("h3_recordings_india_only")
    assert sw.value is False and str(sw.decided_on) == "2026-12-16"
    assert "2026-12-11" in sw.source and "lifted" in sw.source      # the earlier answer stays on record
    assert sw.decided_by != "Sagar Dipak Giri"                      # the answer sheet names nobody
    assert "have agreed" in sw.description                          # lifted, but not without consent
    assert rules.provenance["recordings_rule_changed"] == "2026-12-16"


def test_lift_the_hold_list_is_present_with_stricter_defaults(rules):
    assert rules.provisional_enabled("b1_additions") is True
    assert rules.provisional_value("b1a_return_reason_mode") == "met_flagged"
    c3 = rules.provisional_value("c3_never_trust")
    assert len(c3) == 7
    for x in c3:
        # "state" is allowed only where the advocate's own D1 row conditions it
        assert x["handling"] in ("flag", "never") or (x["handling"] == "state" and x.get("condition")), x
    assert rules.provisional_value("e2_rejected_suggestions")["reopen"].startswith("only_if")
    assert rules.provisional_value("e3_client_questions_delivery") == "internal_only"
    assert rules.provisional_value("h1_purge")["grace_days"] == 7
    assert rules.provisional_value("h2_retention")["auto_delete_after_close"] is False
    assert rules.provisional_value("h4_client_direct_upload")["enabled"] is False


def test_unknown_switch_is_off(rules):
    assert rules.provisional_enabled("no_such_switch") is False


def test_c3_items_point_at_real_d1_rules(rules):
    for item in rules.provisional_value("c3_never_trust"):
        if item["rule"]:
            assert rules.statement_rule(item["rule"]).mode == item["handling"], item


def test_provenance(rules):
    assert rules.provenance["advocate_answers"] == "2026-12-07"
    assert rules.provenance["proposal_layer"] == "2026-12-09"
    assert rules.provenance["confirmation_due"] == "2026-12-15"
    assert "unknown" in rules.provenance["proposal_layer_note"].lower()
    assert rules.provenance["advocate_confirmation"] == "2026-12-11"
    assert rules.provenance["confirmed_by"] == "Sagar Dipak Giri"
    assert "highlighted" in rules.provenance["confirmation_note"]
