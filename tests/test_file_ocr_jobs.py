"""Reading the rest of a scanned upload after the answer (core/file_ocr_jobs.py).

The incident (14 Dec 2026, prod): 85 of a 1,035-page charge sheet were read
inside the upload's time. The answer now says the other 950 are still being
read, and the runner reads them afterwards. These tests cover:

  * the text: pages marked still-being-read are swapped for what the
    reader found (text, nothing for a blank sheet, could-not-be-read after
    the tries, not-read-in-time if the job had to give up);
  * the job store: one job per file, fenced writes, claims, a lease that
    runs out, a stop that gives the claim back, waiting for the file record;
  * the reader: slices saved as it goes; a runner that stops or dies is
    taken over by another WITHOUT reading any page twice; failed pages are
    retried, then reported; the file record and collection are swapped and
    the old collection deleted only when no answer on the thread is running;
  * the upload: late pages are queued and marked still-being-read only
    when a runner is there to read them;
  * cleanup keeps the uploads a job still needs; the runner runs the reader
    beside its runs and waits for it on stop.
"""
from __future__ import annotations

import asyncio
import os
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import pytest

_ROOT = Path(__file__).resolve().parent.parent
for _p in (str(_ROOT), str(_ROOT / "tests")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from core.file_ocr_jobs import (  # noqa: E402
    FileOcrJobs,
    FileOcrRunner,
    PageResult,
    apply_pages,
    mark_pending,
)
from core.page_status import (  # noqa: E402
    LATE_PAGE_NOTE,
    PENDING_PAGE_NOTE,
    UNREAD_PAGE_NOTE,
    scan_text,
)
from core.run_store import LeaseLost, RunStore  # noqa: E402


class Clock:
    def __init__(self):
        self.t = datetime(2026, 12, 14, 10, 0, tzinfo=timezone.utc)

    def __call__(self):
        return self.t

    def advance(self, s: float):
        self.t += timedelta(seconds=s)


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def jobs(tmp_path, clock):
    store = RunStore(sqlite_path=str(tmp_path / "runs.db"), now_fn=clock,
                     callback_enabled=lambda st: False)
    store.ensure_schema()
    j = FileOcrJobs(store)
    j.ensure_schema()
    return j


def _text(pages: int, marks: dict[int, str]) -> str:
    """1-based page numbers in `marks`."""
    return "\n\n".join(f"--- Page {n} ---\n{marks.get(n, f'read text {n}')}"
                       for n in range(1, pages + 1))


def _pdf(tmp_path, name="cs.pdf") -> str:
    p = tmp_path / name
    p.write_bytes(b"%PDF-1.4 stub")
    return str(p)


# ---------------------------------------------------------------------------
# The text
# ---------------------------------------------------------------------------

class TestText:

    def test_mark_pending_switches_only_the_queued_pages(self):
        t = _text(4, {2: LATE_PAGE_NOTE, 3: LATE_PAGE_NOTE, 4: UNREAD_PAGE_NOTE})
        out = mark_pending(t, [1])          # 0-based: page 2
        assert scan_text(out) == ([4], [3], [2])

    def test_apply_pages_uses_what_the_reader_found(self):
        t = _text(6, {n: PENDING_PAGE_NOTE for n in (2, 3, 4, 5, 6)})
        res = {1: PageResult("done", 1, "PAGE TWO TEXT"),
               2: PageResult("blank", 1),
               3: PageResult("failed", 3),
               4: PageResult("failed", 1)}       # still has tries left
        out = apply_pages(t, res, page_attempts=3, final=False)
        assert "--- Page 2 ---\nPAGE TWO TEXT" in out
        assert "--- Page 3 ---" not in out              # blank sheet left out
        assert f"--- Page 4 ---\n{UNREAD_PAGE_NOTE}" in out
        assert f"--- Page 5 ---\n{PENDING_PAGE_NOTE}" in out
        assert f"--- Page 6 ---\n{PENDING_PAGE_NOTE}" in out
        assert "\n\n\n" not in out
        final = apply_pages(t, res, page_attempts=3, final=True)
        assert scan_text(final) == ([4], [5, 6], [])

    def test_blank_first_page_leaves_no_leading_gap(self):
        t = _text(2, {1: PENDING_PAGE_NOTE})
        out = apply_pages(t, {0: PageResult("blank", 1)}, page_attempts=3, final=True)
        assert out == "--- Page 2 ---\nread text 2"

    def test_page_text_quoting_a_marker_is_left_alone(self):
        t = f"--- Page 1 ---\nThe clerk noted {PENDING_PAGE_NOTE} here.\n\n--- Page 2 ---\nok"
        assert apply_pages(t, {0: PageResult("done", 1, "X")}, page_attempts=3,
                           final=True) == t


# ---------------------------------------------------------------------------
# The job store
# ---------------------------------------------------------------------------

class TestStore:

    def test_one_job_per_file(self, jobs, tmp_path):
        a = jobs.enqueue(thread_id="t1", file_id="f1", file_name="cs.pdf",
                         pdf_path=_pdf(tmp_path), page_count=10, pages=[5, 6])
        b = jobs.enqueue(thread_id="t1", file_id="f1", file_name="cs.pdf",
                         pdf_path=_pdf(tmp_path), page_count=10, pages=[7])
        assert a == b and jobs.get(a).pages == [5, 6]
        assert jobs.open_thread_ids() == {"t1"}

    def test_writes_are_fenced_by_the_lease(self, jobs, tmp_path, clock):
        jid = jobs.enqueue(thread_id="t1", file_id="f1", file_name="cs.pdf",
                           pdf_path=_pdf(tmp_path), page_count=3, pages=[0, 1, 2])
        job = jobs.claim("w1", lease_s=60)
        assert job.job_id == jid and job.attempts == 1
        assert jobs.claim("w2", lease_s=60) is None          # held
        with pytest.raises(LeaseLost):
            jobs.save_pages(jid, "not-the-token", 60, [(0, "done", "x")])
        assert jobs.page_results(jid) == {}
        jobs.save_pages(jid, job.lease_token, 60, [(0, "done", "x"), (1, "failed", "")])
        jobs.save_pages(jid, job.lease_token, 60, [(1, "done", "y")])
        res = jobs.page_results(jid)
        assert res[0].text == "x" and res[1].status == "done" and res[1].attempts == 2

    def test_lease_that_ran_out_is_taken_over(self, jobs, tmp_path, clock):
        jobs.enqueue(thread_id="t1", file_id="f1", file_name="cs.pdf",
                     pdf_path=_pdf(tmp_path), page_count=3, pages=[0])
        first = jobs.claim("w1", lease_s=60)
        clock.advance(61)
        second = jobs.claim("w2", lease_s=60)
        assert second.job_id == first.job_id and second.attempts == 2
        with pytest.raises(LeaseLost):
            jobs.save_pages(first.job_id, first.lease_token, 60, [(0, "done", "x")])

    def test_requeue_gives_the_claim_back_and_can_wait(self, jobs, tmp_path, clock):
        jobs.enqueue(thread_id="t1", file_id="f1", file_name="cs.pdf",
                     pdf_path=_pdf(tmp_path), page_count=3, pages=[0])
        job = jobs.claim("w1", lease_s=60)
        assert jobs.requeue(job.job_id, job.lease_token, wait_s=10)
        assert jobs.claim("w1", lease_s=60) is None            # not before 10 s
        clock.advance(11)
        again = jobs.claim("w1", lease_s=60)
        assert again.attempts == 1

    def test_finished_jobs_release_the_thread(self, jobs, tmp_path):
        jobs.enqueue(thread_id="t1", file_id="f1", file_name="cs.pdf",
                     pdf_path=_pdf(tmp_path), page_count=3, pages=[0])
        job = jobs.claim("w1", lease_s=60)
        assert jobs.finish(job.job_id, job.lease_token, status="done", pages_read=1,
                           pages_failed=0, old_collection="old_c")
        assert jobs.open_thread_ids() == set()
        assert jobs.collections_to_delete() == [(job.job_id, "t1", "old_c")]
        jobs.collection_deleted(job.job_id)
        assert jobs.collections_to_delete() == []


# ---------------------------------------------------------------------------
# The reader
# ---------------------------------------------------------------------------

class FakeChatStore:
    def __init__(self, rows: dict[tuple[str, str], dict]):
        self.rows = rows
        self.replaced: list[tuple] = []

    async def load_thread_files(self, thread_id):
        return [dict(r, file_id=fid) for (tid, fid), r in self.rows.items() if tid == thread_id]

    async def replace_file_text(self, thread_id, file_id, text, coll, status):
        row = self.rows.get((thread_id, file_id))
        if row is None:
            return False
        row.update(extracted_text=text, chromadb_collection=coll, ocr_status=status)
        self.replaced.append((thread_id, file_id, coll, status))
        return True


class FakeReader:
    """Reads pages; records every page it was asked to read. `fail` pages
    raise every time; `fail_once` pages fail the first time only."""

    def __init__(self, fail=(), fail_once=(), blank=(), on_slice=None):
        self.calls: list[int] = []
        self.fail = set(fail)
        self.fail_once = set(fail_once)
        self.blank = set(blank)
        self.on_slice = on_slice

    def __call__(self, path, pages, name, failed, timed_out, concurrency):
        out = {}
        for p in pages:
            self.calls.append(p)
            if p in self.fail:
                failed.add(p)
                out[p] = ""
            elif p in self.fail_once:
                self.fail_once.discard(p)
                failed.add(p)
                out[p] = ""
            elif p in self.blank:
                out[p] = ""
            else:
                out[p] = f"OCR TEXT OF PAGE {p + 1}"
        if self.on_slice:
            self.on_slice(pages)
        return out


def _runner(jobs, chat, reader, *, stored=None, deleted=None, busy=lambda t: False,
            slice_pages=4, page_attempts=3, worker_id="w1"):
    stored = stored if stored is not None else []
    deleted = deleted if deleted is not None else []

    async def store_text(text, coll, name):
        stored.append((coll, text))

    return FileOcrRunner(
        jobs, worker_id=worker_id, concurrency=4, slice_pages=slice_pages,
        page_attempts=page_attempts, max_claims=6, lease_s=60, poll_s=0.01,
        reader=reader, store_text=store_text, delete_collection=deleted.append,
        chat_store=chat, thread_busy=busy,
    )


def _setup(jobs, tmp_path, pages=10, pending=range(3, 11)):
    """A 10-page file: pages 1-2 read in the upload, 3-10 queued."""
    text = _text(pages, {n: PENDING_PAGE_NOTE for n in pending})
    chat = FakeChatStore({("t1", "f1"): {"extracted_text": text,
                                         "chromadb_collection": "inline_t1_f1",
                                         "filename": "cs.pdf"}})
    jid = jobs.enqueue(thread_id="t1", file_id="f1", file_name="cs.pdf",
                       pdf_path=_pdf(tmp_path), page_count=pages,
                       pages=[n - 1 for n in pending])
    return jid, chat


class TestReader:

    def test_reads_every_page_once_and_swaps_the_text(self, jobs, tmp_path):
        jid, chat = _setup(jobs, tmp_path)
        reader = FakeReader(blank=[4])            # page 5 is a blank sheet
        stored: list = []
        r = _runner(jobs, chat, reader, stored=stored)
        out = asyncio.run(r.run_job(jobs.claim("w1", 60), asyncio.Event()))
        assert out.status == "done" and out.pages_read == 7
        assert sorted(reader.calls) == list(range(2, 10))
        text = chat.rows[("t1", "f1")]["extracted_text"]
        assert scan_text(text) == ([], [], [])
        assert "--- Page 3 ---\nOCR TEXT OF PAGE 3" in text
        assert "--- Page 5 ---" not in text
        assert text.startswith("--- Page 1 ---\nread text 1")
        new_coll = chat.rows[("t1", "f1")]["chromadb_collection"]
        assert new_coll.startswith("inline_t1_f1_r") and stored[0] == (new_coll, text)
        assert chat.rows[("t1", "f1")]["ocr_status"] == "complete"
        job = jobs.get(jid)
        assert job.status == "done" and job.old_collection == "inline_t1_f1"

    def test_restart_mid_job_reads_no_page_twice(self, jobs, tmp_path):
        """Runner A reads one slice and is asked to stop; runner B finishes.
        Every page is read exactly once across both."""
        jid, chat = _setup(jobs, tmp_path)
        stop = asyncio.Event()
        reader = FakeReader(on_slice=lambda pages: stop.set())
        a = _runner(jobs, chat, reader, worker_id="A")
        out_a = asyncio.run(a.run_job(jobs.claim("A", 60), stop))
        assert out_a.status == "requeued"
        assert len(reader.calls) == 4
        assert jobs.get(jid).status == "queued" and jobs.get(jid).attempts == 0

        reader.on_slice = None
        b = _runner(jobs, chat, reader, worker_id="B")
        out_b = asyncio.run(b.run_job(jobs.claim("B", 60), asyncio.Event()))
        assert out_b.status == "done"
        assert sorted(reader.calls) == list(range(2, 10))       # no page twice
        assert scan_text(chat.rows[("t1", "f1")]["extracted_text"]) == ([], [], [])

    def test_runner_that_died_is_taken_over_without_rereading(self, jobs, tmp_path, clock):
        """Runner A saves one slice and dies (no requeue, lease left to run
        out). Runner B claims after the lease and reads only the rest."""
        jid, chat = _setup(jobs, tmp_path)
        reader = FakeReader()
        a_job = jobs.claim("A", 60)
        # first slice saved by hand, as runner A would, then A dies
        res = reader(a_job.pdf_path, a_job.pages[:4], "cs.pdf", set(), set(), 4)
        jobs.save_pages(jid, a_job.lease_token, 60,
                        [(p, "done", t) for p, t in res.items()])
        assert jobs.claim("B", 60) is None            # A's lease still holds
        clock.advance(61)
        b = _runner(jobs, chat, reader, worker_id="B")
        out = asyncio.run(b.run_job(jobs.claim("B", 60), asyncio.Event()))
        assert out.status == "done"
        assert sorted(reader.calls) == list(range(2, 10))
        assert jobs.get(jid).attempts == 2

    def test_failed_page_is_retried_then_reported(self, jobs, tmp_path):
        jid, chat = _setup(jobs, tmp_path)
        reader = FakeReader(fail=[2], fail_once=[3])
        r = _runner(jobs, chat, reader)
        out = asyncio.run(r.run_job(jobs.claim("w1", 60), asyncio.Event()))
        assert out.status == "done"
        assert reader.calls.count(2) == 3 and reader.calls.count(3) == 2
        text = chat.rows[("t1", "f1")]["extracted_text"]
        assert scan_text(text) == ([3], [], [])
        assert "--- Page 4 ---\nOCR TEXT OF PAGE 4" in text

    def test_waits_for_the_upload_to_save_the_file_record(self, jobs, tmp_path, clock):
        jid, _ = _setup(jobs, tmp_path)
        chat = FakeChatStore({})                      # record not saved yet
        reader = FakeReader()
        r = _runner(jobs, chat, reader)
        out = asyncio.run(r.run_job(jobs.claim("w1", 60), asyncio.Event()))
        assert out.status == "waiting"
        assert jobs.get(jid).status == "queued"
        assert jobs.claim("w1", 60) is None
        clock.advance(11)
        chat.rows[("t1", "f1")] = {"extracted_text": _text(10, {n: PENDING_PAGE_NOTE
                                                                for n in range(3, 11)}),
                                   "chromadb_collection": "", "filename": "cs.pdf"}
        out = asyncio.run(r.run_job(jobs.claim("w1", 60), asyncio.Event()))
        assert out.status == "done"
        assert sorted(reader.calls) == list(range(2, 10))      # pages kept, not re-read
        assert jobs.get(jid).old_collection == ""             # nothing to delete

    def test_missing_pdf_finishes_with_pages_marked_not_read_in_time(self, jobs, tmp_path):
        jid, chat = _setup(jobs, tmp_path)
        os.remove(jobs.get(jid).pdf_path)
        r = _runner(jobs, chat, FakeReader())
        out = asyncio.run(r.run_job(jobs.claim("w1", 60), asyncio.Event()))
        assert out.status == "failed"
        text = chat.rows[("t1", "f1")]["extracted_text"]
        assert scan_text(text) == ([], list(range(3, 11)), [])

    def test_old_collection_waits_until_the_thread_is_idle(self, jobs, tmp_path):
        jid, chat = _setup(jobs, tmp_path)
        busy = {"t1": True}
        deleted: list = []
        r = _runner(jobs, chat, FakeReader(), deleted=deleted, busy=lambda t: busy.get(t, False))
        asyncio.run(r.run_job(jobs.claim("w1", 60), asyncio.Event()))
        asyncio.run(r._delete_replaced_collections())
        assert deleted == []
        busy["t1"] = False
        asyncio.run(r._delete_replaced_collections())
        assert deleted == ["inline_t1_f1"]
        assert jobs.collections_to_delete() == []

    def test_run_loop_stops_on_the_event(self, jobs, tmp_path):
        jid, chat = _setup(jobs, tmp_path)
        reader = FakeReader()
        r = _runner(jobs, chat, reader)

        async def main():
            stop = asyncio.Event()
            task = asyncio.create_task(r.run(stop))
            for _ in range(500):
                if jobs.get(jid).status == "done":
                    break
                await asyncio.sleep(0.01)
            stop.set()
            await asyncio.wait_for(task, 5)

        asyncio.run(main())
        assert jobs.get(jid).status == "done"


# ---------------------------------------------------------------------------
# The upload hands its late pages over
# ---------------------------------------------------------------------------

class TestQueueFromUpload:

    def _pf(self, tmp_path):
        from core.file_processor import ProcessedFile
        pf = ProcessedFile(original_name="cs.pdf", file_type="pdf",
                           mime_type="application/pdf", size_bytes=10,
                           file_id="f1abcdef", page_count=4,
                           local_path=_pdf(tmp_path))
        pf.ocr_path = pf.local_path
        pf.pages_late = [3, 4]
        return pf

    def test_late_pages_are_queued_and_marked(self, jobs, tmp_path):
        from core import file_processor as fp
        pf = self._pf(tmp_path)
        text = _text(4, {3: LATE_PAGE_NOTE, 4: LATE_PAGE_NOTE})
        with patch("core.file_ocr_jobs.get_file_ocr_jobs", lambda: jobs), \
             patch("core.file_ocr_jobs.jobs_enabled", lambda: True), \
             patch("core.file_ocr_jobs.runner_alive", lambda store: True):
            out = fp._queue_late_pages(pf, "t1", text)
        assert scan_text(out) == ([], [], [3, 4])
        assert pf.pages_pending == [3, 4] and pf.pages_late == []
        assert pf.ocr_status == fp.OCR_STATUS_PENDING
        job = jobs.get_for_file("t1", "f1abcdef")
        assert job.pages == [2, 3] and job.pdf_path == os.path.abspath(pf.ocr_path)

    def test_no_runner_means_send_again(self, jobs, tmp_path):
        from core import file_processor as fp
        pf = self._pf(tmp_path)
        text = _text(4, {3: LATE_PAGE_NOTE, 4: LATE_PAGE_NOTE})
        with patch("core.file_ocr_jobs.get_file_ocr_jobs", lambda: jobs), \
             patch("core.file_ocr_jobs.jobs_enabled", lambda: True), \
             patch("core.file_ocr_jobs.runner_alive", lambda store: False):
            out = fp._queue_late_pages(pf, "t1", text)
        assert out == text and pf.pages_late == [3, 4] and pf.pages_pending == []
        assert jobs.get_for_file("t1", "f1abcdef") is None

    def test_jobs_off_changes_nothing(self, tmp_path):
        from core import file_processor as fp
        pf = self._pf(tmp_path)
        text = _text(4, {3: LATE_PAGE_NOTE, 4: LATE_PAGE_NOTE})
        with patch("core.file_ocr_jobs.jobs_enabled", lambda: False):
            assert fp._queue_late_pages(pf, "t1", text) == text
        assert pf.pages_late == [3, 4]

    def test_whole_scan_upload_queues_and_still_stores_the_file(self, jobs, tmp_path):
        """Nothing read in time on a fully scanned file: the pages are
        queued, the warning says they are being read, and the marked text is
        still stored so a follow-up question finds the file."""
        from core import file_processor as fp
        from test_pdf_fully_scanned_pages import _run
        from test_pdf_junk_ocr_layer import _make_scanner_pdf, _stages
        with tempfile.TemporaryDirectory() as tmp:
            p = os.path.join(tmp, "bundle.pdf")
            _make_scanner_pdf(p, None, pages=3)
            with patch("core.file_ocr_jobs.get_file_ocr_jobs", lambda: jobs), \
                 patch("core.file_ocr_jobs.jobs_enabled", lambda: True), \
                 patch("core.file_ocr_jobs.runner_alive", lambda store: True):
                events, stored, _, fc = _run(p, {}, late={0, 1, 2}, time_budget_s=240.0)
        assert len(stored) == 1 and stored[0].count(PENDING_PAGE_NOTE) == 3
        warn = [e for e in events if e.get("stage") == "partial_read_warning"]
        assert warn and warn[0]["pages_pending"] == [1, 2, 3]
        assert "still being read" in warn[0]["message"]
        assert "ocr_failed" not in _stages(events)
        entry = fc.to_dict()["extracted_texts"][0]
        assert entry["pages_pending"] == [1, 2, 3] and entry["pages_late"] == []
        assert fc.files[0].ocr_status == fp.OCR_STATUS_PENDING


# ---------------------------------------------------------------------------
# Cleanup and the runner
# ---------------------------------------------------------------------------

class TestCleanupAndRunner:

    def test_uploads_of_a_thread_being_read_are_kept(self, tmp_path):
        from core import file_gc
        root = tmp_path / "uploads"
        for t in ("busy", "idle"):
            d = root / t
            d.mkdir(parents=True)
            (d / "f.pdf").write_bytes(b"x")
            old = 1_000_000_000
            os.utime(d, (old, old))
        with patch.object(file_gc, "UPLOADS_ROOT", str(root)), \
             patch.object(file_gc, "_threads_with_pages_being_read", lambda: {"busy"}):
            file_gc.sweep_uploads(ttl_days=7)
        assert (root / "busy").exists() and not (root / "idle").exists()

    def test_unknown_job_state_deletes_nothing(self, tmp_path):
        from core import file_gc
        root = tmp_path / "uploads"
        d = root / "t"
        d.mkdir(parents=True)
        os.utime(d, (1_000_000_000, 1_000_000_000))
        with patch.object(file_gc, "UPLOADS_ROOT", str(root)), \
             patch.object(file_gc, "_threads_with_pages_being_read", lambda: None):
            file_gc.sweep_uploads(ttl_days=7)
        assert d.exists()

    def test_runner_runs_side_work_and_waits_for_it_on_stop(self, tmp_path):
        from workers.run_worker import RunWorker
        store = RunStore(sqlite_path=str(tmp_path / "runs.db"),
                         callback_enabled=lambda st: False)
        store.ensure_schema()
        seen: list[str] = []

        async def side(stopping: asyncio.Event):
            seen.append("started")
            await stopping.wait()
            await asyncio.sleep(0.05)          # finishing a slice
            seen.append("finished slice")

        async def never(claim):
            if False:
                yield {}

        async def main():
            w = RunWorker(store, never, concurrency=1, lease_s=5, poll_s=0.02,
                          sweep_every_s=10, liveness_every_s=10, drain_timeout_s=1,
                          side_loops=[side])
            task = asyncio.create_task(w.run_forever())
            await asyncio.sleep(0.1)
            w.request_stop()
            await asyncio.wait_for(task, 5)

        asyncio.run(main())
        assert seen == ["started", "finished slice"]
