"""Drafting from documents too long for one call (core/source_selection.py).

Until 14 Dec 2026 a draft over the whole-request limit was refused, and a
section call over the per-call limit got the first N characters only. Now the
pages a call sees are chosen: every document's opening pages, small
documents whole, the rest ranked against what is being written, original
order, every left-out run of pages named, and the draft opens with a note
naming the pages no part of it used.
"""

from __future__ import annotations

import asyncio
import re
from unittest.mock import patch

import pytest

import core.source_selection as ss
from core.lawyer_notes import strip_from_markdown
from core.source_selection import (
    NOTE_LEAD,
    extract_selection_note,
    record,
    select_source,
    selection_note,
    start_record,
    strip_selection_note,
    with_selection_note,
)


class BagEmbed:
    """Bag-of-words over a fixed vocabulary: shared words, high cosine."""
    cache_name = "bag-test"
    vocab = ["bail", "custody", "fir", "witness", "chargesheet", "transfer",
             "panchnama", "lease", "rent", "prayer", "medical", "seizure"]

    def __init__(self):
        self.doc_calls = 0

    def _vec(self, text):
        t = text.lower()
        return [float(t.count(w)) + 0.01 for w in self.vocab]

    def embed_documents(self, docs):
        self.doc_calls += 1
        return [self._vec(x) for x in docs]

    def embed_query(self, q):
        return self._vec(q)


class BrokenEmbed:
    cache_name = "broken-test"

    def embed_documents(self, docs):
        raise RuntimeError("429 quota")

    def embed_query(self, q):
        raise RuntimeError("429 quota")


@pytest.fixture(autouse=True)
def _fresh_cache(monkeypatch):
    # No real rating calls from unit tests; rating tests pass their own rater.
    monkeypatch.setattr(ss, "RATE_ON", False)
    ss.clear_cache()
    yield
    ss.clear_cache()


class KeywordRater:
    """Rates 3 any page with one of ``words``, else 1."""
    cache_name = "kw-rater"

    def __init__(self, words, fail=False):
        self.words, self.fail, self.calls = words, fail, 0

    def rate(self, request, texts):
        self.calls += 1
        if self.fail:
            raise RuntimeError("rating down")
        return [3 if any(w in t for w in self.words) else 1 for t in texts]


def _page(n, words, size=1200):
    body = (" ".join(words) + " ") * (size // (len(" ".join(words)) + 1) + 1)
    return f"--- Page {n} ---\nPage {n} text. {body[:size]}"


def _doc(name, pages, status=""):
    head = f"[Uploaded document — {name}]\n" + (f"{status}\n" if status else "")
    return head + "\n".join(pages)


def _charge_sheet(n=60):
    pages = []
    for i in range(1, n + 1):
        if i in (20, 21, 45):
            words = ["witness", "transfer", "chargesheet"]
        elif i % 7 == 0:
            words = ["panchnama", "seizure"]
        else:
            words = ["lease", "rent"]
        pages.append(_page(i, words))
    return _doc("Chargesheet.pdf", pages)


def _facts():
    order = _doc("BHC order.pdf", [_page(1, ["transfer", "prayer"], 600),
                                   _page(2, ["transfer"], 600)])
    return _charge_sheet() + "\n\n" + order


def _kept_pages(text, doc_name):
    block = text.split(f"[Uploaded document — {doc_name}]", 1)[1]
    block = block.split("[Uploaded document — ", 1)[0]
    return [int(n) for n in re.findall(r"^--- Page (\d+) ---", block, re.M)]


# ---------------------------------------------------------------------------
# Selection
# ---------------------------------------------------------------------------

def test_text_that_fits_is_returned_unchanged():
    facts = _facts()
    out, info = select_source(facts, "transfer", len(facts) + 10, embed=BagEmbed())
    assert out is facts
    assert info["mode"] == "whole"


def test_selection_fits_keeps_heads_small_docs_and_best_pages_in_order():
    facts = _facts()
    target = len(facts) // 3
    out, info = select_source(facts, ["Grounds for transfer of investigation",
                                      "witness chargesheet transfer"],
                              target, embed=BagEmbed())
    assert len(out) <= target
    assert info["mode"] == "embedding"
    # one header line for the writer, saying it is not the whole record
    assert out.startswith("[SOURCE SELECTION:")
    assert out.count("[SOURCE SELECTION:") == 1
    cs = _kept_pages(out, "Chargesheet.pdf")
    # opening pages always kept, in order
    assert cs[:3] == [1, 2, 3]
    assert cs == sorted(cs)
    # the pages that match the section are kept, the lease pages mostly not
    assert {20, 21, 45} <= set(cs)
    # the small document is kept whole
    assert _kept_pages(out, "BHC order.pdf") == [1, 2]
    # every run of left-out pages is named with its page numbers
    gaps = re.findall(r"\[… pages (\d+)-(\d+) of this document are left out here", out)
    assert gaps
    for a, b in gaps:  # a named gap is exactly the pages that are missing
        assert not set(range(int(a), int(b) + 1)) & set(cs)
    # info carries what the note needs
    by_name = {d["name"]: d for d in info["docs"]}
    assert by_name["Chargesheet.pdf"]["total"] == 60
    assert by_name["Chargesheet.pdf"]["kept"] == cs
    assert by_name["BHC order.pdf"]["whole"] is True


def test_text_is_never_reworded():
    facts = _facts()
    out, _ = select_source(facts, "transfer", len(facts) // 3, embed=BagEmbed())
    pages = re.split(r"(?m)^(?=--- Page \d+ ---)", facts)
    kept = [p.strip() for p in pages if p.strip() and p.strip() in out]
    # every page that appears, appears verbatim
    for m in re.finditer(r"(?m)^--- Page (\d+) ---\nPage \1 text\.", out):
        assert any(p.startswith(m.group(0)) for p in kept)


def test_reading_status_line_stays_with_its_document():
    status = "[READING STATUS: 5 of 60 pages of this document are NOT in the text below (pages 56-60).]"
    facts = _doc("Chargesheet.pdf", [_page(i, ["lease"]) for i in range(1, 61)], status)
    out, _ = select_source(facts, "lease", len(facts) // 4, embed=BagEmbed())
    assert status in out


def test_embeddings_down_spreads_pages_instead_of_keeping_the_head():
    facts = _charge_sheet(100)
    out, info = select_source(facts, "anything", len(facts) // 3, embed=BrokenEmbed())
    assert info["mode"] == "spread"
    cs = _kept_pages(out, "Chargesheet.pdf")
    assert len(out) <= len(facts) // 3
    # spread over the whole document, not the first third of it
    assert max(cs) > 80
    assert any(30 < p < 60 for p in cs)


def test_vectors_are_cached_per_page_across_calls():
    facts = _facts()
    emb = BagEmbed()
    _, i1 = select_source(facts, "transfer", len(facts) // 3, embed=emb)
    _, i2 = select_source(facts, "prayer", len(facts) // 3, embed=emb)
    assert i1["embed_cache"] == "miss"
    assert i2["embed_cache"] == "hit"
    assert emb.doc_calls == 1


def test_selected_text_can_be_selected_again():
    """The per-call preflight may trim a text the section loop already
    trimmed: no second header, gaps still named by page."""
    facts = _facts()
    once, _ = select_source(facts, "transfer", len(facts) // 2, embed=BagEmbed())
    twice, info = select_source(once, "transfer", len(facts) // 4, embed=BagEmbed())
    assert len(twice) <= len(facts) // 4
    assert twice.count("[SOURCE SELECTION:") == 1
    cs = _kept_pages(twice, "Chargesheet.pdf")
    assert cs[:3] == [1, 2, 3]
    by_name = {d["name"]: d for d in info["docs"]}
    assert by_name["Chargesheet.pdf"]["total"] == 60


def test_unpaged_text_is_cut_into_passages():
    paras = [("bail custody " if i % 5 == 0 else "lease rent ") * 60 for i in range(80)]
    facts = "[Pasted context]\n" + "\n\n".join(paras)
    out, info = select_source(facts, "bail custody", len(facts) // 3, embed=BagEmbed())
    assert len(out) <= len(facts) // 3
    assert info["docs"][0]["paged"] is False
    assert "a passage of this document is left out here" in out


def test_one_huge_unbroken_blob_still_fits():
    blob = "z" * 200_000
    out, info = select_source(blob, "x", 50_000, embed=BagEmbed())
    assert len(out) <= 50_000
    assert info["units_kept"] < info["units_total"]


# ---------------------------------------------------------------------------
# The lawyer's note
# ---------------------------------------------------------------------------

def _info(name, total, kept):
    return {"mode": "embedding", "docs": [{"name": name, "paged": True, "total": total,
                                           "kept": kept, "whole": False}]}


def test_note_names_pages_no_part_of_the_draft_used():
    holder = start_record()
    record(_info("Chargesheet.pdf", 100, list(range(1, 41))))
    record(_info("Chargesheet.pdf", 100, list(range(1, 4)) + list(range(60, 81))))
    record({"mode": "whole", "docs": []})  # a call that fit: not recorded
    note = selection_note(holder)
    assert note.startswith(f"> ⚠ {NOTE_LEAD}")
    assert "each part of this draft" in note
    assert '"Chargesheet.pdf": 61 of 100 pages used' in note
    assert "no part of this draft used pages 41-59, 81-100" in note
    assert len(holder["selections"]) == 2


def test_no_note_when_nothing_was_selected():
    assert selection_note(start_record()) == ""
    assert selection_note(None) == ""


def test_long_range_lists_are_capped():
    holder = start_record()
    record(_info("Big.pdf", 200, list(range(1, 201, 2))))
    note = selection_note(holder)
    assert "and 90 more ranges" in note


def test_note_strip_extract_and_carry():
    holder = start_record()
    record(_info("Chargesheet.pdf", 10, [1, 2, 3]))
    draft = with_selection_note("# PETITION\n\nBody", holder)
    assert draft.startswith(f"> ⚠ {NOTE_LEAD}")
    assert strip_selection_note(draft) == "# PETITION\n\nBody"
    carried = extract_selection_note(draft)
    # an edit that selected nothing keeps the note it was built on
    edited = with_selection_note("# PETITION\n\nEdited", start_record(), carried=carried)
    assert edited == carried + "# PETITION\n\nEdited"
    # applying twice does not stack notes
    assert with_selection_note(draft, holder).count(NOTE_LEAD) == 1


def test_export_removes_both_opening_notes():
    from core.page_status import PageStatus, with_pages_note
    holder = start_record()
    record(_info("Chargesheet.pdf", 10, [1, 2, 3]))
    draft = with_selection_note("# REPRESENTATION\n\nTo the DGP.", holder)
    draft = with_pages_note(draft, [PageStatus(name="Writ.pdf", page_count=448, failed=[115])])
    assert draft.index("**Pages not read.**") < draft.index(NOTE_LEAD)
    out = strip_from_markdown(draft, is_draft=True)
    assert NOTE_LEAD not in out and "Pages not read" not in out
    assert out.startswith("# REPRESENTATION")


# ---------------------------------------------------------------------------
# Drafting
# ---------------------------------------------------------------------------

def _run(coro):
    return asyncio.run(coro)


def _silent(*a, **k):
    pass


def _deva_pages(n):
    return _doc("आरोपपत्र.pdf", [f"--- Page {i} ---\n" + ("साक्षीदार जबाब पोलीस " * 120)
                                 for i in range(1, n + 1)])


def test_draft_over_the_old_limit_is_written_not_refused():
    import agents.drafting as d
    from agents.drafting import _FanoutStrategy, _generate_draft
    facts = _deva_pages(1200)
    assert len(facts) > d._WHOLE_REQUEST_LIMIT_INDIC
    seen = {}

    async def judge(**kw):
        return _FanoutStrategy(should_fanout=False, reasoning="short")

    async def single(**kw):
        seen["facts"] = kw["user_facts"]
        return "DRAFT"

    async def no_niche(*a, **k):
        return None

    holder = start_record()
    with patch("agents.drafting._judge_fanout", side_effect=judge), \
         patch("agents.drafting_niche.pick_drafting_niche", side_effect=no_niche), \
         patch("agents.drafting._generate_single_pass", side_effect=single), \
         patch.object(ss, "GeminiEmbedder", BagEmbed):
        out = _run(_generate_draft(query="Draft a representation", user_facts=facts,
                                   reference_draft="", user_intent=None,
                                   user_language="en", progress_emit=_silent,
                                   gathered_context=None))
    assert out == "DRAFT"
    assert len(seen["facts"]) <= d._CALL_SOURCE_BUDGET_INDIC
    assert seen["facts"].startswith("[SOURCE SELECTION:")
    assert len(holder["selections"]) == 1


def test_single_pass_under_the_old_limit_is_unchanged():
    from agents.drafting import _FanoutStrategy, _generate_draft
    facts = "a" * 2_500_000  # over the section-call budget, under the old limit
    seen = {}

    async def judge(**kw):
        return _FanoutStrategy(should_fanout=False, reasoning="short")

    async def single(**kw):
        seen["facts"] = kw["user_facts"]
        return "OK"

    async def no_niche(*a, **k):
        return None

    with patch("agents.drafting._judge_fanout", side_effect=judge), \
         patch("agents.drafting_niche.pick_drafting_niche", side_effect=no_niche), \
         patch("agents.drafting._generate_single_pass", side_effect=single), \
         patch.object(ss, "GeminiEmbedder", BrokenEmbed):
        _run(_generate_draft(query="q", user_facts=facts, reference_draft="",
                             user_intent=None, user_language="en",
                             progress_emit=_silent, gathered_context=None))
    assert seen["facts"] is facts


def test_each_section_call_gets_its_own_pages_not_the_first_n_chars():
    import agents.drafting as d
    from agents.drafting import _Section, _generate_sectionwise
    facts = _deva_pages(900)
    assert len(facts) > d._CALL_SOURCE_BUDGET_INDIC
    seen: list[str] = []

    async def pair(*, user_facts, sections_to_write, **kw):
        seen.append(user_facts)
        return "\n\n".join(f"## {s.heading}\nText." for s in sections_to_write)

    sections = [_Section(id=f"s{i}", heading=h, summary=h) for i, h in
                enumerate(["Facts", "Grounds", "Prayer"])]
    holder = start_record()
    with patch("agents.drafting._generate_section_pair", side_effect=pair), \
         patch.object(ss, "GeminiEmbedder", BagEmbed):
        _run(_generate_sectionwise(sections=sections, query="Draft a representation",
                                   user_facts=facts, reference_draft="REF",
                                   user_intent=None, user_language="en",
                                   progress_emit=_silent, gathered_context=None))
    assert seen and all(len(f) <= d._CALL_SOURCE_BUDGET_INDIC for f in seen)
    assert all(f.startswith("[SOURCE SELECTION:") for f in seen)
    # pages from past the old cut-off point reach the writer
    last_kept = max(int(n) for f in seen for n in re.findall(r"(?m)^--- Page (\d+) ---", f))
    assert last_kept > 600
    assert "truncated to fit model context" not in "".join(seen)
    assert len(holder["selections"]) == len(seen)


def test_parallel_calls_on_one_upload_embed_it_once():
    import threading
    import time as _t

    class SlowBag(BagEmbed):
        def embed_documents(self, docs):
            _t.sleep(0.3)
            return super().embed_documents(docs)

    facts = _facts()
    emb = SlowBag()
    outs = []
    threads = [threading.Thread(target=lambda q=q: outs.append(
        select_source(facts, q, len(facts) // 3, embed=emb))) for q in ("transfer", "prayer", "witness")]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(outs) == 3
    assert emb.doc_calls == 1


def test_budget_follows_the_whole_upload_not_its_first_pages():
    """A follow-up turn listed an English writ before a Marathi charge sheet;
    the first-20K-chars check sized the calls for English."""
    import agents.drafting as d
    english = "[Uploaded document — writ.pdf]\n" + ("The petitioner submits that. " * 40_000)
    marathi = "[Uploaded document — cs.pdf]\n" + ("साक्षीदार जबाब पोलीस ठाणे " * 80_000)
    a = d._call_source_budget(english + "\n\n" + marathi)[0]
    b = d._call_source_budget(marathi + "\n\n" + english)[0]
    assert abs(a - b) < 0.02 * a
    assert d._CALL_SOURCE_BUDGET_INDIC < a < d._CALL_SOURCE_BUDGET_LATIN
    assert d._call_source_budget(english)[0] == d._CALL_SOURCE_BUDGET_LATIN
    assert d._call_source_budget(marathi)[0] == d._CALL_SOURCE_BUDGET_INDIC


def test_blank_pages_are_not_reported_as_left_out():
    # pages 2 and 5 were blank, so they are not in the text at all
    pages = [_page(i, ["lease"]) for i in (1, 3, 4, 6, 7, 8, 9, 10)]
    facts = _doc("Writ.pdf", pages)
    _, info = select_source(facts, "lease", len(facts) // 2, embed=BagEmbed())
    holder = start_record()
    record(info)
    note = selection_note(holder)
    doc = info["docs"][0]
    assert doc["present"] == [1, 3, 4, 6, 7, 8, 9, 10]
    assert f"of 8 pages used" in note
    unused = sorted(set(doc["present"]) - set(doc["kept"]))
    assert 2 not in unused and 5 not in unused


def test_a_better_matching_document_does_not_crowd_out_another():
    """14 Dec 2026 eval: one ranking across documents let the English writ
    (scored higher against English section briefs) take the room, and the
    Marathi charge sheet's FIR and panchnama pages were left out. Each
    document now gets room in proportion to its size and fills it with its
    own best pages."""
    writ = _doc("Writ.pdf", [_page(i, ["transfer", "witness", "chargesheet"]) for i in range(1, 61)])
    cs_pages = []
    for i in range(1, 61):
        words = ["panchnama", "seizure", "transfer"] if i in (30, 31, 50) else ["lease", "rent"]
        cs_pages.append(_page(i, words))
    cs = _doc("Chargesheet.pdf", cs_pages)
    facts = writ + "\n\n" + cs
    target = len(facts) // 3
    out, info = select_source(facts, "transfer witness chargesheet", target, embed=BagEmbed())
    assert len(out) <= target
    w = _kept_pages(out, "Writ.pdf")
    c = _kept_pages(out, "Chargesheet.pdf")
    # equal-sized documents keep about the same number of pages
    assert abs(len(w) - len(c)) <= 3
    # and the charge sheet's share goes to its own best matches
    assert {30, 31, 50} <= set(c)


def test_pages_the_request_needs_are_sent_even_when_unlike_the_sections():
    """14 Dec 2026: the WhatsApp-call panchnama ranked in the bottom half
    against every section brief and no call was sent it. A page rated as
    needed for the request now ranks ahead of likeness."""
    pages = []
    for i in range(1, 61):
        words = ["whatsapp", "seizure"] if i in (40, 41) else ["transfer", "witness"]
        pages.append(_page(i, words))
    facts = _doc("Chargesheet.pdf", pages)
    target = len(facts) // 4
    out0, _ = select_source(facts, "transfer witness", target, embed=BagEmbed())
    assert not {40, 41} & set(_kept_pages(out0, "Chargesheet.pdf"))  # likeness alone
    ss.clear_cache()
    rater = KeywordRater(["whatsapp"])
    out, info = select_source(facts, "transfer witness", target, embed=BagEmbed(),
                              request="draft a representation", rater=rater)
    assert {40, 41} <= set(_kept_pages(out, "Chargesheet.pdf"))
    assert info["ratings"]["3"] == 2 and info["rate_cache"] == "miss"
    assert len(out) <= target
    # the next call of the same draft reuses the ratings
    _, info2 = select_source(facts, "prayer", target, embed=BagEmbed(),
                             request="draft a representation", rater=rater)
    assert info2["rate_cache"] == "hit" and rater.calls == 1


def test_rating_failure_falls_back_to_likeness():
    facts = _facts()
    out, info = select_source(facts, ["witness chargesheet transfer"], len(facts) // 3,
                              embed=BagEmbed(), request="draft", rater=KeywordRater([], fail=True))
    assert "rate_error" in info and "ratings" not in info
    assert info["mode"] == "embedding"
    assert {20, 21, 45} <= set(_kept_pages(out, "Chargesheet.pdf"))


def test_drafting_passes_the_request_for_rating():
    import agents.drafting as d
    seen = {}

    def fake_select(user_facts, queries, target_chars, *, embed=None, request=None, rater=None):
        seen["request"] = request
        return user_facts[:target_chars], {"mode": "embedding", "docs": []}

    with patch.object(ss, "select_source", side_effect=fake_select):
        d._select_source_for_call("x" * 100, ["q"], 50, where="t", request="the lawyer's ask")
    assert seen["request"] == "the lawyer's ask"


def test_do_not_guess_is_said_once_not_at_every_gap():
    """14 Dec 2026: "Do not guess what they say" at every left-out run of
    pages made the writer hold back on the pages it had (facts sections
    about half as long as from the whole record). The rule stays, once."""
    facts = _charge_sheet(100)
    out, _ = select_source(facts, "witness transfer", len(facts) // 3, embed=BagEmbed())
    gaps = re.findall(r"(?m)^\[… pages? [\d-]+ of this document (?:is|are) left out here …\]$", out)
    assert len(gaps) >= 3
    assert out.lower().count("do not guess") == 1
    header = out.split("\n", 1)[0]
    assert "Use every specific fact" in header and "do not guess" in header.lower()
    # a text selected once can still be selected again
    again, info = select_source(out, "witness", len(facts) // 4, embed=BagEmbed())
    assert again.count("[SOURCE SELECTION:") == 1
    assert {d["name"]: d for d in info["docs"]}["Chargesheet.pdf"]["total"] == 100


def _plan_note(facts, env=None):
    import os
    from agents.drafting import _FanoutStrategy, _generate_draft
    seen = {}

    async def judge(**kw):
        seen["note"] = kw.get("source_note", "")
        return _FanoutStrategy(should_fanout=False, reasoning="short")

    async def single(**kw):
        return "DRAFT"

    async def no_niche(*a, **k):
        return None

    with patch("agents.drafting._judge_fanout", side_effect=judge), \
         patch("agents.drafting_niche.pick_drafting_niche", side_effect=no_niche), \
         patch("agents.drafting._generate_single_pass", side_effect=single), \
         patch.object(ss, "GeminiEmbedder", BagEmbed), \
         patch.dict(os.environ, env or {}):
        _run(_generate_draft(query="Draft a representation", user_facts=facts,
                             reference_draft="", user_intent=None, user_language="en",
                             progress_emit=_silent, gathered_context=None))
    return seen["note"]


def test_facts_are_planned_as_several_sections_when_the_upload_is_too_long():
    """One facts section written from about half the pages stated fewer of
    the record's facts (42-point key: 18-21 against 22-24 reading every
    page); split into two or three facts sections, 25-27.5."""
    import agents.drafting as d
    big = _deva_pages(1200)
    assert len(big) > d._call_source_budget(big)[0]
    note = _plan_note(big)
    assert "two or three consecutive sections" in note and "SECTION-BY-SECTION" in note
    assert _plan_note(big, {"DRAFTING_OVERSIZE_FACTS_SPLIT": "0"}) == ""
    assert _plan_note(_deva_pages(20)) == ""
