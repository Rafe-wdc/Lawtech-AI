"""Did a judge sit on the bench of a High Court judgment? Read from the text.

The High Court index's judge-names field also lists judges who are only
mentioned (a ruling cited, an earlier interim order), so who sat has to be
read from the judgment itself: the CORAM / PRESENT / BEFORE line near the
top, and in a few layouts the signature at the end.
"""

from __future__ import annotations

import re

from core.judge_registry import Judge, normalize_name

# Bombay texts repeat bold headings three times ("CORAMCORAMCORAM : ABHAY S. OKA, J.").
_CORAM_RE = re.compile(r"\b(?:CORAM)+\b\s*:?", re.I)
_BEFORE_RE = re.compile(r"\b(?:PRESENT|BEFORE)+\b\s*:?", re.I)
# where the bench line ends: "Date :", "DATED", "ORAL ORDER", "MONDAY, THE 3RD DAY", "1. Heard"
_BENCH_END_RE = re.compile(
    r"\b(?:DATED?|ORAL|JUDGE?MENT|ORDER|MONDAY|TUESDAY|WEDNESDAY|THURSDAY|FRIDAY|SATURDAY|SUNDAY)+\b"
    r"|(?<![\w.])\d{1,2}\s*\.\s", re.I)
BENCH_LINE_CHARS = 300


def _bench_line_match(head: str) -> tuple[str, bool]:
    """(bench line, whether an end word closed it before BENCH_LINE_CHARS)."""
    m = _CORAM_RE.search(head) or _BEFORE_RE.search(head)
    if not m:
        return "", False
    line = head[m.end(): m.end() + BENCH_LINE_CHARS]
    end = _BENCH_END_RE.search(line, 5)
    return (line[: end.start()], True) if end else (line, False)


def bench_line(head: str) -> str:
    """The text of the first bench line (CORAM, else PRESENT/BEFORE), or ''."""
    return _bench_line_match(head)[0]


def judge_surnames(judge: Judge) -> set[str]:
    """Last names of the judge's name and aliases, as the bench check matches them."""
    out = set()
    for toks in judge.name_tokens():
        if toks and len(toks[-1]) >= 3:
            out.add(toks[-1])
    return out


# Bench line ends with "and" / "&": the second judge was cut off.
_CUT_LIST_RE = re.compile(r"(?:\band\b|&)\s*[,.]?\s*$", re.I)
# A page header inside the bench line (Gujarat: "... J.R.VORA CR.A/444/2005 2/34").
_PAGE_HEADER_RE = re.compile(r"\b[A-Z]{1,2}/[A-Z][A-Z.]*/\d+/\d{4}\b|\b[A-Z][A-Z.]{1,10}/\d+/\d{4}\b"
                             r"|(?<![\d/])\d{1,3}/\d{1,3}(?![\d/])|\bPage\s+\d+\b", re.I)
# A bench line that names judges ("JUSTICE X", "X, J."), not prose found after "before".
_NAMES_A_JUDGE_RE = re.compile(r"JUSTICE|,\s*(?:A\.?\s*)?(?:C\.?\s*)?J{1,2}\b", re.I)
# "THE CHIEF JUSTICE" with no name after it (Orissa headers).
_UNNAMED_CJ_RE = re.compile(r"CHIEF\s+JUSTICE\s*(?:$|JUSTICE\b|AND\b|&|HON)", re.I)
# Another judgment's heading appended after the signature ("KURIAN JOSEPH & X, JJ. ... JUDGMENT").
_OTHER_HEADING_AFTER_RE = re.compile(r"\bJJ\b\.?.{0,60}\b(?:JUDGMENT|ORDER)\b")
SIGNATURE_CHARS = 1500


def _signed_by(tail: str, names: set[str]) -> bool:
    """A surname in the signature area, not only in the heading of another
    judgment that a PDF carries after the signature (Kerala bundles)."""
    flat = re.sub(r"\s+", " ", tail or "")
    for sn in names:
        for m in re.finditer(r"\b" + re.escape(sn) + r"\b", flat, re.I):
            if not _OTHER_HEADING_AFTER_RE.search(flat[m.end(): m.end() + 120]):
                return True
    return False


def sat_on_bench(text: str, judge: Judge) -> bool:
    """The judge's name on the bench line near the top, or in the signature
    at the end.

    The bench line is the first CORAM line, else the first PRESENT/BEFORE
    line: later ones are usually quoted rulings ("this Court (Coram: J.B.
    Pardiwala, J.) held ..."). The signature counts only when the bench line
    can't settle it: there is none; it says "THE CHIEF JUSTICE" without a
    name (Orissa); or a page header cut a division bench's line short
    (Gujarat). A bench line that names other judges otherwise wins: a name
    near the end is then a citation, or a page of another judgment that the
    PDF carries after the signature (Kerala)."""
    if not text:
        return False
    names = judge_surnames(judge)
    if not names:
        return True
    line, closed = _bench_line_match(text[:8000])
    if set(normalize_name(line).split()) & names:
        return True
    if not _signed_by(text[-SIGNATURE_CHARS:], names):
        return False
    if not _NAMES_A_JUDGE_RE.search(line):
        return True          # no bench line, or prose after the word "before"
    if _UNNAMED_CJ_RE.search(line):
        return True
    return bool(_CUT_LIST_RE.search(line) or _PAGE_HEADER_RE.search(line) or not closed)

