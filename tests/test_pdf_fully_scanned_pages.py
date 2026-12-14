"""Fully scanned PDFs are read page by page inside the file budget.

Incident 2026-12-01: a 266-page, 110 MB bundle with no text layer on any
page. The whole-file reader ran 4 calls wide with no budget and needed 363 s;
the chat endpoint's file envelope is 240 s, so the gateway gave up at page
143, threw those pages away and told the user the file could not be read.
A resend inside the next few minutes started again from page 1.

Covered here:
  - process_files: a scanned PDF goes through `_vision_ocr_pdf_pages` with
    the budget; pages read in time are kept, the rest are marked and named
    in a warning; nothing read in time is not reported as a bad scan
  - the garbled-Latin repair reads page by page and keeps the layer of a
    page it did not reach
  - `_vision_ocr_pdf_pages`: a page still in flight at the deadline is
    cached; a page another request cached meanwhile is not read again;
    garbled text is never cached
  - the pure helpers, and the Document agent's "Pages not read" note

No LLM calls and no client text: PDFs are built with PyMuPDF.
"""
from __future__ import annotations

import asyncio
import os
import sys
import tempfile
import time
from pathlib import Path
from unittest.mock import patch

import pytest

_ROOT = Path(__file__).resolve().parent.parent
for _p in (str(_ROOT), str(_ROOT / "tests")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from langchain_core.documents import Document  # noqa: E402

from core import file_processor  # noqa: E402
from core.file_processor import (  # noqa: E402
    LATE_PAGE_NOTE,
    OCR_STATUS_UNREADABLE,
    UNREAD_PAGE_NOTE,
    _POST_OCR_RESERVE_S,
    _PAGE_OCR_MIN_BUDGET_S,
    _assemble_ocr_pages,
    _page_ocr_budget,
    _page_ranges,
    _page_text_cacheable,
)
from test_pdf_junk_ocr_layer import (  # noqa: E402
    _make_scanner_pdf,
    _make_scanner_pdf_pages,
    _stages,
    _stub_chat_store,
    clean_english_layer,
    clean_hindi_layer,
)

OCR_TEXT = clean_hindi_layer()
CLEAN = clean_english_layer().splitlines()


def _run(pdf_path: str, page_ocr: dict[int, str], *, failed: set | None = None,
         time_budget_s: float | None = None, garble: dict | None = None,
         late: set | None = None):
    """process_files on one PDF with page OCR stubbed to `page_ocr`; pages in
    `failed` are reported as not read, pages in `late` as out of time.
    `garble`, when given, is what `_detect_garbled_pdf` returns. Returns
    (events, stored, calls, fc)."""
    events: list[dict] = []
    stored: list[str] = []
    calls: list[tuple] = []

    def fake_whole(path, page_count, emit, name):
        calls.append(("whole", page_count))
        return "WHOLE-FILE READER MUST NOT RUN"

    def fake_pages(path, pages, emit, name, budget_s=None, failed=None, **kw):
        pages = list(pages)
        calls.append(("pages", pages, budget_s))
        if failed is not None:
            failed.update(i for i in pages if i in (_failed or set()))
        timed_out = kw.get("timed_out")
        _out = timed_out if timed_out is not None else failed
        if _out is not None:
            _out.update(i for i in pages if i in (_late or set()))
        gone = (_failed or set()) | (_late or set())
        return {i: ("" if i in gone else page_ocr.get(i, "")) for i in pages}

    _failed = failed
    _late = late

    async def _inner():
        patches = [
            patch.object(file_processor, "upload_to_gemini",
                         lambda *a, **k: ("gemini://uri", "files/abc", "2099-01-01")),
            patch.object(file_processor, "is_gemini_supported", lambda *a, **k: True),
            patch.object(file_processor, "_store_in_chromadb",
                         lambda text, cid, name: stored.append(text)),
            patch.object(file_processor, "_vision_ocr_pdf", fake_whole),
            patch.object(file_processor, "_vision_ocr_pdf_pages", fake_pages),
        ]
        if garble is not None:
            patches.append(patch.object(file_processor, "_detect_garbled_pdf",
                                        lambda texts: dict(garble)))
        for p in patches:
            p.start()
        try:
            _stub_chat_store()
            kwargs = {"time_budget_s": time_budget_s} if time_budget_s else {}
            return await file_processor.process_files(
                [(pdf_path, os.path.basename(pdf_path), os.path.getsize(pdf_path))],
                thread_id="fully-scanned-test",
                writer=events.append,
                **kwargs,
            )
        finally:
            for p in patches:
                p.stop()

    fc = asyncio.run(_inner())
    return events, stored, calls, fc


# ---------------------------------------------------------------------------
# process_files: fully scanned PDF
# ---------------------------------------------------------------------------

class TestFullyScanned:

    def test_every_page_goes_to_the_page_reader_with_the_budget(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = os.path.join(tmp, "bundle.pdf")
            _make_scanner_pdf(p, None, pages=3)
            events, stored, calls, fc = _run(
                p, {0: OCR_TEXT, 1: OCR_TEXT, 2: OCR_TEXT}, time_budget_s=240.0)
            assert [c[:2] for c in calls] == [("pages", [0, 1, 2])]
            budget = calls[0][2]
            assert 240.0 - _POST_OCR_RESERVE_S - 30 < budget <= 240.0 - _POST_OCR_RESERVE_S
            assert len(stored) == 1
            for n in (1, 2, 3):
                assert f"--- Page {n} ---" in stored[0]
            assert UNREAD_PAGE_NOTE not in stored[0]
            assert "partial_read_warning" not in _stages(events)

    def test_pages_not_read_in_time_are_kept_out_marked_and_named(self):
        """The incident: the budget ends part way. The pages read are used,
        the rest are marked, and the user is told which ones - instead of
        losing the whole file."""
        with tempfile.TemporaryDirectory() as tmp:
            p = os.path.join(tmp, "bundle.pdf")
            _make_scanner_pdf(p, None, pages=5)
            events, stored, _, fc = _run(
                p, {i: OCR_TEXT for i in range(5)}, late={3, 4},
                time_budget_s=240.0)
            assert len(stored) == 1
            assert stored[0].count(OCR_TEXT.strip()[:40]) == 3
            assert f"--- Page 4 ---\n{LATE_PAGE_NOTE}" in stored[0]
            assert f"--- Page 5 ---\n{LATE_PAGE_NOTE}" in stored[0]
            assert UNREAD_PAGE_NOTE not in stored[0]
            warn = [e for e in events if e.get("stage") == "partial_read_warning"]
            assert warn and warn[0]["unread_pages"] == [4, 5]
            assert warn[0]["pages_late"] == [4, 5] and warn[0]["pages_failed"] == []
            assert "not read in time (pages 4-5)" in warn[0]["message"]
            assert "again" in warn[0]["message"]
            assert "unreadable_warning" not in _stages(events)
            assert fc.files[0].ocr_status != OCR_STATUS_UNREADABLE
            entry = fc.to_dict()["extracted_texts"][0]
            assert entry["page_count"] == 5
            assert entry["pages_late"] == [4, 5] and entry["pages_failed"] == []
            assert fc.files[0].ocr_path

    def test_unreadable_and_late_pages_are_told_apart(self):
        """A page whose OCR call failed needs a clearer copy; a page the time
        ran out on only needs another try. The text, the warning and the
        file context say which is which."""
        with tempfile.TemporaryDirectory() as tmp:
            p = os.path.join(tmp, "bundle.pdf")
            _make_scanner_pdf(p, None, pages=5)
            events, stored, _, fc = _run(
                p, {i: OCR_TEXT for i in range(5)}, failed={1}, late={3, 4},
                time_budget_s=240.0)
            assert f"--- Page 2 ---\n{UNREAD_PAGE_NOTE}" in stored[0]
            assert f"--- Page 4 ---\n{LATE_PAGE_NOTE}" in stored[0]
            warn = [e for e in events if e.get("stage") == "partial_read_warning"][0]
            assert warn["pages_failed"] == [2] and warn["pages_late"] == [4, 5]
            assert "could not be read (pages 2)" in warn["message"]
            assert "not read in time (pages 4-5)" in warn["message"]
            entry = fc.to_dict()["extracted_texts"][0]
            assert entry["pages_failed"] == [2] and entry["pages_late"] == [4, 5]

    def test_blank_sheet_is_left_out_quietly(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = os.path.join(tmp, "bundle.pdf")
            _make_scanner_pdf(p, None, pages=3)
            events, stored, _, _ = _run(p, {0: OCR_TEXT, 1: "", 2: OCR_TEXT})
            assert "--- Page 2 ---" not in stored[0]
            assert UNREAD_PAGE_NOTE not in stored[0]
            assert "partial_read_warning" not in _stages(events)

    def test_nothing_read_in_time_is_not_called_a_bad_scan(self):
        """Every page out of time: the file still reaches the agents as
        marked pages (so the answer names it instead of leaving it out), the
        user is asked to send it again, and is NOT told the scan is unclear
        or offered "use it anyway"."""
        with tempfile.TemporaryDirectory() as tmp:
            p = os.path.join(tmp, "bundle.pdf")
            _make_scanner_pdf(p, None, pages=2)
            events, stored, _, fc = _run(p, {}, late={0, 1}, time_budget_s=240.0)
            assert stored == []                         # markers are not embedded
            kept = fc.to_dict()["extracted_texts"][0]["text"]
            assert kept.count(LATE_PAGE_NOTE) == 2
            failed_evt = [e for e in events if e.get("stage") == "ocr_failed"]
            assert failed_evt and "in time" in failed_evt[0]["message"]
            assert "unreadable_warning" not in _stages(events)
            assert fc.files[0].ocr_status != OCR_STATUS_UNREADABLE

    def test_ocr_that_ran_and_found_nothing_is_still_a_bad_scan(self):
        """Unchanged: OCR answered for every page with nothing at all."""
        with tempfile.TemporaryDirectory() as tmp:
            p = os.path.join(tmp, "bundle.pdf")
            _make_scanner_pdf(p, None, pages=2)
            events, stored, _, fc = _run(p, {0: "", 1: ""})
            assert stored == []
            assert "unreadable_warning" in _stages(events)
            assert fc.files[0].ocr_status == OCR_STATUS_UNREADABLE

    def test_no_budget_keeps_the_old_wait(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = os.path.join(tmp, "bundle.pdf")
            _make_scanner_pdf(p, None, pages=2)
            _, _, calls, _ = _run(p, {0: OCR_TEXT, 1: OCR_TEXT})
            assert calls[0][2] is None


# ---------------------------------------------------------------------------
# process_files: the whole upload stays inside the budget
# ---------------------------------------------------------------------------

class TestEnvelope:

    def test_second_file_after_a_big_scan_does_not_overrun(self):
        """A scan that uses its OCR budget, then a typed PDF whose embedding
        hangs. Each later step is cut to what is left, so process_files
        returns near its budget with the scan's text, instead of the gateway
        timing out and dropping both files."""
        stored: list[tuple[str, str]] = []
        events: list[dict] = []

        def fake_pages(path, pages, emit, name, budget_s=None, failed=None, **kw):
            time.sleep(min(budget_s or 0, 2.0))         # the reader uses its budget
            return {i: OCR_TEXT for i in pages}

        def slow_store(text, cid, name):
            if name == "typed.pdf":
                time.sleep(10)                          # a hung embedding call
            stored.append((name, text))

        with tempfile.TemporaryDirectory() as tmp:
            scan = os.path.join(tmp, "scan.pdf")
            typed = os.path.join(tmp, "typed.pdf")
            _make_scanner_pdf(scan, None, pages=2)
            _make_scanner_pdf_pages(typed, [CLEAN])

            async def _inner():
                with (
                    patch.object(file_processor, "_store_in_chromadb", slow_store),
                    patch.object(file_processor, "_vision_ocr_pdf_pages", fake_pages),
                    patch.object(file_processor, "_POST_OCR_RESERVE_S", 2.0),
                ):
                    _stub_chat_store()
                    t0 = time.monotonic()
                    fc = await file_processor.process_files(
                        [(scan, "scan.pdf", os.path.getsize(scan)),
                         (typed, "typed.pdf", os.path.getsize(typed))],
                        thread_id="envelope-test", writer=events.append,
                        time_budget_s=16.0,
                    )
                    # Measured here: asyncio.run() below also waits for the
                    # hung thread at loop shutdown, which a server never does.
                    return fc, time.monotonic() - t0, [n for n, _ in stored]

            fc, elapsed, stored_at_return = asyncio.run(_inner())
        # 2 s of OCR and a hung embed cut to what is left minus
        # _STEP_MARGIN_S; 12 s+ without the caps.
        assert elapsed < 10.0, elapsed
        assert "typed.pdf" not in stored_at_return      # the hung embed is not registered
        assert len(fc.chromadb_collections) <= 1
        texts = {e["name"]: e["text"] for e in fc.to_dict()["extracted_texts"]}
        assert OCR_TEXT.strip()[:30] in texts["scan.pdf"]
        assert "petitioner" in texts["typed.pdf"]       # still extracted, just not embedded

    def test_small_files_go_first_and_upload_order_comes_back(self):
        """A big scan uploaded first no longer starves the small file
        behind it; the context still lists files in upload order."""
        order: list[str] = []
        events: list[dict] = []

        def fake_pages(path, pages, emit, name, budget_s=None, failed=None, **kw):
            order.append(name)
            return {i: OCR_TEXT for i in pages}

        with tempfile.TemporaryDirectory() as tmp:
            big = os.path.join(tmp, "big.pdf")
            small = os.path.join(tmp, "small.pdf")
            _make_scanner_pdf(big, None, pages=6)
            _make_scanner_pdf(small, None, pages=1)
            assert os.path.getsize(big) > os.path.getsize(small)

            async def _inner(budget):
                with (
                    patch.object(file_processor, "_store_in_chromadb", lambda *a: None),
                    patch.object(file_processor, "_vision_ocr_pdf_pages", fake_pages),
                ):
                    _stub_chat_store()
                    return await file_processor.process_files(
                        [(big, "big.pdf", os.path.getsize(big)),
                         (small, "small.pdf", os.path.getsize(small))],
                        thread_id="order-test", writer=events.append,
                        **({"time_budget_s": budget} if budget else {}),
                    )

            fc = asyncio.run(_inner(240.0))
            assert order == ["small.pdf", "big.pdf"]
            assert [p.original_name for p in fc.files] == ["big.pdf", "small.pdf"]
            assert [e["name"] for e in fc.to_dict()["extracted_texts"]] == ["big.pdf", "small.pdf"]
            assert [c.split("_")[-1] for c in fc.chromadb_collections] == \
                [p.file_id[:8] for p in fc.files]
            order.clear()
            asyncio.run(_inner(None))                  # no budget: upload order, as before
            assert order == ["big.pdf", "small.pdf"]


# ---------------------------------------------------------------------------
# process_files: garbled Latin layer repair
# ---------------------------------------------------------------------------

class TestGarbleRepair:

    GARBLE = {"garbled": True, "garbled_pages": [1], "garbled_pct": 50.0,
              "page_count": 2, "full_score": 9}

    def test_garbled_pages_first_and_unreached_page_keeps_its_layer(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = os.path.join(tmp, "typed.pdf")
            _make_scanner_pdf_pages(p, [CLEAN, CLEAN])
            events, stored, calls, _ = _run(
                p, {0: "SHOULD NOT BE USED", 1: OCR_TEXT}, failed={0},
                time_budget_s=240.0, garble=self.GARBLE)
            assert ("whole", 2) not in calls
            assert calls[0][:2] == ("pages", [1, 0])        # garbled page first
            assert calls[0][2] is not None                   # inside the budget
            assert len(stored) == 1
            assert "--- Page 2 ---\n" + OCR_TEXT.strip()[:30] in stored[0]
            assert "petitioner" in stored[0]                 # page 1 kept its layer
            assert UNREAD_PAGE_NOTE not in stored[0]

    def test_repair_that_reads_nothing_keeps_the_layer(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = os.path.join(tmp, "typed.pdf")
            _make_scanner_pdf_pages(p, [CLEAN, CLEAN])
            _, stored, _, _ = _run(p, {}, failed={0, 1}, garble=self.GARBLE)
            assert len(stored) == 1 and "petitioner" in stored[0]


# ---------------------------------------------------------------------------
# _vision_ocr_pdf_pages: caching across requests
# ---------------------------------------------------------------------------

def _reader(pdf_path, pages, batch_fn, cache_dir, **kw):
    with (
        patch.object(file_processor, "OCR_CACHE_DIR", cache_dir),
        patch.object(file_processor, "_ocr_batch", batch_fn),
        patch("core.clients.get_gemini_vision", lambda **k: object()),
    ):
        return file_processor._vision_ocr_pdf_pages(pdf_path, pages, None, "x.pdf", **kw)


class TestPageReaderCache:

    def test_page_in_flight_at_the_deadline_is_cached_for_the_resend(self):
        long_text = clean_english_layer()
        calls: list[int] = []

        def batch(llm, imgs, start):
            calls.append(start)
            if start == 1:
                time.sleep(1.2)
            return f"--- Pages {start + 1}-{start + 1} ---\n{long_text}"

        with tempfile.TemporaryDirectory() as tmp:
            p = os.path.join(tmp, "s.pdf")
            _make_scanner_pdf(p, None, pages=2)
            cache = os.path.join(tmp, "cache")
            with patch.object(file_processor, "OCR_CACHE_DIR", cache):
                failed: set = set()
                out = _reader(p, [0, 1], batch, cache, budget_s=0.4, failed=failed)
                assert out[0].startswith("The petitioner") and out[1] == ""
                assert failed == {1}
                # the slow page finishes after the request gave up on it
                deadline = time.monotonic() + 5
                while time.monotonic() < deadline and not any(
                        "_p1_" in f for f in (os.listdir(cache) if os.path.isdir(cache) else [])):
                    time.sleep(0.05)
                calls.clear()
                out2 = _reader(p, [0, 1], batch, cache)
            assert calls == []                          # both pages from the cache
            assert out2[1].startswith("The petitioner")

    def test_out_of_time_pages_go_to_timed_out_when_asked(self):
        """With `timed_out`, a page the budget ran out on is reported there
        (it can be read later), and a page whose call failed in `failed`."""
        long_text = clean_english_layer()

        def batch(llm, imgs, start):
            if start == 1:
                raise RuntimeError("vision 500")
            if start == 2:
                time.sleep(1.2)
            return f"--- Pages {start + 1}-{start + 1} ---\n{long_text}"

        with tempfile.TemporaryDirectory() as tmp:
            p = os.path.join(tmp, "s.pdf")
            _make_scanner_pdf(p, None, pages=3)
            cache = os.path.join(tmp, "cache")
            failed: set = set()
            timed_out: set = set()
            out = _reader(p, [0, 1, 2], batch, cache, budget_s=0.6,
                          failed=failed, timed_out=timed_out)
            assert out[0].startswith("The petitioner")
            assert failed == {1}
            assert timed_out == {2}

    def test_page_cached_by_another_request_meanwhile_is_not_read_again(self):
        """A resend while the first request is still reading: each page
        checks the cache just before it is read."""
        long_text = clean_english_layer()
        calls: list[int] = []

        with tempfile.TemporaryDirectory() as tmp:
            p = os.path.join(tmp, "s.pdf")
            _make_scanner_pdf(p, None, pages=2)
            cache = os.path.join(tmp, "cache")
            pdf_hash = file_processor._file_hash(p)

            def batch(llm, imgs, start):
                calls.append(start)
                if start == 0:
                    # the other request finishes page 2 while we read page 1
                    with patch.object(file_processor, "OCR_CACHE_DIR", cache):
                        file_processor._save_ocr_cache(f"{pdf_hash}_p1", "FROM THE OTHER REQUEST " * 20)
                return f"--- Pages {start + 1}-{start + 1} ---\n{long_text}"

            with patch.object(file_processor, "VISION_PAGE_MAX_CONCURRENT", 1):
                out = _reader(p, [0, 1], batch, cache)
            assert calls == [0]
            assert out[1].startswith("FROM THE OTHER REQUEST")

    def test_garbled_page_is_not_cached(self):
        loop = " ".join(["ज."] * 400)

        def batch(llm, imgs, start):
            return f"--- Pages 1-1 ---\n{loop}"

        with tempfile.TemporaryDirectory() as tmp:
            p = os.path.join(tmp, "s.pdf")
            _make_scanner_pdf(p, None, pages=1)
            cache = os.path.join(tmp, "cache")
            _reader(p, [0], batch, cache)
            assert not os.path.isdir(cache) or not os.listdir(cache)


# ---------------------------------------------------------------------------
# Pure helpers
# ---------------------------------------------------------------------------

class TestHelpers:

    def test_assemble_orders_pages_and_marks_only_failed_ones(self):
        text, unread = _assemble_ocr_pages(4, {0: "a", 1: "", 2: "", 3: "d"}, {2})
        assert unread == [2]
        assert text == ("--- Page 1 ---\na\n\n--- Page 3 ---\n"
                        f"{UNREAD_PAGE_NOTE}\n\n--- Page 4 ---\nd")

    def test_assemble_marks_late_pages_apart(self):
        text, unread = _assemble_ocr_pages(
            4, {0: "a", 1: "", 2: "", 3: ""}, {2}, {3})
        assert unread == [2, 3]
        assert text == ("--- Page 1 ---\na\n\n--- Page 3 ---\n"
                        f"{UNREAD_PAGE_NOTE}\n\n--- Page 4 ---\n{LATE_PAGE_NOTE}")

    def test_page_ranges(self):
        assert _page_ranges([9, 3, 4, 5, 11, 12]) == "3-5, 9, 11-12"
        assert _page_ranges([7]) == "7" and _page_ranges([]) == ""

    def test_budget_with_and_without_a_deadline(self):
        budget, wait = _page_ocr_budget(time.monotonic() + 200.0, 266)
        assert 200.0 - _POST_OCR_RESERVE_S - 1 < budget <= 200.0 - _POST_OCR_RESERVE_S
        assert wait == pytest.approx(budget + 15, abs=0.1)
        assert _page_ocr_budget(None, 3) == (None, 270.0)
        assert _page_ocr_budget(None, 266)[1] == 900.0

    def test_spent_budget_never_reaches_past_the_envelope(self):
        """A second scanned file after a big one: the OCR gets a token
        budget and the wait ends before the deadline, so the gateway's
        envelope - which drops every file - is never crossed."""
        assert _PAGE_OCR_MIN_BUDGET_S <= 1.0
        spent, wait = _page_ocr_budget(time.monotonic() - 5.0, 266)
        assert spent == _PAGE_OCR_MIN_BUDGET_S and wait <= spent + 1.0
        budget, wait = _page_ocr_budget(time.monotonic() + 12.0, 266)
        assert budget == _PAGE_OCR_MIN_BUDGET_S
        assert wait <= 12.0 - 4.0                  # inside the deadline

    def test_cacheable(self):
        assert _page_text_cacheable("stamp")                 # short is fine
        assert _page_text_cacheable(clean_hindi_layer())
        assert not _page_text_cacheable("")
        assert not _page_text_cacheable("   ")
        assert not _page_text_cacheable(" ".join(["ज."] * 400))


# ---------------------------------------------------------------------------
# Document agent: the answer says which pages it does not cover
# ---------------------------------------------------------------------------

class TestUnreadPagesNote:

    def _doc(self, text, name="bundle.pdf"):
        return Document(page_content=text, metadata={"source": name})

    def test_marker_matches_the_file_processor(self):
        from core import page_status
        assert file_processor.UNREAD_PAGE_NOTE == page_status.UNREAD_PAGE_NOTE
        assert page_status.scan_text(f"--- Page 7 ---\n{UNREAD_PAGE_NOTE}") == ([7], [], [])

    def test_no_unread_pages_no_note(self):
        from agents.document import unread_pages_note
        assert unread_pages_note([self._doc("--- Page 1 ---\ntext")]) == ""

    def test_note_names_the_file_and_the_pages(self):
        from agents.document import unread_pages_note
        text = "\n\n".join(
            [f"--- Page {i} ---\nread" for i in (1, 2)]
            + [f"--- Page {i} ---\n{UNREAD_PAGE_NOTE}" for i in (3, 4, 5, 9)])
        note = unread_pages_note([self._doc(text), self._doc("--- Page 1 ---\nok", "b.pdf")])
        assert note.startswith("> ⚠ **Pages not read.** This answer is not a "
                               "complete review of the documents")
        assert "\"bundle.pdf\": 4 pages could not be read (pages 3-5, 9)" in note
        assert "b.pdf" not in note
        assert note.rstrip().endswith("---")

    def test_note_tells_late_pages_from_unreadable_ones(self):
        from agents.document import unread_pages_note
        text = "\n\n".join(
            ["--- Page 1 ---\nread",
             f"--- Page 2 ---\n{UNREAD_PAGE_NOTE}"]
            + [f"--- Page {i} ---\n{LATE_PAGE_NOTE}" for i in range(3, 11)])
        note = unread_pages_note([self._doc(text)], {"bundle.pdf": 10})
        assert "8 of 10 pages not read in time (pages 3-10)" in note
        assert "1 of 10 pages could not be read (page 2)" in note
        assert "Send the file again" in note and "clearer copy" in note

    def test_export_removes_the_note(self):
        from agents.document import unread_pages_note
        from core.lawyer_notes import strip_from_markdown
        note = unread_pages_note([self._doc(f"--- Page 2 ---\n{UNREAD_PAGE_NOTE}")])
        body = "## Forum & Parties\n\nThe petitioner ..."
        assert strip_from_markdown(note + body).strip() == body

    def test_file_missing_from_chroma_is_read_from_the_kept_text(self):
        """One file stored in Chroma, the next one's embedding cut short by
        the upload budget: both reach the model."""
        from agents import document as doc
        import tools.shared.vectordb_tools as vt
        seen_docs: list = []

        class _Tool:
            @staticmethod
            def invoke(args):
                return {"full_text": "A FROM CHROMA", "source_file": "a.pdf",
                        "chunk_count": 1}

        def fake_generate(query, docs, *a, **k):
            seen_docs.extend(docs)
            return "SUMMARY", 1

        state = {
            "query": "Provide me this in short",
            "original_query": "Provide me this in short",
            "chat_history": [],
            "file_context": {
                "chromadb_collections": ["inline_t_aaaa"],
                "extracted_texts": [{"name": "a.pdf", "text": "A KEPT"},
                                    {"name": "b.pdf", "text": "B KEPT"}],
            },
        }
        with (
            patch.object(vt, "get_full_attachment", _Tool()),
            patch.object(doc, "_generate_from_docs", fake_generate),
        ):
            asyncio.run(doc.document_node(state))
        got = {d.metadata["source"]: d.page_content for d in seen_docs}
        assert got == {"a.pdf": "A FROM CHROMA", "b.pdf": "B KEPT"}

    def test_document_node_opens_the_answer_with_the_note(self):
        from agents import document as doc
        text = f"--- Page 1 ---\n{OCR_TEXT}\n\n--- Page 2 ---\n{UNREAD_PAGE_NOTE}"
        state = {
            "query": "Provide me this in short",
            "original_query": "Provide me this in short",
            "chat_history": [],
            "file_context": {"extracted_texts": [{"name": "bundle.pdf", "text": text}]},
        }
        with patch.object(doc, "_generate_from_docs", lambda *a, **k: ("SUMMARY BODY", 5)):
            out = asyncio.run(doc.document_node(state))
        content = out["agent_results"]["Document"].content
        assert content.startswith("> ⚠ **Pages not read.** This answer is not a "
                                  "complete review")
        assert "\"bundle.pdf\": 1 page could not be read (page 2)" in content
        assert content.endswith("SUMMARY BODY")

    def test_model_is_told_which_pages_it_has_not_seen(self):
        from agents import document as doc
        text = f"--- Page 1 ---\n{OCR_TEXT}\n\n--- Page 2 ---\n{LATE_PAGE_NOTE}"
        seen: list = []
        state = {
            "query": "Provide me this in short",
            "original_query": "Provide me this in short",
            "chat_history": [],
            "file_context": {"extracted_texts": [
                {"name": "bundle.pdf", "text": text, "page_count": 2,
                 "pages_failed": [], "pages_late": [2], "pages_pending": []}]},
        }

        def fake_generate(query, docs, *a, **k):
            seen.extend(docs)
            return "SUMMARY BODY", 5

        with patch.object(doc, "_generate_from_docs", fake_generate):
            asyncio.run(doc.document_node(state))
        assert seen[0].page_content.startswith(
            "[READING STATUS: 1 of 2 pages of this document is NOT in the text")
        assert "page 2 was not read in time" in seen[0].page_content


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-v"]))
