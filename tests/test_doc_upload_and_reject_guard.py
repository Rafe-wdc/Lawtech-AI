"""Legacy .doc acceptance + the "all attachments unusable" stop-and-warn guard.

Covers the two halves of the attachment fix (prod run 73ae700e, 2026-12-02 —
a .doc attachment was rejected at the gate and a blank placeholder complaint
was drafted from nothing anyway):

  Fix A  — .doc is now accepted (validate_upload) and converted to .docx with
           LibreOffice in process_files; a conversion failure is marked
           unreadable rather than silently dropped.
  Fix B  — when every attachment this turn is unusable (all rejected at the
           gate OR all failed to process), _chat_request_events emits a clear
           message and stops WITHOUT running the agent graph.

The guard lives in the shared inline+runner path (gateway._chat_request_events)
so inline and background answers behave identically.
"""
import asyncio
import json

from core import gateway
from core.file_processor import (
    FileContext,
    ProcessedFile,
    _convert_doc_to_docx_sync,
    validate_upload,
)


# ---------------------------------------------------------------- Fix A units

def test_validate_upload_accepts_doc():
    # .doc is now allowed (it is converted to .docx downstream).
    assert validate_upload("Police Complaint.doc", 50_000) is None


def test_validate_upload_still_rejects_unsupported():
    msg = validate_upload("payload.exe", 1_000) or ""
    assert "Unsupported file type" in msg


def test_convert_doc_returns_none_without_libreoffice(monkeypatch):
    # No soffice on PATH -> graceful None (caller treats the file as unreadable).
    monkeypatch.setattr("core.file_processor.shutil.which", lambda _name: None)
    assert _convert_doc_to_docx_sync("/tmp/whatever.doc", "/tmp") is None


# ---------------------------------------------------------------- Fix B units

def test_attachment_failure_message_lists_and_dedupes():
    msg = gateway._attachment_failure_message(
        [{"name": "a.doc", "reason": "R1"}, {"name": "a.doc", "reason": "R1"}],
        [{"name": "b.xyz", "reason": "R2"}],
    )
    assert msg.count("a.doc") == 1          # de-duplicated
    assert "b.xyz" in msg and "R2" in msg   # processed-file errors included
    assert "supported format" in msg        # tells the user how to fix it


# -------------------------------------------------- Fix B: generator behaviour

def _collect(gen):
    async def _run():
        out = []
        async for chunk in gen:
            out.append(chunk)
        return out
    return asyncio.run(_run())


def _events(sse_chunks):
    evts = []
    for chunk in sse_chunks:
        for line in chunk.strip().splitlines():
            if line.startswith("data: "):
                try:
                    evts.append(json.loads(line[len("data: "):]))
                except json.JSONDecodeError:
                    pass
    return evts


def _make_gen(monkeypatch, *, file_tuples, rejected_files, process_files=None):
    """Build a _chat_request_events generator with the pipeline stubbed so the
    test observes whether the graph would run, and (optionally) process_files
    stubbed to control what the file phase produces."""
    ran = {"pipeline": False}

    async def _fake_pipeline(*_a, **_k):
        ran["pipeline"] = True
        yield 'data: {"type": "token", "content": "x"}\n\n'

    monkeypatch.setattr("core.chat_runner.run_chat_pipeline", _fake_pipeline)
    if process_files is not None:
        monkeypatch.setattr("core.file_processor.process_files", process_files)

    gen = gateway._chat_request_events(
        None,
        query="Extract the data from that attachment and draft a complaint.",
        thread_id="thread-test",
        is_first_turn=False,
        file_tuples=file_tuples,
        page_counts={},
        rejected_files=rejected_files,
        force_ocr=False,
        preferred_language=None,
        integration_token=None,
        cite_appendix=None,
        regenerate_of=None,
        user_id=None,
    )
    return gen, ran


def test_all_rejected_at_gate_stops_without_graph(monkeypatch):
    # The exact prod shape: a .doc rejected at the gate, nothing processed.
    gen, ran = _make_gen(
        monkeypatch,
        file_tuples=[],
        rejected_files=[{"name": "x.doc", "reason": "Unsupported file type: .doc"}],
    )
    evts = _events(_collect(gen))
    types = [e.get("type") for e in evts]

    assert ran["pipeline"] is False          # graph never ran — no fabrication
    assert "error" in types
    err = next(e for e in evts if e.get("type") == "error")
    assert "x.doc" in err["data"]
    done = next(e for e in evts if e.get("type") == "done")
    assert done.get("upload_failed") is True
    assert done.get("agents_used") == []


def test_all_processed_files_errored_stops(monkeypatch):
    async def _process_all_errored(file_tuples, thread_id, writer=None,
                                   force_ocr=False, batch_id="", page_counts=None):
        fc = FileContext()
        fc.files.append(ProcessedFile(
            original_name="x.doc", file_type="doc", mime_type="",
            size_bytes=1, error="Could not read this .doc file.",
        ))
        return fc

    gen, ran = _make_gen(
        monkeypatch,
        file_tuples=[("/tmp/x.doc", "x.doc", 1)],
        rejected_files=[],
        process_files=_process_all_errored,
    )
    evts = _events(_collect(gen))

    assert ran["pipeline"] is False
    assert any(e.get("type") == "error" for e in evts)
    err = next(e for e in evts if e.get("type") == "error")
    assert "x.doc" in err["data"]


def test_one_usable_file_proceeds_to_graph(monkeypatch):
    async def _process_one_ok(file_tuples, thread_id, writer=None,
                              force_ocr=False, batch_id="", page_counts=None):
        fc = FileContext()
        pf = ProcessedFile(original_name="x.docx", file_type="docx",
                           mime_type="", size_bytes=1)
        pf.extracted_text = "real content"
        fc.files.append(pf)
        return fc

    gen, ran = _make_gen(
        monkeypatch,
        file_tuples=[("/tmp/x.docx", "x.docx", 1)],
        rejected_files=[],
        process_files=_process_one_ok,
    )
    _events(_collect(gen))

    assert ran["pipeline"] is True           # usable file -> normal answer path


def test_mixed_one_ok_one_rejected_proceeds(monkeypatch):
    # A good file plus a rejected one: proceed with the good one, do not block.
    async def _process_one_ok(file_tuples, thread_id, writer=None,
                              force_ocr=False, batch_id="", page_counts=None):
        fc = FileContext()
        pf = ProcessedFile(original_name="good.pdf", file_type="pdf",
                           mime_type="", size_bytes=1)
        pf.extracted_text = "real content"
        fc.files.append(pf)
        return fc

    gen, ran = _make_gen(
        monkeypatch,
        file_tuples=[("/tmp/good.pdf", "good.pdf", 1)],
        rejected_files=[{"name": "bad.exe", "reason": "Unsupported file type: .exe"}],
        process_files=_process_one_ok,
    )
    _events(_collect(gen))

    assert ran["pipeline"] is True
