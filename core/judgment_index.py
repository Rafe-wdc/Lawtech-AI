"""The High Court judgment index the agents read, and how to read an entry.

Since 2026-11-13 the agents read `judgements_v2`. It holds:
- everything from `judgements`, de-duplicated (ingest_source "judgements_v1");
- the 2025-26 Bombay High Court loads ("mirror_tar", "open_data",
  "portal_scrape"): 321,694 entries for 2025 and 116,442 for 2026, against
  25,115 and 2,640 in `judgements`;
- the same judgments with correct dates. `judgements` stores the day of the
  month as the year for about 5% of Bombay entries ("26 November 2010" as
  2026-11-10), which is why every "2026" entry there was an old judgment.
- Odisha spelled correctly ("odisha high court"; `judgements` has "odisa").

The two indexes name fields differently. In v2, the text is `full_text`
(was `page_content`), the case number is `case_no` (was `case_number`),
party names of the new Bombay entries are one string (not a list), and
every entry carries `pdf_links` / `s3_bucket` / `s3_key`. The helpers below
read either layout, so `JUDGMENTS_INDEX=judgements` switches back with no
code change.
"""
from __future__ import annotations

import os
import re
import threading
from urllib.parse import quote, unquote, urlparse

from core.logger import get_logger
from core.settings import ES_INDICES, S3_BUCKET

log = get_logger("JudgmentIndex")

INDEX = ES_INDICES["judgments"]
LEGACY = INDEX == "judgements"

# The field that holds the judgment's text, for queries and highlights.
TEXT_FIELD = "page_content" if LEGACY else "full_text"
CASE_NO_FIELD = "case_number" if LEGACY else "case_no"
ODISHA_COURT = "odisa high court" if LEGACY else "odisha high court"

# Fields an agent needs to show an entry and link its PDF (no text).
LINK_FIELDS = ["court_name", "source", "pdf_links", "s3_bucket", "s3_key"]


def text(src: dict) -> str:
    return src.get("full_text") or src.get("page_content") or ""


def case_number(src: dict) -> str:
    return str(src.get("case_no") or src.get("case_number") or "")


def names(value) -> list[str]:
    """Party names as a list: v2's new entries store one string."""
    if not value:
        return []
    if isinstance(value, str):
        return [value]
    return [str(v) for v in value if v]


def judges(src: dict) -> list[str]:
    return names(src.get("bench_judge_names") or src.get("judge_names") or src.get("judgment_by"))


_PUBLIC_BUCKETS: dict[str, bool] = {}


def _bucket_is_public(host: str, sample_url: str) -> bool:
    """One anonymous request per bucket, remembered for the process: can a
    reader open its files? The `lawttorney` bucket is public; `bhc-pdfs`
    (new Bombay PDFs) was private on 2026-11-13, so links into it would show
    "Access Denied". (Checking per file cost 81 requests, 13 s, for one list.)"""
    if host.split(".", 1)[0] == S3_BUCKET:
        return True
    if host not in _PUBLIC_BUCKETS:
        try:
            import urllib.request
            req = urllib.request.Request(sample_url, headers={"Range": "bytes=0-0"})
            with urllib.request.urlopen(req, timeout=5) as resp:
                _PUBLIC_BUCKETS[host] = resp.status in (200, 206)
        except Exception:
            _PUBLIC_BUCKETS[host] = False
    return _PUBLIC_BUCKETS[host]


# What S3 told an anonymous request for a file, remembered for the process.
_READABLE: dict[str, bool] = {}
_READABLE_MAX = 50_000
_SESSION = None
_SESSION_LOCK = threading.Lock()


def _http():
    """One shared HTTP session, so the checks reuse the connection to S3."""
    global _SESSION
    if _SESSION is None:
        with _SESSION_LOCK:
            if _SESSION is None:
                import requests
                _SESSION = requests.Session()
    return _SESSION


def _reader_can_open(url: str) -> bool:
    """Does an anonymous request for this file succeed, as a reader's would?

    The app's AWS account may not list the bucket, so S3 answers 403, not
    404, for a file that is not there, and `_s3_key_exists` counts a 403 as
    present (to keep links when credentials fail). Entries carried over from
    `judgements` have no `s3_bucket` and were never checked at all. In a
    2026-12-01 sample of 30 entries per court, 29 of 600 links shown that way
    answered 403 (Gauhati 17 of 30, MP 8 of 30).

    Asked of links into our bucket and into the Open Data copy of the
    Bombay PDFs (`_open_data_copy`). Only a 403 or 404 leaves the link out.
    A timeout or network error keeps it and is not remembered, so a passing
    S3 problem hides nothing for good."""
    known = _READABLE.get(url)
    if known is not None:
        return known
    try:
        status = _http().head(url, timeout=4, allow_redirects=True).status_code
    except Exception as e:  # noqa: BLE001
        log.debug("PDF link check failed, link kept", url=url[:160], error=str(e)[:120])
        return True
    readable = status not in (403, 404)
    if len(_READABLE) >= _READABLE_MAX:
        _READABLE.clear()
    _READABLE[url] = readable
    if not readable:
        log.info("PDF link left out: readers cannot open it", status=status, url=url[:160])
    return readable


# The Bombay High Court PDFs loaded in 2025-26 (ingest "mirror_tar" and
# "open_data", about 419,000 entries) point to `bhc-pdfs`, which neither
# readers nor the app's AWS account can open. The same files are public in
# the AWS Open Data dataset the loader reads (registry.opendata.aws/
# indian-high-court-judgments, CC-BY-4.0) under
# data/pdf/year=Y/court=27_1/bench=B/<file>. On 2026-12-01, 320 of 320
# sampled files and all 10 cases of a lawyers' test opened there. The 812
# "portal_scrape" entries are not in that dataset and keep no link.
_PRIVATE_BOMBAY_BUCKET = "bhc-pdfs"
_OPEN_DATA_BUCKET = "indian-high-court-judgments"
_OPEN_DATA_BOMBAY = f"https://{_OPEN_DATA_BUCKET}.s3.ap-south-1.amazonaws.com/data/pdf"
_BOMBAY_KEY = re.compile(r"^bombay/year=(\d{4})/bench=([^/]+)/([^/]+\.pdf)$", re.IGNORECASE)


def _bucket_of(url: str) -> str:
    return urlparse(url).netloc.split(".", 1)[0]


def _open_data_copy(url: str) -> str | None:
    """The public Open Data link for a Bombay PDF stored in `bhc-pdfs`, or None."""
    if _bucket_of(url) != _PRIVATE_BOMBAY_BUCKET:
        return None
    m = _BOMBAY_KEY.match(unquote(urlparse(url).path.lstrip("/")))
    if not m:
        return None
    year, bench, name = m.groups()
    return f"{_OPEN_DATA_BOMBAY}/year={year}/court=27_1/bench={quote(bench)}/{quote(name)}"


def pdf_url(src: dict, title: str = "", check_exists: bool = True) -> str | None:
    """A PDF link a reader can open, or None.

    v2 entries carry the link (`pdf_links`); a Bombay link into the private
    `bhc-pdfs` becomes its public Open Data copy, and other links into a
    bucket readers cannot open are left out. An old-index entry has no link
    field, so it is built from the file name as before. A link into our own
    bucket or the Open Data copy is kept only if a reader can open that file
    (`_reader_can_open`); `check_exists=False` skips that for bulk reads such
    as a judge's 20,000 judgments."""
    links = [ln.get("url") for ln in (src.get("pdf_links") or [])
             if isinstance(ln, dict) and ln.get("url")]
    if links:
        url = _open_data_copy(links[0]) or links[0]
        # One file missing from the Open Data copy must not mark the whole
        # dataset unreadable, so it is checked file by file, never per bucket.
        if (_bucket_of(url) != _OPEN_DATA_BUCKET
                and not _bucket_is_public(urlparse(url).netloc, url)):
            return None
    else:
        court, source = src.get("court_name"), src.get("source")
        if not (court and source):
            return None
        from tools.shared.storage_tools import generate_s3_link
        url = generate_s3_link.invoke({"court": str(court), "file_name": str(source),
                                       "title": title})
        if not url:
            return None
    checked_per_file = _bucket_of(url) in (S3_BUCKET, _OPEN_DATA_BUCKET)
    if check_exists and checked_per_file and not _reader_can_open(url):
        return None
    return url
