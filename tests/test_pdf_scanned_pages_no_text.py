"""Scanned pages with no text layer inside a PDF that otherwise has text.

Incident 2026-11-20: a 390-page writ petition mixed typed pages with scans.
109 pages had an empty text layer. Because the file as a whole had text, the
scanned-PDF branch never ran, the junk-layer check skipped empty pages, and
the summary was written from about 280 pages with no warning.

Covered here:
  - `_detect_unread_scanned_pages`: which pages count
  - `process_files`: those pages are read with page OCR and spliced in; a
    page that could not be read leaves a note in the text and a warning
  - `_vision_ocr_pdf_pages`: the time budget, the `failed` report, order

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

_ROOT = Path(__file__).resolve().parent.parent
for _p in (str(_ROOT), str(_ROOT / "tests")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from core import file_processor  # noqa: E402
from core.file_processor import (  # noqa: E402
    UNREAD_PAGE_NOTE,
    _SCANNER_LAYER_MIN_COVERAGE,
    _SCANNER_LAYER_MIN_TOKENS,
    _UNREAD_PAGE_MIN_COVERAGE,
    _detect_unread_scanned_pages,
)
from test_pdf_junk_ocr_layer import (  # noqa: E402
    _make_scanner_pdf_pages,
    _stages,
    _stub_chat_store,
    clean_english_layer,
    clean_hindi_layer,
    synthetic_latin_soup,
)

CLEAN = clean_english_layer().splitlines()
OCR_TEXT = clean_hindi_layer()


# ---------------------------------------------------------------------------
# _detect_unread_scanned_pages
# ---------------------------------------------------------------------------

class TestDetector:

    def test_empty_layer_on_a_full_page_image_is_returned(self):
        assert _detect_unread_scanned_pages(["typed " * 80, "", "  \n "],
                                            [1.0, 1.0, 0.9]) == [1, 2]

    def test_empty_page_without_an_image_is_not_returned(self):
        """A blank page, or a typed page, has nothing for OCR to read."""
        assert _detect_unread_scanned_pages(["", ""], [0.0, 0.2]) == []

    def test_empty_page_coverage_boundary(self):
        below = _detect_unread_scanned_pages([""], [_UNREAD_PAGE_MIN_COVERAGE - 0.01])
        at = _detect_unread_scanned_pages([""], [_UNREAD_PAGE_MIN_COVERAGE])
        assert below == [] and at == [0]

    def test_cropped_scan_with_no_text_is_returned(self):
        """Page 344 of the incident file: image over 0.71 of the page."""
        assert _detect_unread_scanned_pages([""], [0.71]) == [0]

    def test_thin_layer_needs_a_full_page_image(self):
        """A typed cover page with a seal on it keeps its own text."""
        below = _detect_unread_scanned_pages(["IN THE HIGH COURT"],
                                             [_SCANNER_LAYER_MIN_COVERAGE - 0.01])
        at = _detect_unread_scanned_pages(["IN THE HIGH COURT"],
                                          [_SCANNER_LAYER_MIN_COVERAGE])
        assert below == [] and at == [0]

    def test_thin_layer_on_an_image_is_returned(self):
        """A page number and a stamp is not the page's text."""
        thin = " ".join(["w"] * (_SCANNER_LAYER_MIN_TOKENS - 1))
        enough = " ".join(["w"] * _SCANNER_LAYER_MIN_TOKENS)
        assert _detect_unread_scanned_pages([thin, enough], [1.0, 1.0]) == [0]

    def test_missing_coverage_entries_count_as_no_image(self):
        assert _detect_unread_scanned_pages(["", ""], [1.0]) == [0]


# ---------------------------------------------------------------------------
# process_files
# ---------------------------------------------------------------------------

def _run(pdf_path: str, page_ocr: dict[int, str], *, failed: set | None = None,
         time_budget_s: float | None = None):
    """process_files on one PDF. Page OCR is stubbed to `page_ocr`; pages in
    `failed` are reported as not read. Returns (events, stored, calls, fc);
    `calls` holds ("whole", n) and ("pages", [indexes], budget_s)."""
    events: list[dict] = []
    stored: list[str] = []
    calls: list[tuple] = []

    def fake_whole(path, page_count, emit, name):
        calls.append(("whole", page_count))
        return OCR_TEXT

    def fake_pages(path, pages, emit, name, budget_s=None, failed_out=None, **kw):
        failed_out = kw.get("failed", failed_out)
        calls.append(("pages", list(pages), budget_s))
        if failed_out is not None:
            failed_out.update(i for i in pages if i in (failed or set()))
        return {i: page_ocr.get(i, "") for i in pages}

    async def _inner():
        with (
            patch.object(file_processor, "upload_to_gemini",
                         lambda *a, **k: ("gemini://uri", "files/abc", "2099-01-01")),
            patch.object(file_processor, "is_gemini_supported", lambda *a, **k: True),
            patch.object(file_processor, "_store_in_chromadb",
                         lambda text, cid, name: stored.append(text)),
            patch.object(file_processor, "_vision_ocr_pdf", fake_whole),
            patch.object(file_processor, "_vision_ocr_pdf_pages", fake_pages),
        ):
            _stub_chat_store()
            kwargs = {}
            if time_budget_s is not None:
                kwargs["time_budget_s"] = time_budget_s
            return await file_processor.process_files(
                [(pdf_path, os.path.basename(pdf_path), os.path.getsize(pdf_path))],
                thread_id="no-text-pages-test",
                writer=events.append,
                **kwargs,
            )

    fc = asyncio.run(_inner())
    return events, stored, calls, fc


def _make_typed_pdf(path: str, pages: list[list[str]]) -> None:
    """A born-digital PDF: text only, no image behind any page."""
    import fitz
    doc = fitz.open()
    for lines in pages:
        page = doc.new_page(width=400, height=560)
        y = 30
        for line in lines:
            page.insert_text((20, y), line, fontsize=9)
            y += 12
    doc.save(path)
    doc.close()


class TestProcessFiles:

    def test_scanned_page_without_text_is_read_and_spliced_in(self):
        """The incident: typed page, then a scan with no text layer."""
        with tempfile.TemporaryDirectory() as tmp:
            p = os.path.join(tmp, "wp.pdf")
            _make_scanner_pdf_pages(p, [CLEAN, None, CLEAN])
            events, stored, calls, fc = _run(p, {1: OCR_TEXT})
            assert calls == [("pages", [1], None)]
            assert len(stored) == 1
            assert "--- Page 2 ---" in stored[0] and "आवेदक" in stored[0]
            assert stored[0].index("--- Page 1 ---") < stored[0].index("--- Page 2 ---") \
                < stored[0].index("--- Page 3 ---")
            note = [e for e in events if e.get("stage") == "pdf_scanned_pages"]
            assert note and note[0]["page_numbers"] == [2]
            assert "pdf_layer_rejected" not in _stages(events)
            assert "partial_read_warning" not in _stages(events)
            assert UNREAD_PAGE_NOTE not in stored[0]
            # the typed pages are kept and the file is not marked unreadable
            assert "petitioner" in stored[0]
            assert "unreadable_warning" not in _stages(events)

    def test_blank_scanned_page_is_left_out_quietly(self):
        """OCR ran and found nothing: an empty sheet, not a failure."""
        with tempfile.TemporaryDirectory() as tmp:
            p = os.path.join(tmp, "wp.pdf")
            _make_scanner_pdf_pages(p, [CLEAN, None])
            events, stored, calls, _ = _run(p, {})
            assert calls == [("pages", [1], None)]
            assert "--- Page 2 ---" not in stored[0]
            assert UNREAD_PAGE_NOTE not in stored[0]
            assert "partial_read_warning" not in _stages(events)

    def test_page_that_could_not_be_read_is_marked_and_warned(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = os.path.join(tmp, "wp.pdf")
            _make_scanner_pdf_pages(p, [CLEAN, None, None])
            events, stored, _, _ = _run(p, {1: OCR_TEXT}, failed={2})
            assert f"--- Page 3 ---\n{UNREAD_PAGE_NOTE}" in stored[0]
            assert "आवेदक" in stored[0]
            warn = [e for e in events if e.get("stage") == "partial_read_warning"]
            assert warn and warn[0]["unread_pages"] == [3]
            assert warn[0]["pages_failed"] == [3] and warn[0]["pages_late"] == []
            assert "1 of 3 pages of \"wp.pdf\" could not be read (pages 3)" in warn[0]["message"]

    def test_thin_layer_is_replaced_only_by_a_longer_read(self):
        thin = ["Page 14", "EXHIBIT C"]
        with tempfile.TemporaryDirectory() as tmp:
            p = os.path.join(tmp, "wp.pdf")
            _make_scanner_pdf_pages(p, [CLEAN, thin, thin])
            # page 2: OCR found the page; page 3: OCR found less than the layer
            events, stored, calls, _ = _run(p, {1: OCR_TEXT, 2: "x"})
            assert calls == [("pages", [1, 2], None)]
            page2 = stored[0].split("--- Page 2 ---")[1].split("--- Page 3 ---")[0]
            page3 = stored[0].split("--- Page 3 ---")[1]
            assert "आवेदक" in page2 and "EXHIBIT C" not in page2
            assert "EXHIBIT C" in page3
            assert "partial_read_warning" not in _stages(events)

    def test_thin_layer_is_kept_when_the_read_fails(self):
        thin = ["Page 14", "EXHIBIT C"]
        with tempfile.TemporaryDirectory() as tmp:
            p = os.path.join(tmp, "wp.pdf")
            _make_scanner_pdf_pages(p, [CLEAN, thin])
            events, stored, _, _ = _run(p, {}, failed={1})
            assert "EXHIBIT C" in stored[0]
            assert UNREAD_PAGE_NOTE not in stored[0]
            assert "partial_read_warning" not in _stages(events)

    def test_junk_pages_go_first_and_both_kinds_are_spliced(self):
        junk = synthetic_latin_soup().splitlines()
        with tempfile.TemporaryDirectory() as tmp:
            p = os.path.join(tmp, "wp.pdf")
            _make_scanner_pdf_pages(p, [CLEAN, None, CLEAN, junk, CLEAN])
            events, stored, calls, _ = _run(p, {1: "BLANKPAGE " + OCR_TEXT,
                                                3: "JUNKPAGE " + OCR_TEXT})
            assert calls == [("pages", [3, 1], None)]      # junk first
            assert "BLANKPAGE" in stored[0] and "JUNKPAGE" in stored[0]
            assert "viwimen" not in stored[0]
            stages = _stages(events)
            assert "pdf_layer_rejected" in stages and "pdf_scanned_pages" in stages

    def test_typed_pdf_with_an_empty_page_runs_no_ocr(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = os.path.join(tmp, "typed.pdf")
            _make_typed_pdf(p, [CLEAN, [], CLEAN])
            events, stored, calls, _ = _run(p, {1: "MUST NOT APPEAR"})
            assert calls == []
            assert "MUST NOT APPEAR" not in stored[0]
            assert "pdf_scanned_pages" not in _stages(events)

    def test_fully_scanned_pdf_is_read_page_by_page(self):
        """No layer anywhere: every page goes to the page reader in one call,
        the whole-file reader never runs (2026-12-01)."""
        with tempfile.TemporaryDirectory() as tmp:
            p = os.path.join(tmp, "scan.pdf")
            _make_scanner_pdf_pages(p, [None, None])
            _, stored, calls, _ = _run(p, {0: OCR_TEXT, 1: OCR_TEXT})
            assert calls == [("pages", [0, 1], None)]
            assert "--- Page 1 ---" in stored[0] and "--- Page 2 ---" in stored[0]

    def test_time_budget_reaches_the_page_ocr(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = os.path.join(tmp, "wp.pdf")
            _make_scanner_pdf_pages(p, [CLEAN, None])
            _, _, calls, _ = _run(p, {1: OCR_TEXT}, time_budget_s=240.0)
            budget = calls[0][2]
            reserve = file_processor._POST_OCR_RESERVE_S
            assert budget is not None and 240.0 - reserve - 30 < budget <= 240.0 - reserve

    def test_spent_time_budget_leaves_only_the_floor(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = os.path.join(tmp, "wp.pdf")
            _make_scanner_pdf_pages(p, [CLEAN, None])
            _, _, calls, _ = _run(p, {1: OCR_TEXT}, time_budget_s=5.0)
            assert calls[0][2] == file_processor._PAGE_OCR_MIN_BUDGET_S


# ---------------------------------------------------------------------------
# _vision_ocr_pdf_pages: budget, failed report, order
# ---------------------------------------------------------------------------

class TestPageOcrBudget:

    def _run(self, pdf_path, pages, batch_fn, cache_dir, **kw):
        with (
            patch.object(file_processor, "OCR_CACHE_DIR", cache_dir),
            patch.object(file_processor, "_ocr_batch", batch_fn),
            patch.object(file_processor, "VISION_PAGE_MAX_CONCURRENT", 1),
            patch("core.clients.get_gemini_vision", lambda **k: object()),
        ):
            return file_processor._vision_ocr_pdf_pages(
                pdf_path, pages, None, "x.pdf", **kw)

    def test_budget_stops_the_run_and_reports_unread_pages(self):
        long_text = clean_english_layer()

        def batch(llm, imgs, start):
            if start != 0:
                time.sleep(3.0)
            return f"--- Pages {start + 1}-{start + 1} ---\n{long_text}"

        with tempfile.TemporaryDirectory() as tmp:
            p = os.path.join(tmp, "s.pdf")
            _make_scanner_pdf_pages(p, [None, None, None])
            failed: set = set()
            t0 = time.monotonic()
            out = self._run(p, [0, 1, 2], batch, os.path.join(tmp, "cache"),
                            budget_s=1.0, failed=failed)
            took = time.monotonic() - t0
            assert took < 2.5, took                  # did not wait for the slow pages
            assert out[0].startswith("The petitioner")
            assert out[1] == "" and out[2] == ""
            assert failed == {1, 2}

    def test_errored_page_is_reported_as_failed(self):
        def batch(llm, imgs, start):
            raise RuntimeError("boom")

        with tempfile.TemporaryDirectory() as tmp:
            p = os.path.join(tmp, "s.pdf")
            _make_scanner_pdf_pages(p, [None, None])
            failed: set = set()
            out = self._run(p, [1], batch, os.path.join(tmp, "cache"), failed=failed)
            assert out == {1: ""} and failed == {1}

    def test_blank_result_is_not_a_failure(self):
        def batch(llm, imgs, start):
            return f"--- Pages {start + 1}-{start + 1} ---\n"

        with tempfile.TemporaryDirectory() as tmp:
            p = os.path.join(tmp, "s.pdf")
            _make_scanner_pdf_pages(p, [None])
            failed: set = set()
            out = self._run(p, [0], batch, os.path.join(tmp, "cache"), failed=failed)
            assert out == {0: ""} and failed == set()

    def test_pages_are_read_in_the_order_given(self):
        order = []
        long_text = clean_english_layer()

        def batch(llm, imgs, start):
            order.append(start)
            return f"--- Pages {start + 1}-{start + 1} ---\n{long_text}"

        with tempfile.TemporaryDirectory() as tmp:
            p = os.path.join(tmp, "s.pdf")
            _make_scanner_pdf_pages(p, [None, None, None])
            self._run(p, [2, 0, 1], batch, os.path.join(tmp, "cache"))
            assert order == [2, 0, 1]
