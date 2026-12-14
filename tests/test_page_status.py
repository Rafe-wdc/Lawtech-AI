"""Which pages of an upload were read, and how answers and drafts say so.

The incident (14 Dec 2026, prod): a 1,035-page scanned charge sheet, a
448-page writ petition and a one-page order, sent together with "draft a
representation". The upload's time ran out after 85 of the charge sheet's
pages; the draft that came back read as a review of the whole bundle and
said nothing about the 950 pages it never saw.

These tests cover core/page_status.py (the three markers, the note, the
model's status line) and the Drafting agent's use of them: the model is
told which pages it has not seen, and the draft opens with a note that it
is not a complete review, which export removes.
"""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from unittest.mock import patch

_ROOT = Path(__file__).resolve().parent.parent
for _p in (str(_ROOT), str(_ROOT / "tests")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from core import page_status as ps  # noqa: E402
from core.page_status import (  # noqa: E402
    LATE_PAGE_NOTE,
    PENDING_PAGE_NOTE,
    UNREAD_PAGE_NOTE,
    PageStatus,
)


def _pages(marks: dict[int, str], total: int) -> str:
    return "\n\n".join(
        f"--- Page {i} ---\n{marks.get(i, f'text of page {i}')}"
        for i in range(1, total + 1))


class TestReadingTheMarkers:

    def test_scan_text_sorts_the_three_kinds(self):
        text = _pages({2: UNREAD_PAGE_NOTE, 3: LATE_PAGE_NOTE,
                       4: LATE_PAGE_NOTE, 6: PENDING_PAGE_NOTE}, 7)
        assert ps.scan_text(text) == ([2], [3, 4], [6])

    def test_marker_must_be_the_page_body(self):
        """A page that quotes the marker text in the middle of its own text
        is not a missing page."""
        text = f"--- Page 1 ---\nThe clerk wrote {LATE_PAGE_NOTE} on the file."
        assert ps.scan_text(text) == ([], [], [])

    def test_entry_lists_win_over_the_text(self):
        entry = {"name": "cs.pdf", "text": _pages({2: LATE_PAGE_NOTE}, 3),
                 "page_count": 3, "pages_failed": [], "pages_late": [],
                 "pages_pending": [2]}
        st = ps.status_from_entry(entry)
        assert (st.failed, st.late, st.pending, st.page_count) == ([], [], [2], 3)

    def test_entry_without_lists_reads_the_text(self):
        st = ps.status_from_entry({"name": "a.pdf",
                                   "text": _pages({1: UNREAD_PAGE_NOTE}, 2)})
        assert st.failed == [1] and st.page_count == 0

    def test_page_ranges(self):
        assert ps.page_ranges([9, 3, 4, 5, 11, 12]) == "3-5, 9, 11-12"
        assert ps.page_ranges([]) == ""


class TestNote:

    def test_no_missing_pages_no_note(self):
        assert ps.pages_not_read_note([PageStatus("a.pdf", 3)]) == ""

    def test_draft_note_is_explicit_about_what_it_covers(self):
        charge = PageStatus("Chargesheet.pdf", 1035,
                            pending=list(range(86, 1036)))
        writ = PageStatus("Writ.pdf", 448, failed=[17])
        note = ps.pages_not_read_note([charge, writ, PageStatus("Order.pdf", 1)],
                                      kind="draft")
        assert note.startswith("> ⚠ **Pages not read.** This draft is not a "
                               "complete review of the documents")
        assert ("\"Chargesheet.pdf\": 950 of 1,035 pages still being read "
                "(pages 86-1035)") in note
        assert "\"Writ.pdf\": 1 of 448 pages could not be read (page 17)" in note
        assert "Order.pdf" not in note
        assert "Nothing on those pages is reflected here" in note
        # 950 pages at 1.2 s each = 19 minutes
        assert "about 19 minutes" in note
        assert note.endswith("\n\n---\n\n")

    def test_late_pages_ask_for_a_resend(self):
        note = ps.pages_not_read_note([PageStatus("a.pdf", 10, late=[9, 10])])
        assert "2 of 10 pages not read in time (pages 9-10)" in note
        assert "Send the file again" in note
        assert "still being read" not in note

    def test_unknown_page_count_still_counts(self):
        note = ps.pages_not_read_note([PageStatus("a.pdf", 0, failed=[2, 3])])
        assert "\"a.pdf\": 2 pages could not be read (pages 2-3)" in note

    def test_export_removes_the_note(self):
        from core.lawyer_notes import strip_from_markdown
        note = ps.pages_not_read_note(
            [PageStatus("a.pdf", 10, late=[9], pending=[10], failed=[2])],
            kind="draft")
        body = "## BEFORE THE DIRECTOR GENERAL OF POLICE\n\nThe applicant ..."
        assert strip_from_markdown(note + body, is_draft=True).strip() == body
        assert strip_from_markdown(note + body).strip() == body

    def test_note_lead_is_registered_for_export(self):
        from core.lawyer_notes import DRAFT_NOTE_MARKERS
        assert ps.NOTE_LEAD in DRAFT_NOTE_MARKERS


class TestStatusLine:

    def test_header_names_the_missing_pages(self):
        st = PageStatus("cs.pdf", 1035, pending=list(range(86, 1036)), failed=[3])
        h = ps.reading_status_header(st)
        assert h.startswith("[READING STATUS: 951 of 1,035 pages of this "
                            "document are NOT in the text below")
        assert "pages 86-1035 are still being read" in h
        assert "page 3 could not be read" in h
        assert "Do not state or imply that the whole document was read" in h

    def test_no_header_when_complete(self):
        assert ps.reading_status_header(PageStatus("a.pdf", 3)) == ""


class TestRefreshOnEdit:

    def test_strip_removes_only_the_note(self):
        note = ps.pages_not_read_note([PageStatus("a.pdf", 4, late=[4])], kind="draft")
        body = "## TITLE\n\n> A quoted passage stays.\n\n---\n\nPrayer"
        assert ps.strip_pages_note(note + body) == body

    def test_with_note_replaces_a_stale_note(self):
        old = ps.pages_not_read_note([PageStatus("a.pdf", 4, pending=[3, 4])],
                                     kind="draft")
        body = "## TITLE\n\nText"
        # every page has been read since: the note goes
        assert ps.with_pages_note(old + body, [PageStatus("a.pdf", 4)]) == body
        # still one page missing: the note says so, once
        out = ps.with_pages_note(old + body, [PageStatus("a.pdf", 4, failed=[4])])
        assert out.count("**Pages not read.**") == 1
        assert "could not be read (page 4)" in out and out.endswith(body)


# ---------------------------------------------------------------------------
# Drafting: the model is told, the draft says so
# ---------------------------------------------------------------------------

DRAFT = (
    "## BEFORE THE DIRECTOR GENERAL OF POLICE, MAHARASHTRA STATE\n\n"
    "## REPRESENTATION\n\n1. The applicant submits as follows.\n\n"
    "## PRAYER\n\nTransfer the investigation.\n"
)


def _drafting_state(extracted_texts: list[dict]) -> dict:
    from config.intent import default_intent
    intent = default_intent()
    q = "Draft a representation to the DGP seeking transfer of investigation"
    return {
        "query": q, "original_query": q,
        "agent_queries": {"Drafting": q},
        "user_context": "", "user_language": "en",
        "user_intent": intent,
        "chat_history": [], "agent_results": {},
        "file_context": {"extracted_texts": extracted_texts},
    }


def _run_drafting(state: dict) -> tuple[str, str]:
    """drafting_node with every model call stubbed. Returns (draft, the
    user_facts the writer was given)."""
    seen: dict = {}

    async def fake_generate(**kwargs):
        seen["user_facts"] = kwargs.get("user_facts", "")
        return DRAFT

    async def fake_acquire(*a, **kw):
        return ("reference template text", "/corpus/representation.csv", "es",
                "english query")

    async def fake_refine(response, user_query, intent, **kw):
        return response, []

    async def unchanged(draft, *a, **kw):
        return draft

    async def no_context(*a, **kw):
        return {}

    with patch("agents.drafting._acquire_reference_draft", fake_acquire), \
         patch("agents.drafting._generate_draft", fake_generate), \
         patch("agents.drafting.self_refine", fake_refine), \
         patch("agents.drafting._take_out_added_facts", unchanged), \
         patch("agents.drafting._gather_relevant_context", no_context):
        from agents.drafting import drafting_node
        out = asyncio.run(drafting_node(state))
    return out["agent_results"]["Drafting"].content, seen.get("user_facts", "")


class TestDrafting:

    def test_partly_read_bundle_is_disclosed_to_model_and_lawyer(self):
        charge = _pages({i: PENDING_PAGE_NOTE for i in range(4, 11)}, 10)
        state = _drafting_state([
            {"name": "Chargesheet.pdf", "text": charge, "page_count": 10,
             "pages_failed": [], "pages_late": [],
             "pages_pending": list(range(4, 11))},
            {"name": "Order.pdf", "text": _pages({}, 1), "page_count": 1,
             "pages_failed": [], "pages_late": [], "pages_pending": []},
        ])
        draft, facts = _run_drafting(state)
        assert ("[Uploaded document — Chargesheet.pdf]\n[READING STATUS: 7 of 10 "
                "pages of this document are NOT in the text below") in facts
        assert "[Uploaded document — Order.pdf]\n--- Page 1 ---" in facts
        assert draft.startswith("> ⚠ **Pages not read.** This draft is not a "
                                "complete review")
        assert "7 of 10 pages still being read (pages 4-10)" in draft
        assert draft.endswith(DRAFT.rstrip("\n")) or DRAFT.strip() in draft

    def test_fully_read_upload_gets_no_note(self):
        state = _drafting_state([
            {"name": "Order.pdf", "text": _pages({}, 2), "page_count": 2,
             "pages_failed": [], "pages_late": [], "pages_pending": []},
        ])
        draft, facts = _run_drafting(state)
        assert "READING STATUS" not in facts
        assert "**Pages not read.**" not in draft
