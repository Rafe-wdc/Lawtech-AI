"""Unit tests for core/translate_runner.py (the /pyapi/chat translate branch).

Detection and document-picking are pure. The translate_events SSE generator is
tested with the LLM boundary (core.translate.translate_document) and the
chat_store / token_tracker side-effects stubbed, so it runs fast with no model,
key or database.
"""
import asyncio
import json
import sys
import types

from core import translate_runner as tr
from core.translate import TranslationResult


# ------------------------------------------------------------- detection

def test_detect_translate_to_named_language():
    assert tr.detect_translate_request("translate this to Marathi") == "Marathi"
    assert tr.detect_translate_request("please translate the FIR into English") == "English"


def test_detect_translate_defaults_to_english_when_no_language():
    assert tr.detect_translate_request("translate this document") == "English"
    assert tr.detect_translate_request("can you translate the attached file?") == "English"


def test_detect_native_and_hinglish_verbs():
    assert tr.detect_translate_request("इसका अनुवाद करें") == "English"
    assert tr.detect_translate_request("is file ka tarjuma kar do") == "English"


def test_detect_non_translate_returns_none():
    assert tr.detect_translate_request("summarise this judgment") is None
    assert tr.detect_translate_request("draft a reply to this notice") is None
    assert tr.detect_translate_request("") is None


def test_detect_translation_clause_is_not_a_translate_request():
    # "translation" as a noun in a drafting ask must not trigger the branch.
    assert tr.detect_translate_request("add a translation clause to this agreement") is None


# ------------------------------------------------------------- pick_document

def test_pick_document_chooses_longest_text():
    fc = {"extracted_texts": [
        {"name": "cover.jpg", "text": "Exhibit A"},
        {"name": "case.pdf", "text": "--- Page 1 ---\n" + "x" * 500},
    ]}
    name, text = tr.pick_document(fc)
    assert name == "case.pdf" and len(text) > 400


def test_pick_document_none_when_no_text():
    assert tr.pick_document({"extracted_texts": [{"name": "a", "text": ""}]}) is None
    assert tr.pick_document({}) is None


# ------------------------------------------------------------- translate_events

def _install_stubs(monkeypatch, result: TranslationResult, saved: dict):
    """Stub chat_store + token_tracker so translate_events has no DB/tracker dep,
    and make core.translate.translate_document return `result`."""
    async def fake_translate_document(text, lang, **kw):
        # exercise the writer channel the runner coalesces
        w = kw.get("writer")
        if w:
            w({"type": "translation_progress", "message": "part 1/1 done"})
        return result

    monkeypatch.setattr("core.translate.translate_document", fake_translate_document)

    chat_store_mod = types.ModuleType("core.chat_store")

    class _CS:
        async def save_turn(self, thread_id, q, a, **kw):
            saved["thread_id"] = thread_id
            saved["answer"] = a
            saved["kind"] = kw.get("primary_artifact_kind")
            saved["run_id"] = kw.get("run_id")
            return 7
    chat_store_mod.chat_store = _CS()
    monkeypatch.setitem(sys.modules, "core.chat_store", chat_store_mod)

    tok_mod = types.ModuleType("core.token_tracker")
    tok_mod.get_tracker = lambda: types.SimpleNamespace(to_dict=lambda: {"total_tokens": 42})
    monkeypatch.setitem(sys.modules, "core.token_tracker", tok_mod)


def _collect(gen):
    async def run():
        out = []
        async for ev in gen:
            assert ev.startswith("data: ") and ev.endswith("\n\n")
            out.append(json.loads(ev[6:].strip()))
        return out
    return asyncio.run(run())


def test_translate_events_streams_body_and_persists(monkeypatch):
    saved: dict = {}
    result = TranslationResult(text="--- Page 1 ---\nHello world", chunks=1,
                               failed_pages=[], page_count=1)
    _install_stubs(monkeypatch, result, saved)

    events = _collect(tr.translate_events(
        query="translate this to English", thread_id="t-123",
        doc_name="case.pdf", source_text="--- Page 1 ---\nनमस्ते दुनिया",
        target_language="English", user_id="u1", run_id="r1"))

    types_seen = [e["type"] for e in events]
    assert "token" in types_seen and "done" in types_seen
    body = "".join(e["content"] for e in events if e["type"] == "token")
    assert "Hello world" in body
    assert "Translation to English" in body
    # persisted as a translation turn, run_id threaded through
    assert saved["kind"] == "translation" and saved["run_id"] == "r1"
    assert saved["answer"] == body
    done = [e for e in events if e["type"] == "done"][0]
    assert done["conversation_turn"] == 7 and done["agents_used"] == ["Translation"]


def test_translate_events_marks_failed_pages_in_answer(monkeypatch):
    saved: dict = {}
    result = TranslationResult(
        text="--- Page 1 ---\nOK\n\n[Pages 2-2: translation failed — not translated]",
        chunks=2, failed_pages=[(2, 2)], page_count=2)
    _install_stubs(monkeypatch, result, saved)

    events = _collect(tr.translate_events(
        query="translate to English", thread_id="t", doc_name="d.pdf",
        source_text="--- Page 1 ---\na\n--- Page 2 ---\nb",
        target_language="English", user_id=None, run_id=None))
    body = "".join(e["content"] for e in events if e["type"] == "token")
    assert "could not be translated" in body and "pages 2" in body


def test_translate_events_handles_translator_exception(monkeypatch):
    async def boom(text, lang, **kw):
        raise RuntimeError("model down")
    monkeypatch.setattr("core.translate.translate_document", boom)
    tok_mod = types.ModuleType("core.token_tracker")
    tok_mod.get_tracker = lambda: types.SimpleNamespace(to_dict=lambda: {})
    monkeypatch.setitem(sys.modules, "core.token_tracker", tok_mod)

    events = _collect(tr.translate_events(
        query="translate to English", thread_id="t", doc_name="d.pdf",
        source_text="--- Page 1 ---\na", target_language="English",
        user_id=None, run_id=None))
    types_seen = [e["type"] for e in events]
    assert "error" in types_seen and "done" in types_seen
