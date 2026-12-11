"""Who the parties are: the user's word beats the documents, and a sole
proprietorship is one party (2026-12-09).

A lawyer's Section 138 complaint (5 uploaded PDFs) came out with two accused,
"M/s <store> through its sole proprietor" as Accused No. 1 and the proprietor
as Accused No. 2, because the uploaded legal notice was addressed to both and
an older draft in the bundle named both. A sole proprietorship has no legal
existence apart from its proprietor, so that is one accused, and Section 141
NI Act (offences by companies) does not apply to it. Nothing in the drafting
prompts said so, nor that the user's own statement about the parties ("there
is only 1 accused") outranks the uploaded documents.
"""
import pytest

from config import prompts

_PROMPTS = {
    "single_pass": prompts.DRAFTING_SYSTEM_PROMPT,
    "single_pass_labour": prompts.DRAFTING_SYSTEM_PROMPT_LABOUR_CODES,
    "sectionwise": prompts.DRAFTING_SECTION_PAIR_PROMPT,
    "sectionwise_labour": prompts.DRAFTING_SECTION_PAIR_PROMPT_LABOUR_CODES,
}


def _flat(text: str) -> str:
    return " ".join(text.split())


@pytest.mark.parametrize("name", sorted(_PROMPTS))
def test_user_decides_the_parties(name):
    p = _flat(_PROMPTS[name])
    assert "THE USER DECIDES WHO THE PARTIES ARE" in p
    assert '"there is only 1 accused"' in p
    assert "even when an uploaded notice, an earlier draft or any other document" in p


@pytest.mark.parametrize("name", sorted(_PROMPTS))
def test_sole_proprietorship_is_one_party(name):
    p = _flat(_PROMPTS[name])
    assert "A SOLE PROPRIETORSHIP IS ONE PARTY" in p
    assert "never \"Accused No. 1\" and \"Accused No. 2\"" in p
    assert "does not apply to a sole proprietorship: do not cite it anywhere" in p
    # The title line is where it survived in the 2026-12-09 eval (2 of 6).
    assert 'not "READ WITH SECTIONS 141 AND 142"' in p
    # Companies, partnership firms and LLPs keep the entity and the persons
    # responsible as separate parties (Section 141 does apply to them).
    assert "A company, a partnership firm, an LLP or another association is different" in p


@pytest.mark.parametrize("name", sorted(_PROMPTS))
def test_rules_sit_inside_the_source_facts_rule(name):
    """Both rules belong to rule 4 (source facts), before rule 5 (citations)."""
    p = _PROMPTS[name]
    i_user = p.index("THE USER DECIDES WHO THE PARTIES ARE")
    i_prop = p.index("A SOLE PROPRIETORSHIP IS ONE PARTY")
    i_cit = p.index("5. CITATIONS")
    assert i_user < i_prop < i_cit
    assert p.count("A SOLE PROPRIETORSHIP IS ONE PARTY") == 1


def test_examples_use_placeholders_not_names():
    """Drafters copy example values (canonical-substitution risk), so the
    rule's examples carry <placeholders>, never a real-looking name."""
    for p in _PROMPTS.values():
        flat = _flat(p)
        i = flat.index("A SOLE PROPRIETORSHIP IS ONE PARTY")
        rule = flat[i:i + 1600]
        assert "<proprietor's name>, son of <father's name>, sole proprietor of M/s <business name>" in rule
        assert "M/s <business name>, a sole proprietorship concern, through its proprietor <proprietor's name>" in rule
