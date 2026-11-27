"""Criminal drafts: new codes by default (the firm's lawyers, 2026-11-26).

The lawyers answered seven questions on old vs new sections:
  1. no date given            -> new section only (BNS / BNSS), no note
  2. request names an old one -> its new counterpart, no "formerly"
  3. offence before 1.7.2024  -> IPC, as the FIR states it (unchanged)
  4. case in court on 1.7.2024 -> CrPC as the operative provision
  7. old judgments            -> the principle tied to the new section,
                                 without the old number
Before, both writer prompts told the drafter to give the old section in
brackets ("Section 420 IPC [Section 318 BNS for offences on or after
01.07.2024]", "name the BNSS provision and add the CrPC counterpart in
brackets"), and the niche overlays paired every BNSS section with an
"erstwhile" CrPC one.

Usage:
    pytest tests/test_criminal_new_sections.py -v
"""
from __future__ import annotations

import inspect
import sys

import pytest

sys.path.insert(0, ".")
import config.prompts as p  # noqa: E402
from config import drafting_niches as N  # noqa: E402
from core.self_refine import CRITIQUE_PROMPT  # noqa: E402

WRITERS = {
    "single_pass": p.DRAFTING_SYSTEM_PROMPT,
    "section_pair": p.DRAFTING_SECTION_PAIR_PROMPT,
}


def _flat(s: str) -> str:
    return " ".join(s.split())


@pytest.mark.parametrize("name", list(WRITERS))
def test_old_section_never_beside_the_new_one(name):
    t = _flat(WRITERS[name])
    assert "never give an old-code section beside a new one" in t.lower()
    assert '"erstwhile", "formerly", "corresponding to" or "read with"' in t
    # The instructions that asked for the bracket are gone.
    assert "add the CrPC counterpart in brackets" not in t
    assert "Give the CrPC number only in brackets as a cross-reference" not in t
    assert "name BOTH where relevant" not in t
    assert "give its counterpart inline on first use" not in t


def test_no_date_gives_the_new_code_only_and_no_note():
    t = _flat(p.DRAFTING_SECTION_PAIR_PROMPT)
    assert "WHEN THE OFFENCE DATE IS NOT STATED" in t
    assert "cite the new codes only" in t
    assert "do not add a note asking for the date" in t
    t1 = _flat(p.DRAFTING_SYSTEM_PROMPT)
    assert "not because the request gives no date" in t1


@pytest.mark.parametrize("name", list(WRITERS))
def test_an_old_procedural_provision_named_becomes_its_counterpart(name):
    t = _flat(WRITERS[name])
    assert '("bail under Section 439 CrPC")' in t or "(\"bail under Section 439 CrPC\")" in t \
        or 'bail under Section 439 CrPC' in t
    assert "cite its BNSS counterpart in its place" in t
    # 2026-11-26 eval: "bail under Section 439 CrPC" came back titled under
    # 439 CrPC with robbery charged under the IPC; the plan and the template
    # were titled under 439.
    assert "Naming an old procedural provision does not by itself show that the offence predates 01.07.2024" in t
    assert "charge it under the BNS unless the date or the FIR says otherwise" in t


def test_section_writer_applies_the_rule_in_every_heading():
    s = p.DRAFTING_SECTION_PAIR_PROMPT
    assert "an old-code provision in a heading" in s and "write the provision those rules give (\"UNDER SECTION 483 BNSS\")" in s
    assert "a statutory provision the user typed that STATUTORY CURRENCY below replaces" in s
    t = _flat(p.DRAFTING_SECTION_PAIR_PROMPT)
    assert "This holds in the cause title and in every heading" in t
    assert '("UNDER SECTION 439 CrPC"), write the provision these rules give instead' in t


@pytest.mark.parametrize("name", list(WRITERS))
def test_the_two_situations_where_the_old_code_governs(name):
    t = _flat(WRITERS[name])
    # 3. offence before 01.07.2024: IPC as the FIR states it.
    assert "is charged under the IPC sections the FIR states" in t
    # 4. case pending in court on 01.07.2024: CrPC, with no BNSS alternative.
    assert "pending in court on 01.07.2024" in t
    assert 'proceeds under the CrPC ("under Section 439 of the Code of Criminal Procedure, 1973"), ' \
           "with no BNSS alternative" in t
    # A fresh complaint about old offences still lies under the BNSS.
    assert "Section 223 of the Bharatiya Nagarik Suraksha Sanhita" in t


@pytest.mark.parametrize("name", list(WRITERS))
def test_old_judgments_without_the_old_number(name):
    t = _flat(WRITERS[name])
    assert "JUDGMENTS DECIDED UNDER THE OLD CODES" in t
    assert "the same principle applies to Section 35(3) BNSS" in t
    # prod 2026-11-27, 4 of 4 Arnesh Kumar drafts: the holding written in the
    # old numbers, and "(analogous to Section 41A CrPC)" beside the new one
    assert 'NOT "notice under Section 41A CrPC is mandatory"' in t
    assert "The old section number appears nowhere" in t
    assert '"analogous to"' in t
    assert "Indian Evidence Act (give the BSA section alone)" in t


def test_case_list_under_a_draft_gets_the_new_section():
    """The case list is attached after the draft's review, so its agents get the rule."""
    from agents.orchestrator import _CITATIONS_ONLY_PREFIX as p
    assert "the same principle applies to Section 35(3) BNSS" in p
    assert "never the old section number" in p
    assert "a case pending in court since before 1 July 2024" in p
    assert "labour dues that fell due before 21 November 2025" in p


def test_reviewer_names_the_holding_in_old_numbers():
    t = _flat(CRITIQUE_PROMPT)
    assert "notice under Section 41A of the Code of Criminal Procedure is mandatory" in t
    assert "Section 35(3) BNSS (analogous to Section 41A CrPC)" in t


def test_reviewer_flags_the_bracket_and_the_pending_case():
    t = _flat(CRITIQUE_PROMPT)
    assert "the firm's lawyers' rule, 2026-11-26: new codes only" in t
    assert "an old-code section given beside a new one" in t
    assert '"held under Section 41A CrPC"' in t
    assert "Section 531(2)(a) BNSS keeps the CrPC there" in t
    assert "NOT a violation when the old code is the governing law, cited alone" in t
    assert "giving the old provision alongside the new one as a cross-reference" not in t
    # 2026-11-26 eval: a "bail under Section 439 CrPC" draft passed review under the CrPC.
    assert '("bail under Section 439 CrPC" is Section 483 BNSS)' in t


@pytest.mark.parametrize("overlay", ["BAIL_APPLICATION_REGULAR", "BAIL_APPLICATION_ANTICIPATORY",
                                     "QUASHING_PETITION_BNSS528"])
def test_criminal_overlays_pair_no_old_sections(overlay):
    o = getattr(N, overlay)
    assert "erstwhile Section" not in o and "formerly Section" not in o and "(formerly s." not in o
    assert "41A CrPC" not in o and "u/s [BNS/IPC sections]" not in o


def test_overlays_tell_the_fir_sections_as_the_fir_states_them():
    o = N.BAIL_APPLICATION_REGULAR
    assert "as the FIR states them: IPC for an offence committed before 01.07.2024, BNS otherwise. Never both." in o
    assert "cite Section 439 / 437 / 436 / 167(2) CrPC alone" in o
    src = inspect.getsource(N)
    for pair in ("Section 357 CrPC / 395 BNSS", "Section 362 CrPC / Section 403 BNSS",
                 "erstwhile Section 406 CrPC", "erstwhile Section 407 CrPC",
                 "formerly Section 297 CrPC", "Sections 191-193 IPC / Sections 227-229 BNS"):
        assert pair not in src, pair


def test_labour_variants_still_build_after_the_criminal_block():
    for base, variant in ((p.DRAFTING_SYSTEM_PROMPT, p.DRAFTING_SYSTEM_PROMPT_LABOUR_CODES),
                          (p.DRAFTING_SECTION_PAIR_PROMPT, p.DRAFTING_SECTION_PAIR_PROMPT_LABOUR_CODES)):
        assert "LABOUR CODES ARE IN FORCE" in variant
        # The labour rule sits after the criminal judgments rule (single pass)
        # or after A2 (section-wise), never before the criminal block.
        assert variant.index("TWO CLOCKS") < variant.index("LABOUR CODES ARE IN FORCE")


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-v"]))
