"""Labour-law drafts: the critic's labour checks and the "Claims left out" note.

Measured on dev, 2026-11-25, with the Labour Codes fix live:
  - a recovery application pleaded gratuity (the Controlling Authority's
    claim) and a retrenchment non-compliance nobody alleged, and addressed
    "the Labour Court / Industrial Tribunal" (the Industrial Relations Code
    has no Labour Court);
  - an unpaid-wages application that never named the Payment of Wages Act
    cited it in its title and beside every definition.

core.self_refine.LABOUR_CRITIQUE_RULES is added to the critic's prompt only
for drafts the statute retrieval found to be on labour law. Every other
critique gets CRITIQUE_PROMPT unchanged. When the review takes a claim out,
agents/drafting adds a screen-only note naming it, which the Word/PDF export
removes (core/lawyer_notes.py).

Usage:
    pytest tests/test_labour_claims_check.py -v
"""
from __future__ import annotations

import asyncio
import inspect
import sys
from unittest.mock import patch

import pytest
from langchain_core.prompts import ChatPromptTemplate

sys.path.insert(0, ".")
from config.intent import UserIntent  # noqa: E402
from core import lawyer_notes as ln  # noqa: E402
from core import self_refine as srf  # noqa: E402
from core.self_refine import (  # noqa: E402
    CRITIQUE_PROMPT, LABOUR_CRITIQUE_RULES, Critique, Violation,
    _critique_template, _verifier_unavailable_critique,
)


def _v(field, issue="x", severity="major"):
    return Violation(field=field, issue=issue, severity=severity, suggested_fix="fix it")


class TestCritiqueTemplate:
    def test_no_extra_rules_is_the_prompt_unchanged(self):
        assert _critique_template("") is CRITIQUE_PROMPT
        assert _critique_template("   \n") is CRITIQUE_PROMPT

    def test_labour_rules_go_before_what_not_to_do_once(self):
        t = _critique_template(LABOUR_CRITIQUE_RULES)
        assert t.count("## Labour-law drafts") == 1
        assert t.index("## Labour-law drafts") < t.index("## What NOT to do") < t.index("## Inputs")
        assert t.replace("\n" + LABOUR_CRITIQUE_RULES.rstrip("\n") + "\n", "", 1) == CRITIQUE_PROMPT

    def test_template_variables_unchanged_and_braces_escaped(self):
        base = set(ChatPromptTemplate.from_template(CRITIQUE_PROMPT).input_variables)
        t = _critique_template(LABOUR_CRITIQUE_RULES + "\n  a rule quoting {placeholder}\n")
        assert set(ChatPromptTemplate.from_template(t).input_variables) == base

    @pytest.mark.parametrize("category", [
        "repealed_labour_act_cited", "claim_outside_remedy", "wrong_labour_forum",
        "unsupported_legal_assumption", "repeated_ground", "verification_reference_mismatch"])
    def test_categories_present_only_in_the_labour_block(self, category):
        assert category in LABOUR_CRITIQUE_RULES
        assert category not in CRITIQUE_PROMPT

    def test_old_section_numbers_flagged_even_when_the_user_names_the_act(self):
        # 2026-11-26, user's lawyer team: new sections only. The 2026-11-25
        # rule let "read with Section 33C(2) ... (since repealed)" through.
        flat = " ".join(LABOUR_CRITIQUE_RULES.split())
        rule = flat[flat.index("repealed_labour_act_cited"):flat.index("claim_outside_remedy")]
        assert "even when the user query names that Act or section" in rule
        assert rule.index("(since repealed)") < rule.index("NOT a violation")
        assert "ONE sentence, without section numbers" in rule


class TestSelfRefineForwardsTheRules:
    def _run(self, **kw):
        seen = []

        async def fake_critique(*args, **kwargs):
            seen.append(kwargs.get("extra_rules"))
            return Critique(passes=True, confidence=0.9, violations=[])

        intent = UserIntent(task_intent="draft", confidence=0.95)
        with patch("core.self_refine._critique", new=fake_critique):
            asyncio.run(srf.self_refine("A drafted application. " * 40, "Draft it", intent, **kw))
        return seen

    def test_forwarded_to_every_critique(self):
        assert self._run(extra_critique_rules=LABOUR_CRITIQUE_RULES) == [LABOUR_CRITIQUE_RULES]

    def test_default_is_empty(self):
        assert self._run() == [""]


class TestClaimsLeftOutNote:
    from agents.drafting import _claims_left_out_note as note

    def _hist(self, first, final):
        return [Critique(passes=not first, confidence=0.9, violations=first),
                Critique(passes=not final, confidence=0.9, violations=final)]

    def test_lists_the_claims_the_review_took_out(self):
        h = self._hist([_v("claim_outside_remedy", "Gratuity lies before the Controlling Authority."),
                        _v("wrong_labour_forum")], [])
        out = TestClaimsLeftOutNote.note(h)
        assert "> ⚠ **Claims left out**" in out
        assert "> - Gratuity lies before the Controlling Authority." in out
        assert "wrong_labour_forum" not in out and "claim_outside_remedy" not in out

    def test_nothing_when_the_claim_is_still_flagged(self):
        h = self._hist([_v("claim_outside_remedy")], [_v("claim_outside_remedy")])
        assert TestClaimsLeftOutNote.note(h) == ""

    def test_nothing_when_the_closing_review_did_not_run(self):
        h = [Critique(passes=False, confidence=0.9, violations=[_v("claim_outside_remedy")]),
             _verifier_unavailable_critique("timeout", "critic timed out")]
        assert TestClaimsLeftOutNote.note(h) == ""

    def test_nothing_without_a_rewrite_or_a_flag(self):
        assert TestClaimsLeftOutNote.note([]) == ""
        assert TestClaimsLeftOutNote.note([Critique(passes=True, confidence=0.9, violations=[])]) == ""
        assert TestClaimsLeftOutNote.note(self._hist([_v("repeated_ground")], [])) == ""

    def test_at_most_four(self):
        h = self._hist([_v("claim_outside_remedy", f"Claim {i}") for i in range(6)], [])
        assert TestClaimsLeftOutNote.note(h).count("> - Claim") == 4

    def test_kept_out_of_the_filed_copy(self):
        body = "**IN THE INDUSTRIAL TRIBUNAL AT [PLACE]**\n\n1. The Applicant is a worker.\n"
        h = self._hist([_v("claim_outside_remedy", "Gratuity lies before the Controlling Authority")], [])
        md = body + TestClaimsLeftOutNote.note(h)
        assert ln.has_draft_note(md)
        out = ln.strip_from_markdown(md, is_draft=True)
        assert "Claims left out" not in out and "Controlling Authority" not in out
        assert out.strip() == body.strip()


class TestDraftingWiring:
    def test_rules_only_for_labour_drafts_and_note_after_the_facts_check(self):
        import agents.drafting as d
        assert d._ContextBlocks.labour_law is False
        src = inspect.getsource(d.drafting_node)
        assert 'LABOUR_CRITIQUE_RULES\n                        if getattr(gathered_ctx, "labour_law", False) else ""' in src
        assert src.index("_take_out_added_facts(draft") < src.index("draft.rstrip() + _claims_note")
        gather = inspect.getsource(d._gather_relevant_context)
        assert "blocks.labour_law = bool(statute_ctx is not None and statute_ctx.note)" in gather


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-v"]))
