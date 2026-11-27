"""core.statute_status: which labour statutes are in force.

The failure (2026-11-24, dev and prod): a recovery application "with respect
to the Industrial Relations Code as well as the Industrial Disputes Act" was
drafted under s.33C(2) of the repealed Act, with the Payment of Bonus,
Payment of Gratuity and Factories Acts cited as current law.
"""
import sys

import pytest

sys.path.insert(0, ".")
from core import statute_status as ss  # noqa: E402


class TestRepealedActs:
    def test_twenty_nine_acts_across_four_codes(self):
        # As listed in the repeal sections stored in the legislation index:
        # Wages s.69 (4), IR s.104 (3), SS s.164 (9), OSH s.143 (13).
        counts = {c.name: len(c.repealed) for c in ss.LABOUR_CODES}
        assert counts == {
            "Industrial Relations Code, 2020": 3,
            "Code on Wages, 2019": 4,
            "Code on Social Security, 2020": 9,
            "Occupational Safety, Health and Working Conditions Code, 2020": 13,
        }

    @pytest.mark.parametrize("name, code, section", [
        ("Industrial Disputes Act, 1947", "Industrial Relations Code, 2020", "104"),
        ("industrial dispute act", "Industrial Relations Code, 2020", "104"),
        ("The Industrial Disputes Act 1947", "Industrial Relations Code, 2020", "104"),
        ("ID Act", "Industrial Relations Code, 2020", "104"),
        ("Payment of Gratuity Act, 1972", "Code on Social Security, 2020", "164"),
        ("Payment of Bonus Act", "Code on Wages, 2019", "69"),
        ("Factories Act, 1948", "Occupational Safety, Health and Working Conditions Code, 2020", "143"),
        ("Contract Labour (Regulation and Abolition) Act, 1970",
         "Occupational Safety, Health and Working Conditions Code, 2020", "143"),
    ])
    def test_replacement_found(self, name, code, section):
        r = ss.replacement_for(name)
        assert r is not None and r.code.name == code and r.code.repeal_section == section

    @pytest.mark.parametrize("name", [
        "Industrial Relations Code, 2020",          # the Code itself is in force
        "Bombay Industrial Relations Act, 1946",    # a State Act, not repealed by the Code
        "The United Provinces Industrial Disputes Act, 1947",
        "Industrial Disputes Act, 1950",            # wrong year: not the same statute
        "Negotiable Instruments Act, 1881",
        "",
    ])
    def test_not_a_repealed_labour_act(self, name):
        assert ss.replacement_for(name) is None

    @pytest.mark.parametrize("name", ["IR Code", "Industrial Relations Code", "Code on Wages 2019",
                                      "Code on Social Security Act, 2020"])
    def test_codes_recognised(self, name):
        assert ss.labour_code_named(name) is not None


class TestNamedInRequest:
    @pytest.mark.parametrize("act, text", [
        ("Industrial Disputes Act, 1947", "Draft a Recovery application with respect to Industrial "
                                          "Relations Code as well as industrial dispute act under Indian laws"),
        ("Industrial Disputes Act, 1947", "an application under Section 33C(2) of the ID Act"),
        ("Payment of Bonus Act, 1965", "Draft an application for payment of bonus under the Payment of Bonus Act, 1965"),
        ("Contract Labour (Regulation and Abolition) Act, 1970", "a complaint under the Contract Labour Act"),
        ("Code on Wages, 2019", "a claim under the Code on Wages"),
        ("Industrial Relations Code, 2020", "a notice of strike under the IR Code"),
    ])
    def test_named(self, act, text):
        assert ss.named_in_request(act, text)

    @pytest.mark.parametrize("act, text", [
        # 2026-11-25: the intent extractor listed these for this request.
        ("Payment of Wages Act, 1936", "Draft a recovery application for unpaid wages of a factory worker"),
        ("Minimum Wages Act, 1948", "Draft a recovery application for unpaid wages of a factory worker"),
        ("Factories Act, 1948", "Draft a recovery application for unpaid wages of a factory worker"),
        ("Payment of Gratuity Act, 1972", "Draft a claim for unpaid gratuity of a retired employee"),
        ("Industrial Disputes Act, 1947", "a statement of claim before the Industrial Tribunal"),
    ])
    def test_not_named(self, act, text):
        assert not ss.named_in_request(act, text)


class TestLawInForceNote:
    def test_empty_when_no_labour_statute(self):
        assert ss.law_in_force_note([]) == ""
        assert ss.law_in_force_note(["Negotiable Instruments Act, 1881", "Hindu Marriage Act, 1955"]) == ""

    def test_names_the_repealed_act_and_its_code(self):
        note = ss.law_in_force_note(["Industrial Relations Code, 2020", "industrial dispute act"],
                                    user_named=["industrial dispute act"])
        assert "21 November 2025" in note
        assert "The request names the Industrial Disputes Act, 1947, which is REPEALED" in note
        assert "Industrial Relations Code, 2020 (section 104)" in note
        assert "section 6 of the General Clauses Act, 1897" in note
        assert "Mention it once, without its section numbers." in note
        assert "mention the named Act ONCE, in one sentence and without its section numbers" in note

    def test_named_old_act_gets_no_section_numbers(self):
        # 2026-11-26, user's lawyer team: new sections only. The 2026-11-25
        # wording titled a recovery application "Section 59(2) ... read with
        # Section 33C(2) ... (since repealed)" and repeated 33C(2) 12 times.
        note = ss.law_in_force_note(["Industrial Disputes Act, 1947"], user_named=["Industrial Disputes Act"])
        assert "Never cite a section number of a repealed Act" in note
        assert "\"saved\" provision" in note
        assert "since repealed" not in note and "read with Section 33C(2)" not in note
        assert "describe the holding without the old section number" in note
        assert "never say it was decided under the Code" in note

    def test_pre_code_industrial_disputes_dues_take_section_33c(self):
        # 2026-11-26, the firm's lawyers: answer 5 = A (Section 33C(2) of the
        # ID Act for dues from before 21.11.2025), forum = Industrial Tribunal.
        note = ss.law_in_force_note(["Industrial Disputes Act, 1947"], user_named=["Industrial Disputes Act"])
        flat = " ".join(note.split())
        assert "THE ONE CASE: money due under the Industrial Disputes Act, 1947 that fell due wholly before 21 November 2025" in flat
        assert "Section 33C(2) of the Industrial Disputes Act, 1947" in flat
        assert "section 6(e) of the General Clauses Act, 1897" in flat
        assert "Address a Section 33C(2) application to the Industrial Tribunal" in flat
        assert "never to a Labour Court" in flat
        assert "Where the period is not given, or any part of the dues fell due on or after 21 November 2025, proceed under the Code" in flat
        # 2026-11-27: prod titled "an application under Section 33C(2)" with no
        # period under 33C(2) (2 of 2); naming the section does not date the dues.
        assert "Naming Section 33C(2), or the Industrial Disputes Act, does not show that the dues are old" in flat
        assert "is titled and pleaded under Section 59(2) of the Industrial Relations Code, 2020, and cites no Section 33C anywhere" in flat
        assert "except in the one case below where the old Act governs" in flat

    def test_old_act_not_named_by_the_user_is_not_to_be_cited(self):
        # 2026-11-25, user's decision: no old section unless the user asks for it.
        note = ss.law_in_force_note(["Payment of Wages Act, 1936", "Code on Wages, 2019"])
        assert "The Payment of Wages Act, 1936 is REPEALED" in note
        assert "The request does not name it: do not mention it." in note
        assert "Do not mention a repealed Act the user's request or uploaded documents do not name" in note
        assert "not in brackets" in note
        # The earlier wording asked for exactly this bracket.
        assert "read with ...]" not in note and "bracketed alternative" not in note

    def test_lists_every_code_so_unnamed_acts_are_covered(self):
        # A recovery draft cited the Bonus, Gratuity and Factories Acts although
        # only the ID Act was named.
        note = ss.law_in_force_note(["Industrial Disputes Act, 1947"])
        for act in ("Payment of Bonus Act, 1965", "Payment of Gratuity Act, 1972", "Factories Act, 1948"):
            assert act in note
        assert note.count("REPEALED") == 1

    def test_a_code_alone_still_gets_the_note(self):
        assert "LAW IN FORCE" in ss.law_in_force_note(["Code on Wages, 2019"])


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-v"]))
