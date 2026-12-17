"""Is a quoted passage really on the page it is cited to?

A cite in the brief carries the page and, often, a few exact words from it. The
page is checked against the document; this module checks the words against the
text the system read from that page. Plain string work: no model is asked.

Only letters and digits are compared (any script), so line breaks, spacing,
punctuation and case never decide the answer. A quote with an ellipsis is
several pieces; every piece must be there, in any order.

The answer is one of:
  ``found``       every piece is on the cited page
  ``other_page``  not there, but all of it is on another page of the document
  ``not_found``   not in the document's text as read
  ``None``        cannot be told: no quote, a quote too short to mean anything,
                  no page text, page text that was cut to fit, or every word of
                  the quote is on the cited page but not in that order (a table or
                  a letterhead, where reading order is a matter of layout)

Logging rule: this module logs nothing.
"""
from __future__ import annotations

import re
import unicodedata
from typing import Optional

MIN_CHARS = 4                       # shorter than this matches by accident
CUT_MARK = " [cut]"                 # what core/case_brief_prompt.py appends to a shortened line

_RE_NUMBER = re.compile(r"\d(?:[\d.,/:-]*\d)?")
_RE_GAP = re.compile(r"…|\.{3,}|\[\s*\.{2,}\s*\]")

FOUND, OTHER_PAGE, NOT_FOUND = "found", "other_page", "not_found"


def squash(text: str) -> str:
    """Letters, marks and digits of ``text``, lower-cased, nothing between them."""
    return "".join(ch for ch in unicodedata.normalize("NFKC", text or "").casefold()
                   if unicodedata.category(ch)[0] in "LMN")


def pieces(quote: str) -> list[str]:
    parts = [squash(p) for p in _RE_GAP.split(quote or "")]
    kept = [p for p in parts if len(p) >= MIN_CHARS]
    return kept if kept else ([] if sum(map(len, parts)) < MIN_CHARS else ["".join(parts)])


def numbers(text: str) -> set[str]:
    """Whole numbers, dates and amounts ("12/11/2026", "15,50,000"), so that a
    wrong digit never passes as part of some longer number."""
    return {squash(n) for n in _RE_NUMBER.findall(unicodedata.normalize("NFKC", text or ""))}


def words(text: str) -> list[str]:
    """The words between the numbers, each squashed on its own."""
    rest = _RE_NUMBER.sub(" ", unicodedata.normalize("NFKC", text or ""))
    return [w for w in (squash(p) for p in re.split(r"[\s/|:;,.()\[\]-]+", rest)) if w]


def place(cite: dict) -> str:
    """Where a cite points, as it is printed: ``D3 p.2``, or ``D4 at 12:30``
    for a recording. Empty when it names no place."""
    label = cite.get("label")
    if label and cite.get("at"):
        return f"{label} at {cite['at']}"
    return f"{label} p.{cite['page']}" if label and cite.get("page") else ""


def places(cites: list[dict]) -> str:
    return ", ".join(dict.fromkeys(filter(None, map(place, cites or []))))


class PageIndex:
    """The squashed text of one document, by page (``None`` for text that has
    no page number: Word, plain text, spreadsheets)."""

    def __init__(self, lines: list[dict]):
        self.pages: dict[Optional[int], str] = {}
        self.numbers: dict[Optional[int], set[str]] = {}
        self.cut: set[Optional[int]] = set()
        for ln in lines or []:
            page = int(ln["page"]) if ln.get("page") else None
            text = ln.get("text") or ""
            if text.endswith(CUT_MARK):
                self.cut.add(page)
                text = text[:-len(CUT_MARK)]
            self.pages[page] = self.pages.get(page, "") + squash(text)
            self.numbers.setdefault(page, set()).update(numbers(text))

    def check(self, quote: Optional[str], page: Optional[int]) -> tuple[Optional[str], Optional[int]]:
        """``(answer, page where it was found)``."""
        want = pieces(quote or "")
        if not want or not any(self.pages.values()):
            return None, None
        where = int(page) if page else None
        if where is None or None in self.pages:
            # a document without page numbers, or a cite without a page: anywhere will do
            whole = "\n".join(self.pages.values())
            if all(p in whole for p in want):
                return FOUND, where
            return (None, None) if self.cut else (NOT_FOUND, None)
        here = self.pages.get(where, "")
        if here and all(p in here for p in want):
            return FOUND, where
        for other in sorted(p for p in self.pages if p is not None and p != where):
            if all(p in self.pages[other] for p in want):
                return OTHER_PAGE, other
        # a passage may run over the page break
        joined = here + self.pages.get(where + 1, "")
        if here and all(p in joined for p in want):
            return FOUND, where
        if not here or self.cut or self._all_words(quote or "", where):
            return None, None
        return NOT_FOUND, None

    def _all_words(self, quote: str, page: int) -> bool:
        return (numbers(quote) <= self.numbers.get(page, set())
                and all(w in self.pages[page] for w in words(quote)))


__all__ = ["FOUND", "NOT_FOUND", "OTHER_PAGE", "PageIndex", "numbers", "pieces", "place", "places", "squash",
           "words"]
