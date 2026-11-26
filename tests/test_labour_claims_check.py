"""Labour-law drafts: the critic's labour checks.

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
no note is added (2026-11-26, user's decision: the answer is the draft alone).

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
    CRITIQUE_PROMPT, LABOUR_CRITIQUE_RULES, Critique, _critique_template,
)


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


    def test_pre_code_industrial_disputes_dues_are_not_flagged_and_go_to_the_tribunal(self):
        # 2026-11-26, the firm's lawyers: answer 5 = A, forum = Industrial Tribunal.
        flat = " ".join(LABOUR_CRITIQUE_RULES.split())
        rule = flat[flat.index("repealed_labour_act_cited"):flat.index("claim_outside_remedy")]
        assert "THE ONE CASE (the firm's lawyers, 2026-11-26)" in rule
        assert "claiming that money under Section 59 of the Industrial Relations Code" in rule
        forum = flat[flat.index("wrong_labour_forum"):flat.index("unsupported_legal_assumption")]
        assert "33C(2) application under the Industrial Disputes Act for dues from before 21.11.2025 also goes to the Industrial Tribunal" in forum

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


class TestDraftingWiring:
    def test_rules_only_for_labour_drafts(self):
        import agents.drafting as d
        assert d._ContextBlocks.labour_law is False
        src = inspect.getsource(d.drafting_node)
        assert 'LABOUR_CRITIQUE_RULES\n                        if getattr(gathered_ctx, "labour_law", False) else ""' in src
        gather = inspect.getsource(d._gather_relevant_context)
        assert "blocks.labour_law = bool(statute_ctx is not None and statute_ctx.note)" in gather

    def test_no_claims_left_out_note(self):
        # 2026-11-26, user's decision: the answer is the draft alone. The
        # review still takes a claim the remedy cannot grant out of the
        # draft; nothing is appended to say so.
        import agents.drafting as d
        src = inspect.getsource(d)
        assert "Claims left out" not in src and "_claims_left_out_note" not in src
        assert "Claims left out" not in " ".join(ln.DRAFT_NOTE_MARKERS)


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-v"]))
