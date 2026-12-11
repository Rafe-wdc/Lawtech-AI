"""Records of the High Court index that are not a usable judgment.

The judge pipeline skips them until the index is cleaned (see the
judgements_v2 data-issues note of 4 Dec 2026). Three kinds, each with a
reason code:

- "empty_text": no text, or under 50 characters after trimming. 103,603
  Bombay records of the 2025-26 load have a PDF in S3 whose text was never
  extracted.
- "error_page": a web server's error page stored as the judgment ("Not
  Found ... was not found on this server", "Access Denied"). Only a short
  record counts: a judgment can quote the words "Access Denied".
- "other_high_court": a record filed under a court whose text, in its
  first 3,000 characters, names another High Court in a heading and never
  names the court's own seat or benches. About 11,300 Telangana and Andhra
  Pradesh orders are filed as Bombay. Only courts listed in COURT_PLACES
  are checked (Bombay so far). Place names are also looked for with the
  spaces taken out, because OCR prints "BO M BA Y".

Nothing here reads the network: callers pass the text (or its first 3,000
characters and its trimmed length) and the court name as the index stores it.
"""

from __future__ import annotations

import re

EMPTY_TEXT_CHARS = 50
HEAD_CHARS = 3000
ERROR_PAGE_MAX_CHARS = 1000      # error pages are a few lines; judgments are longer

EMPTY_TEXT = "empty_text"
ERROR_PAGE = "error_page"
OTHER_HIGH_COURT = "other_high_court"
REASONS = (EMPTY_TEXT, ERROR_PAGE, OTHER_HIGH_COURT)

# A court's seat and benches. A record of the court that names none of them
# in its first 3,000 characters, but names another High Court there, is
# another court's order.
COURT_PLACES: dict[str, tuple[str, ...]] = {
    "bombay high court": ("BOMBAY", "NAGPUR", "AURANGABAD", "GOA", "PANAJI", "KOLHAPUR"),
}

_ERROR_PAGE_RE = re.compile(
    r"was\s+not\s+found\s+on\s+this\s+server|^\s*Not\s+Found\b|^\s*(?:<[^>]*>\s*)*Access\s*Denied\b"
    r"|<Code>\s*AccessDenied\s*</Code>", re.I)
_OTHER_HC_RE = re.compile(
    r"HIGH\s+COURT\s+(?:OF\s+JUDICATURE\s+)?(?:OF|FOR|AT)\s+(?:THE\s+STATE\s+OF\s+)?(?:JUDICATURE\s+(?:AT|OF)\s+)?"
    r"(TELANGANA|ANDHRA\s+PRADESH|MADRAS|KARNATAKA|KERALA|DELHI|GUJARAT|MADHYA\s+PRADESH|ALLAHABAD|CALCUTTA|PATNA|"
    r"ORISSA|ODISHA|PUNJAB|RAJASTHAN|JHARKHAND|CHHATTISGARH|UTTARAKHAND|HIMACHAL|SIKKIM|MANIPUR|MEGHALAYA|TRIPURA|"
    r"GAUHATI|JAMMU|HYDERABAD)"
    r"|(GAUHATI|CALCUTTA|MADRAS|ALLAHABAD|PATNA|KERALA|DELHI)\s+HIGH\s+COURT", re.I)


def _names_place(head: str, places: tuple[str, ...]) -> bool:
    upper = head.upper()
    squeezed = re.sub(r"\s+", "", upper)
    return any(re.search(r"\b" + p + r"\b", upper) or p in squeezed for p in places)


def record_problem(head: str | None, trimmed_len: int | None, court: str | None) -> str | None:
    """Reason code if the record is not a usable judgment, else None.

    head: the text's first HEAD_CHARS characters (more is fine);
    trimmed_len: the length of the whole text after trimming;
    court: court_name as the index stores it (any case)."""
    head = head or ""
    n = trimmed_len if trimmed_len is not None else len(head.strip())
    if n < EMPTY_TEXT_CHARS:
        return EMPTY_TEXT
    if n <= ERROR_PAGE_MAX_CHARS and _ERROR_PAGE_RE.search(head[:600]):
        return ERROR_PAGE
    places = COURT_PLACES.get((court or "").strip().lower())
    if places:
        window = re.sub(r"\s+", " ", head[:HEAD_CHARS])
        if _OTHER_HC_RE.search(window) and not _names_place(head[:HEAD_CHARS], places):
            return OTHER_HIGH_COURT
    return None


def text_problem(text: str | None, court: str | None) -> str | None:
    """record_problem for a record whose whole text is at hand."""
    text = text or ""
    return record_problem(text[:HEAD_CHARS], len(text.strip()), court)


def head_script(text_field: str) -> dict:
    """OpenSearch script field returning [first HEAD_CHARS characters, trimmed
    length] of the text, so records can be checked without fetching it all."""
    return {"script": {"lang": "painless", "params": {"f": text_field, "n": HEAD_CHARS},
                       "source": "def t = params['_source'][params.f]; if (t == null) { return ['', 0]; } "
                                 "return [t.substring(0, (int)Math.min(params.n, t.length())), t.trim().length()];"}}
