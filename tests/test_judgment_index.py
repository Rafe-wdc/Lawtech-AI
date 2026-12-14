"""Reading a High Court index entry in either layout (core/judgment_index.py)."""
from __future__ import annotations

import pytest

from core import judgment_index as jx


def test_the_agents_read_judgements_v2_by_default():
    assert jx.INDEX == "judgements_v2" and not jx.LEGACY
    assert jx.TEXT_FIELD == "full_text" and jx.CASE_NO_FIELD == "case_no"
    assert jx.ODISHA_COURT == "odisha high court"


def test_fields_are_read_from_either_layout():
    v2 = {"full_text": "order", "case_no": "BA/3072/2026", "petitioner_names": "GANESH KATHEWADE",
          "bench_judge_names": ["MILIND N. JADHAV"]}
    old = {"page_content": "order", "case_number": "39182008", "petitioner_names": ["SREEMATHY"],
           "judge_names": ["A", "B"]}
    assert jx.text(v2) == jx.text(old) == "order"
    assert jx.case_number(v2) == "BA/3072/2026" and jx.case_number(old) == "39182008"
    assert jx.names(v2["petitioner_names"]) == ["GANESH KATHEWADE"]     # one string in v2's new entries
    assert jx.names(old["petitioner_names"]) == ["SREEMATHY"]
    assert jx.names(None) == [] and jx.judges(old) == ["A", "B"]


class _S3:
    """Stands in for the HTTP session: answers each HEAD with a status, or raises."""

    def __init__(self, status=200, error=None):
        self.status, self.error, self.asked = status, error, []

    def head(self, url, timeout, allow_redirects):
        self.asked.append(url)
        if self.error:
            raise self.error

        class _Resp:
            status_code = self.status
        return _Resp()


@pytest.fixture
def s3(monkeypatch):
    """Answer the reader check from a fake S3, with nothing remembered between tests."""
    monkeypatch.setattr(jx, "_READABLE", {})

    def use(status=200, error=None):
        fake = _S3(status, error)
        monkeypatch.setattr(jx, "_http", lambda: fake)
        return fake
    return use


_OURS = "https://lawttorney.s3.ap-south-1.amazonaws.com/gauhati%20high%20court/x.pdf"


def test_a_link_into_the_public_bucket_is_kept(s3):
    s3(200)
    url = "https://lawttorney.s3.ap-south-1.amazonaws.com/kerala%20high%20court/x.pdf"
    src = {"pdf_links": [{"url": url}], "s3_bucket": "lawttorney", "s3_key": "kerala high court/x.pdf"}
    assert jx.pdf_url(src) == url


@pytest.mark.parametrize("status", [403, 404])
def test_a_file_readers_cannot_open_gets_no_link(s3, status):
    # S3 answers 403 for a missing file when the asker may not list the bucket.
    s3(status)
    src = {"pdf_links": [{"url": _OURS}], "s3_bucket": "lawttorney", "s3_key": "gauhati high court/x.pdf"}
    assert jx.pdf_url(src) is None


def test_an_entry_from_the_old_index_is_checked_too(s3):
    # Entries carried over from `judgements` have pdf_links but no s3_bucket / s3_key;
    # they used to skip the check, so a missing file still got a link.
    fake = s3(403)
    assert jx.pdf_url({"pdf_links": [{"url": _OURS}]}) is None
    assert fake.asked == [_OURS]


def test_a_check_that_fails_keeps_the_link_and_is_asked_again(s3):
    fake = s3(error=TimeoutError("slow"))
    src = {"pdf_links": [{"url": _OURS}]}
    assert jx.pdf_url(src) == _OURS
    assert jx.pdf_url(src) == _OURS
    assert fake.asked == [_OURS, _OURS]     # a failed check is not remembered


def test_each_link_is_checked_once(s3):
    fake = s3(403)
    src = {"pdf_links": [{"url": _OURS}]}
    assert jx.pdf_url(src) is None and jx.pdf_url(src) is None
    assert fake.asked == [_OURS]


def test_bulk_reads_and_other_public_buckets_are_not_checked_per_file(monkeypatch, s3):
    fake = s3(403)
    assert jx.pdf_url({"pdf_links": [{"url": _OURS}]}, check_exists=False) == _OURS
    monkeypatch.setattr(jx, "_bucket_is_public", lambda host, url: True)   # checked per bucket instead
    other = "https://other.s3.ap-south-1.amazonaws.com/1.pdf"
    assert jx.pdf_url({"pdf_links": [{"url": other}]}) == other
    assert fake.asked == []


def test_a_link_readers_cannot_open_is_left_out(monkeypatch):
    monkeypatch.setattr(jx, "_bucket_is_public", lambda host, url: False)
    src = {"pdf_links": [{"url": "https://bhc-pdfs.s3.ap-south-1.amazonaws.com/bombay/x.pdf"}],
           "s3_bucket": "bhc-pdfs", "s3_key": "bombay/x.pdf"}
    assert jx.pdf_url(src) is None


def test_an_old_index_entry_builds_its_link_from_the_file_name(monkeypatch, s3):
    calls = []

    class _Link:
        @staticmethod
        def invoke(args):
            calls.append(args)
            name = args["file_name"].rsplit("\\", 1)[-1]
            return f"https://lawttorney.s3.ap-south-1.amazonaws.com/bombay%20high%20court/{name}"
    monkeypatch.setattr("tools.shared.storage_tools.generate_s3_link", _Link)
    s3(200)
    url = jx.pdf_url({"court_name": "bombay high court", "source": "Bombay 1-2\\f.pdf"}, "A vs B")
    assert url.endswith("f.pdf")
    assert calls[0] == {"court": "bombay high court", "file_name": "Bombay 1-2\\f.pdf", "title": "A vs B"}
    s3(403)     # the built link gets the same reader check
    assert jx.pdf_url({"court_name": "bombay high court", "source": "Bombay 1-2\\g.pdf"}, "A vs B") is None


@pytest.mark.parametrize("court", ["Odisha High Court", "orissa high court", "odisa high court"])
def test_every_odisha_spelling_filters_on_the_index_label(court):
    from agents.judgment import _normalize_court_filter
    assert _normalize_court_filter(court) == ("odisha high court", False)


@pytest.mark.parametrize("court", ["Madras High Court", "jharkhand high court",
                                   "Himachal Pradesh High Court", "patna high court"])
def test_courts_loaded_from_the_scrape_are_searched_not_sent_to_the_web(court):
    """judgements_v2 holds these courts since the 2026-11-19 scrape load;
    before, every question on them skipped the index and went to the web."""
    from agents.judgment import _normalize_court_filter
    assert _normalize_court_filter(court) == (court.lower(), False)


@pytest.mark.parametrize("court", ["allahabad high court", "karnataka high court",
                                   "punjab and haryana high court"])
def test_courts_still_missing_from_the_index_go_to_the_web(court):
    from agents.judgment import _normalize_court_filter
    assert _normalize_court_filter(court) == (None, True)


_PRIVATE = "https://bhc-pdfs.s3.ap-south-1.amazonaws.com/bombay/year=2026/bench=newos/orders_2026_261000003782026_1.pdf"
_PUBLIC = ("https://indian-high-court-judgments.s3.ap-south-1.amazonaws.com/data/pdf/"
           "year=2026/court=27_1/bench=newos/orders_2026_261000003782026_1.pdf")


def test_a_private_bombay_pdf_is_linked_from_its_open_data_copy(s3):
    # 2026-12-01 lawyers' test: Bombay 2026 answers carried no PDF links, because
    # the PDFs sit in `bhc-pdfs`, which readers cannot open.
    fake = s3(200)
    src = {"pdf_links": [{"url": _PRIVATE}], "s3_bucket": "bhc-pdfs",
           "s3_key": "bombay/year=2026/bench=newos/orders_2026_261000003782026_1.pdf"}
    assert jx.pdf_url(src) == _PUBLIC
    assert fake.asked == [_PUBLIC]          # the copy itself is checked, file by file


def test_a_bombay_pdf_missing_from_open_data_gets_no_link(s3):
    # Our own portal scrape (812 entries) is not in the Open Data dataset.
    s3(404)
    src = {"pdf_links": [{"url": _PRIVATE.replace("bench=newos", "bench=hcaurdb")}], "s3_bucket": "bhc-pdfs"}
    assert jx.pdf_url(src) is None


def test_one_missing_open_data_file_does_not_hide_the_others(monkeypatch, s3):
    # Never judged per bucket: a bucket-level "not public" would hide every Bombay link.
    monkeypatch.setattr(jx, "_bucket_is_public", lambda host, url: (_ for _ in ()).throw(AssertionError(host)))
    s3(200)
    assert jx.pdf_url({"pdf_links": [{"url": _PRIVATE}]}) == _PUBLIC


def test_bulk_reads_get_the_open_data_copy_unchecked(s3):
    fake = s3(404)
    assert jx.pdf_url({"pdf_links": [{"url": _PRIVATE}]}, check_exists=False) == _PUBLIC
    assert fake.asked == []


@pytest.mark.parametrize("url", [
    "https://bhc-pdfs.s3.ap-south-1.amazonaws.com/other/x.pdf",        # not the Bombay layout
    "https://lawttorney.s3.ap-south-1.amazonaws.com/bombay/year=2026/bench=newos/x.pdf",
])
def test_only_bombay_files_in_the_private_bucket_are_mapped(url):
    assert jx._open_data_copy(url) is None
