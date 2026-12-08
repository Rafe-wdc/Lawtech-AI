"""The judgment facts schema and the quote check (core/judgment_facts.py).

Quotes are checked against two real judgments (see test_judgment_paragraphs.py):
Ramesh Niwas (Bombay HC, 25 Nov 2025) and Satinder Singh Bhasin (Supreme
Court, 6 Nov 2019, words separated by U+00A0).
"""

from __future__ import annotations

from pathlib import Path

import pytest

from core import judgment_facts as jf
from core.judgment_facts import FactRow, FieldValue
from core.judgment_paragraphs import split_paragraphs

FIX = Path(__file__).parent / "fixtures" / "judgments"
RAMESH = (FIX / "bombay_HCBM010262992025_2025-11-25_8.txt").read_text(encoding="utf-8")
SC = (FIX / "sc_39194.txt").read_text(encoding="utf-8")

# Paragraph 16 of Ramesh Niwas, as printed: "The order dated 24 February 2025 passed by the Divisional \n
# Joint Registrar, Co-operative Societies, Mumbai is set aside."
SET_ASIDE = "The order dated 24 February 2025 passed by the Divisional Joint Registrar, Co-operative Societies, Mumbai is set aside."


# ---------------------------------------------------------------------------
# Allowed values
# ---------------------------------------------------------------------------

def test_fields_and_allowed_values_follow_the_plan():
    assert jf.FIELDS == ("court", "coram", "author", "opinion_type", "bench_size", "decision_date", "matter_type",
                         "posture", "filed_by", "relief_sought", "outcome", "result_for_accused", "statutes",
                         "is_substantive")
    assert jf.ALLOWED["outcome"] == ("allowed", "dismissed", "partly_allowed", "remanded", "withdrawn",
                                     "disposed_other")
    assert jf.ALLOWED["posture"] == ("appeal", "revision", "application", "writ")
    assert jf.ALLOWED["filed_by"] == ("state", "accused", "complainant", "victim", "other")
    assert jf.ALLOWED["result_for_accused"] == ("favourable", "unfavourable", "mixed", "unclear")
    assert jf.ALLOWED["opinion_type"] == ("sole", "majority", "concurrence", "dissent")
    assert not any(f.startswith(("bail_", "custody", "chargesheet")) for f in jf.FIELDS)   # bail fields wait


@pytest.mark.parametrize("name, value, stored", [
    ("outcome", "Partly allowed", "partly_allowed"),
    ("outcome", "partly-allowed", "partly_allowed"),
    ("filed_by", "State", "state"),
    ("bench_size", "2", 2),
    ("is_substantive", "yes", True),
    ("is_substantive", False, False),
    ("decision_date", "2025-11-25", "2025-11-25"),
    ("coram", "AMIT BORKAR", ["AMIT BORKAR"]),
    ("coram", '["A.S. GADKARI", "NEELA GOKHALE"]', ["A.S. GADKARI", "NEELA GOKHALE"]),
    ("statutes", ["IPC 302", " ", "CrPC 439"], ["IPC 302", "CrPC 439"]),
    ("relief_sought", "  regular bail ", "regular bail"),
    ("outcome", None, None),
    ("outcome", "  ", None),
])
def test_values_are_stored_in_one_form(name, value, stored):
    assert jf.normalize_value(name, value) == stored


@pytest.mark.parametrize("name, value", [
    ("outcome", "granted"), ("posture", "suo motu"), ("bench_size", "0"), ("is_substantive", "maybe"),
    ("decision_date", "25-11-2025"), ("nonsense", "x"),
])
def test_values_not_allowed_are_refused(name, value):
    with pytest.raises(ValueError):
        jf.normalize_value(name, value)


# ---------------------------------------------------------------------------
# The quote check
# ---------------------------------------------------------------------------

def test_quote_found_apart_from_whitespace():
    assert jf.quote_in_text(SET_ASIDE, RAMESH)
    # the Supreme Court text separates words with U+00A0 and breaks the line after "interim"
    assert jf.quote_in_text("By this order, we propose to dispose of the prayer for interim reliefs", SC)


@pytest.mark.parametrize("quote", [
    "The Divisional Joint Registrar's order of 24 February 2025 is set aside.",     # a paraphrase
    "THE ORDER DATED 24 FEBRUARY 2025 PASSED BY THE DIVISIONAL JOINT REGISTRAR",    # case differs
    "The order dated 24 February 2025 passed by the Divisional Joint Registrar is set aside.",   # words left out
    "", "   ", None,
])
def test_anything_but_an_exact_copy_is_not_found(quote):
    assert not jf.quote_in_text(quote, RAMESH)


def _row(**fields) -> FactRow:
    return FactRow(index_key="judgments", record_id="HCBM010262992025_2025-11-25_8",
                   fields={k: FieldValue(*v) if isinstance(v, tuple) else FieldValue(v) for k, v in fields.items()})


def test_found_quotes_keep_the_value_and_code_sets_the_paragraph():
    row = _row(outcome=("allowed", SET_ASIDE, "2"),            # the filler said paragraph 2; it is 16
               coram=(["AMIT BORKAR"], "CORAM : AMIT BORKAR, J."),
               posture=("writ", "The petitioner, a co-operative housing society, has approached this Court"),
               court="bombay high court")
    out = jf.apply_quote_check(row, RAMESH)
    assert out.get("outcome") == FieldValue("allowed", SET_ASIDE, "16", True)
    assert out.get("coram").para == "head" and out.get("coram").quote_found is True
    assert out.get("posture").para == "1"
    # court comes from the index: no quote needed, value kept
    assert out.get("court") == FieldValue("bombay high court", None, None, None)


def test_a_quote_not_found_sets_the_field_to_null():
    row = _row(outcome=("allowed", "The writ petition is allowed with costs.", "16"))
    out = jf.apply_quote_check(row, RAMESH)
    assert out.get("outcome") == FieldValue(None, "The writ petition is allowed with costs.", None, False)


def test_a_value_without_a_quote_is_null_unless_code_filled_it():
    row = _row(filed_by="other", bench_size=1, is_substantive=True, decision_date="2025-11-25")
    out = jf.apply_quote_check(row, RAMESH)
    assert out.get("filed_by").value is None and out.get("filed_by").quote_found is False
    assert (out.get("bench_size").value, out.get("is_substantive").value, out.get("decision_date").value) == \
        (1, True, "2025-11-25")


def test_a_quote_spanning_two_paragraphs_points_to_where_it_starts():
    quote = "No order as to costs.\n(AMIT BORKAR, J.)"
    assert jf.paragraph_of(quote, split_paragraphs(RAMESH)) == "18"
    span = "is restored. 18. No order as to costs."
    out = jf.apply_quote_check(_row(outcome=("allowed", span)), RAMESH)
    assert out.get("outcome").quote_found is True and out.get("outcome").para == "17"


def test_quote_check_on_the_supreme_court_text():
    quote = "Let the writ petition be notified for further hearing on 15th January, 2020."
    out = jf.apply_quote_check(_row(outcome=("disposed_other", quote)), SC)
    assert out.get("outcome").quote_found is True and out.get("outcome").para == "17"


def test_validate_row_normalises_every_value():
    row = jf.validate_row(_row(outcome=("Partly allowed", "q"), bench_size=("2", None)))
    assert row.get("outcome").value == "partly_allowed" and row.get("bench_size").value == 2
    with pytest.raises(ValueError):
        jf.validate_row(_row(outcome=("granted", "q")))
