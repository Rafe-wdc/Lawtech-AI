"""Paragraph openings in pleadings: "That" for averments, "Because" for
grounds (2026-12-09).

A lawyer's Section 138 complaint came back without the "1. That the
Complainant ..." paragraphs a filed complaint carries. Nothing in the drafting
prompts set the convention, so each section writer picked its own style and
one draft could mix both. The rule below was settled with the user:

* covered: complaints, plaints, petitions, appeals, applications, written
  statements, replies / rejoinders / counter-affidavits, affidavits;
* grounds open with "Because", nothing else does;
* Hindi uses "यह कि" / "क्योंकि"; other languages keep their own style;
* legal notices and non-pleadings follow the reference draft;
* the user's own draft, template or requested style beats the default.
"""
import pytest

from config import prompts

_PROMPTS = {
    "single_pass": prompts.DRAFTING_SYSTEM_PROMPT,
    "single_pass_labour": prompts.DRAFTING_SYSTEM_PROMPT_LABOUR_CODES,
    "sectionwise": prompts.DRAFTING_SECTION_PAIR_PROMPT,
    "sectionwise_labour": prompts.DRAFTING_SECTION_PAIR_PROMPT_LABOUR_CODES,
}

_HEAD = 'PARAGRAPH OPENINGS: "THAT" FOR AVERMENTS, "BECAUSE" FOR GROUNDS.'


def _flat(text: str) -> str:
    return " ".join(text.split())


def _rule(name: str) -> str:
    p = _flat(_PROMPTS[name])
    i = p.index(_HEAD)
    return p[i:i + 6000]


@pytest.mark.parametrize("name", sorted(_PROMPTS))
def test_rule_present_once(name):
    assert _flat(_PROMPTS[name]).count(_HEAD) == 1


@pytest.mark.parametrize("name", sorted(_PROMPTS))
def test_covered_documents(name):
    r = _rule(name)
    for doc in ("a complaint (criminal or civil)", "a plaint", "a petition",
                "a memo of appeal", "an application", "a written statement",
                "a reply, rejoinder or counter-affidavit", "an affidavit"):
        assert doc in r, doc
    assert 'with "That": "1. That the Complainant' in r


@pytest.mark.parametrize("name", sorted(_PROMPTS))
def test_grounds_take_because_and_nothing_else_does(name):
    r = _rule(name)
    assert 'In a GROUNDS section begin every ground with "Because" instead' in r
    # An unnumbered "Because ..." example produced unnumbered grounds in 1 of
    # 8 eval drafts; the example carries the number.
    assert 'keep each ground numbered as before: "14. Because the impugned order' in r
    assert '"Because" belongs only under the GROUNDS heading of a petition, appeal or application' in r
    # A 138 complaint's legal submissions came out as "26. Because all the
    # ingredients ..." in 1 of 4 eval drafts.
    assert ('Legal submissions inside a complaint, plaint or written statement are averments '
            'and begin with "That"') in r
    assert 'Never use "Because" for facts, objections, replies, headings or the prayer' in r


@pytest.mark.parametrize("name", sorted(_PROMPTS))
def test_languages(name):
    r = _rule(name)
    assert "The opener is in the language of the document" in r
    assert '"यह कि" where English has "That"' in r
    assert '"क्योंकि" where English has "Because"' in r
    # 1 of 4 Hindi eval drafts opened its grounds with the English "Because".
    assert 'never the English word "That" or "Because" inside a Hindi document' in r
    assert "never translate an English sentence word for word" in r
    # Marathi, Gujarati and the rest keep their style (user, 2026-12-09); a
    # Marathi eval draft picked up a translated opener when the rule only
    # said "do not impose".
    assert "this rule does not apply. Add no opener" in r
    assert "nor a translation of them" in r


@pytest.mark.parametrize("name", sorted(_PROMPTS))
def test_affidavit_stays_first_person(name):
    """With only a third-person example, both eval affidavits drifted into
    "That the Complainant presented ..." for the deponent."""
    r = _rule(name)
    assert "The opener changes only the first word" in r
    assert "An affidavit stays in the first person" in r
    assert '"1. That I am the Complainant in the above case' in r


@pytest.mark.parametrize("name", sorted(_PROMPTS))
def test_notices_and_procedural_blocks_are_outside(name):
    r = _rule(name)
    assert "a legal notice, a letter, a deed, an agreement" in r
    assert "follows the REFERENCE DRAFT's style" in r
    assert "the prayer clauses, the verification or the signature block" in r


@pytest.mark.parametrize("name", sorted(_PROMPTS))
def test_users_own_style_comes_first(name):
    r = _rule(name)
    assert "THE USER'S OWN STYLE COMES FIRST" in r
    assert "follow that style instead of this default" in r
    # A document the user is answering does not set the style, and the
    # corpus reference draft does not either.
    assert "does not set the style, and neither does the REFERENCE DRAFT" in r


@pytest.mark.parametrize("name", sorted(_PROMPTS))
def test_not_stock_filler(name):
    r = _rule(name)
    assert "not the stock filler Rule 7 forbids" in r
    assert 'never "That it is humbly submitted that' in r


@pytest.mark.parametrize("name", sorted(_PROMPTS))
def test_rule_sits_in_the_numbering_rule(name):
    """Inside rule 9 (paragraph numbering), before rule 10."""
    p = _PROMPTS[name]
    i9 = p.index("9. PARAGRAPH NUMBERING")
    i_rule = p.index("PARAGRAPH OPENINGS:")
    i10 = p.index("\n10. ")
    assert i9 < i_rule < i10


# --- English and Hindi only -------------------------------------------------
# Marathi, Gujarati and the rest keep the style they had (user, 2026-12-09).
# With the rule in its prompt a Marathi eval draft still opened paragraphs
# with "हे की" / "या कारणास्तव की" (1 of 3), so for those languages the writers
# get the prompt without the rule.

@pytest.mark.parametrize("lang", ["en", "hi", "HI", "", None])
@pytest.mark.parametrize("name", sorted(_PROMPTS))
def test_english_and_hindi_keep_the_rule(name, lang):
    p = _PROMPTS[name]
    assert prompts.paragraph_openers_for_language(p, lang) == p


@pytest.mark.parametrize("lang", ["mr", "gu", "pa", "ta", "bn", "ur", "sa", "as"])
@pytest.mark.parametrize("name", sorted(_PROMPTS))
def test_other_languages_get_the_prompt_without_it(name, lang):
    out = prompts.paragraph_openers_for_language(_PROMPTS[name], lang)
    assert "PARAGRAPH OPENINGS" not in out
    assert "यह कि" not in out and "क्योंकि" not in out
    # Nothing else moves: the rule came out whole, with no stray blank line.
    assert len(_PROMPTS[name]) - len(out) in (
        len(prompts._PARAGRAPH_OPENERS_RULE_SINGLE_PASS),
        len(prompts._PARAGRAPH_OPENERS_RULE_SECTIONWISE),
    )
    if name.startswith("single_pass"):
        assert "   counter into them.\n\n10. WORD-PASTE-READY OUTPUT" in out
    else:
        assert "restarting at 1.\n\n10. WHEN WRITING TWO SECTIONS" in out


def test_both_writers_apply_the_language_switch():
    import inspect
    from agents import drafting
    for fn in (drafting._generate_single_pass, drafting._generate_section_pair):
        src = inspect.getsource(fn)
        assert "paragraph_openers_for_language(" in src, fn.__name__
        assert "user_language" in src[src.index("paragraph_openers_for_language("):][:400]
