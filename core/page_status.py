"""Which pages of an uploaded document were read, and how an answer says so.

The file processor marks every page it could not give the agents with one of
three markers, in place of the page's text, under the page's usual
``--- Page N ---`` header:

    UNREAD_PAGE_NOTE   the page was tried and could not be read (the OCR call
                       failed after its retries). A clearer copy is needed.
    LATE_PAGE_NOTE     the file's time ran out before the page was reached,
                       and nothing will read it later. Sending the file again
                       reads it (pages already read are kept).
    PENDING_PAGE_NOTE  the time ran out, and the page is queued for reading in
                       the background (core.file_ocr_jobs). Asking again after
                       that includes it.

The markers travel with the text into ChromaDB and ``extracted_texts``, so the
status is known on the upload turn and on every follow-up, from the text
alone. ``FileContext.to_dict`` also lists the pages per file, with the page
count, for the turn that has them.

Two outputs:
  * ``pages_not_read_note`` - the note an answer or draft opens with. Same
    shape as the other lawyer notes (``> ⚠`` + a bold lead registered in
    ``core.lawyer_notes.DRAFT_NOTE_MARKERS`` + ``---``), so Word / PDF export
    removes it from the filed copy.
  * ``reading_status_header`` - one line put in front of a document's text in
    the model's prompt, so the model knows what it has not seen and does not
    present the documents as fully reviewed.

Kept free of the PDF stack so agents can import it cheaply.
"""
from __future__ import annotations

import math
import re
from dataclasses import dataclass, field

UNREAD_PAGE_NOTE = "[This scanned page could not be read.]"
LATE_PAGE_NOTE = "[This page was not read in time.]"
PENDING_PAGE_NOTE = "[This page is still being read.]"

NOTE_LEAD = "**Pages not read.**"

# Background reading speed used for the "about N minutes" estimate. Measured
# 2026-12-14 on the 1,035-page charge sheet and 448-page writ: 0.6-0.9 s per
# page at 12 pages in flight. Rounded up: an estimate that is too short sends
# the lawyer back before the pages are in.
SECONDS_PER_PENDING_PAGE = 1.2

_MARKER_RE = re.compile(
    r"--- Page (\d+) ---[ \t]*\r?\n[ \t]*("
    + "|".join(re.escape(m) for m in (UNREAD_PAGE_NOTE, LATE_PAGE_NOTE, PENDING_PAGE_NOTE))
    + r")"
)
_PAGE_HEADER_RE = re.compile(r"--- Page (\d+) ---")


@dataclass
class PageStatus:
    """Reading status of one document. Page numbers are 1-based."""
    name: str
    page_count: int = 0                   # 0 when unknown (follow-up turns)
    failed: list[int] = field(default_factory=list)
    late: list[int] = field(default_factory=list)
    pending: list[int] = field(default_factory=list)
    # No text of it could be loaded on this turn: nothing in the answer comes
    # from this document.
    unopened: bool = False

    @property
    def not_read(self) -> int:
        return len(self.failed) + len(self.late) + len(self.pending)

    @property
    def incomplete(self) -> bool:
        return self.unopened or self.not_read > 0


def page_ranges(pages) -> str:
    """1-based page numbers as compact ranges: [3, 4, 5, 9] -> '3-5, 9'."""
    nums = sorted(set(int(p) for p in pages))
    out: list[str] = []
    i = 0
    while i < len(nums):
        j = i
        while j + 1 < len(nums) and nums[j + 1] == nums[j] + 1:
            j += 1
        out.append(f"{nums[i]}-{nums[j]}" if j > i else str(nums[i]))
        i = j + 1
    return ", ".join(out)


def _pp(pages) -> str:
    """'page 7' or 'pages 3-5, 9'."""
    return ("page " if len(set(pages)) == 1 else "pages ") + page_ranges(pages)


def scan_text(text: str) -> tuple[list[int], list[int], list[int]]:
    """(failed, late, pending) 1-based page numbers marked in ``text``."""
    failed: set[int] = set()
    late: set[int] = set()
    pending: set[int] = set()
    for m in _MARKER_RE.finditer(text or ""):
        page, marker = int(m.group(1)), m.group(2)
        if marker == UNREAD_PAGE_NOTE:
            failed.add(page)
        elif marker == LATE_PAGE_NOTE:
            late.add(page)
        else:
            pending.add(page)
    return sorted(failed), sorted(late), sorted(pending)


def status_from_entry(entry: dict) -> PageStatus:
    """Status of one ``extracted_texts`` entry ({name, text, page_count?,
    pages_failed?, pages_late?, pages_pending?}). The lists the file
    processor put on the entry win; otherwise the markers in the text."""
    name = entry.get("name") or "the attached file"
    text = entry.get("text") or ""
    failed, late, pending = scan_text(text)
    if any(k in entry for k in ("pages_failed", "pages_late", "pages_pending")):
        failed = sorted(set(entry.get("pages_failed") or []))
        late = sorted(set(entry.get("pages_late") or []))
        pending = sorted(set(entry.get("pages_pending") or []))
    return PageStatus(name=name, page_count=int(entry.get("page_count") or 0),
                      failed=failed, late=late, pending=pending)


def status_from_text(name: str, text: str, page_count: int = 0) -> PageStatus:
    failed, late, pending = scan_text(text)
    return PageStatus(name=name or "the attached file", page_count=page_count,
                      failed=failed, late=late, pending=pending)


def eta_minutes(pending_pages: int) -> int:
    """Rough minutes until ``pending_pages`` are read in the background."""
    if pending_pages <= 0:
        return 0
    return max(1, math.ceil(pending_pages * SECONDS_PER_PENDING_PAGE / 60))


def _of_total(n: int, st: PageStatus) -> str:
    if st.page_count:
        return f"{n:,} of {st.page_count:,} pages"
    return f"{n:,} page" if n == 1 else f"{n:,} pages"


def _file_clause(st: PageStatus) -> str:
    if st.unopened:
        return f"\"{st.name}\": could not be opened"
    bits: list[str] = []
    if st.pending:
        bits.append(f"{_of_total(len(st.pending), st)} still being read "
                    f"({_pp(st.pending)})")
    if st.late:
        bits.append(f"{_of_total(len(st.late), st)} not read in time "
                    f"({_pp(st.late)})")
    if st.failed:
        bits.append(f"{_of_total(len(st.failed), st)} could not be read "
                    f"({_pp(st.failed)})")
    return f"\"{st.name}\": " + "; ".join(bits)


def pages_not_read_note(statuses: list[PageStatus], *, kind: str = "answer") -> str:
    """The note an answer (``kind="answer"``) or a draft (``kind="draft"``)
    opens with when any document has pages it did not see. Empty otherwise.

    Says, per document, how many pages are still being read, were not read in
    time, or could not be read, and what the lawyer can do about each. It
    never lets the answer pass as a complete review.
    """
    todo = [s for s in statuses if s.incomplete]
    if not todo:
        return ""
    what = "draft" if kind == "draft" else "answer"
    files = ". ".join(_file_clause(s) for s in todo)
    pending = sum(len(s.pending) for s in todo)
    late = sum(len(s.late) for s in todo)
    failed = sum(len(s.failed) for s in todo)
    after: list[str] = []
    if pending:
        mins = eta_minutes(pending)
        after.append(
            f"The pages still being read are being read now (about {mins} "
            f"minute{'s' if mins != 1 else ''}); ask again after that to "
            f"include them."
        )
    if late:
        after.append("Send the file again to include the pages not read in "
                     "time; the pages already read are kept.")
    if failed:
        after.append("Pages that could not be read need a clearer copy.")
    if any(s.unopened for s in todo):
        after.append("Send a file that could not be opened again, then repeat "
                     "the request.")
        if all(s.unopened for s in todo):
            return (
                f"> ⚠ {NOTE_LEAD} This {what} does not use every document on "
                f"this thread. {files}. Nothing in it is reflected here. "
                f"{' '.join(after)}\n\n---\n\n"
            )
    return (
        f"> ⚠ {NOTE_LEAD} This {what} is not a complete review of the "
        f"documents: it is based only on the pages that were read. {files}. "
        f"Nothing on those pages is reflected here. {' '.join(after)}"
        f"\n\n---\n\n"
    )


UNOPENED_HEADER = (
    "[READING STATUS: this document could not be opened and none of its text is "
    "here. Do not state or imply that it was read or reviewed, and do not guess "
    "what it contains.]"
)


def reading_status_header(st: PageStatus) -> str:
    """One line in front of a document's text in a model prompt. Empty when
    every page was read."""
    if not st.incomplete:
        return ""
    if st.unopened:
        return UNOPENED_HEADER
    parts: list[str] = []
    def _verb(pages, plural: str, single: str) -> str:
        return single if len(set(pages)) == 1 else plural

    if st.pending:
        parts.append(f"{_pp(st.pending)} {_verb(st.pending, 'are', 'is')} "
                     f"still being read")
    if st.late:
        parts.append(f"{_pp(st.late)} {_verb(st.late, 'were', 'was')} "
                     f"not read in time")
    if st.failed:
        parts.append(f"{_pp(st.failed)} could not be read")
    total = f" of {st.page_count:,}" if st.page_count else ""
    noun = "page" if st.not_read == 1 and not st.page_count else "pages"
    return (
        f"[READING STATUS: {st.not_read:,}{total} {noun} of this document "
        f"{'is' if st.not_read == 1 else 'are'} "
        f"NOT in the text below ({'; '.join(parts)}). Do not state or imply "
        f"that the whole document was read or reviewed, and do not guess what "
        f"those pages contain.]"
    )


# The note as `pages_not_read_note` writes it (and as a model editing a
# draft may hand it back): the quoted lead line, any quoted lines after it,
# and the rule that closes it.
_NOTE_BLOCK_RE = re.compile(
    r"(?m)^[ \t]*>[ \t]*(?:⚠[ \t]*)?" + re.escape(NOTE_LEAD) + r"[^\n]*(?:\n|\Z)"
    r"(?:[ \t]*>[^\n]*(?:\n|\Z))*"
    r"(?:[ \t]*\n)*"
    r"(?:[ \t]*-{3,}[ \t]*(?:\n|\Z))?"
    r"(?:[ \t]*\n)*"
)


def strip_pages_note(md: str) -> str:
    """``md`` without a pages-not-read note. A follow-up edit of a draft
    starts from the draft without it, and gets the note again only if pages
    are still missing then."""
    return _NOTE_BLOCK_RE.sub("", md or "")


def with_pages_note(md: str, statuses: list[PageStatus], *, kind: str = "draft") -> str:
    """``md`` opening with the current note (or with none, when every page
    has been read since)."""
    return pages_not_read_note(statuses, kind=kind) + strip_pages_note(md)


def highest_page(text: str) -> int:
    """Largest ``--- Page N ---`` number in ``text`` (0 if none)."""
    nums = [int(n) for n in _PAGE_HEADER_RE.findall(text or "")]
    return max(nums) if nums else 0
