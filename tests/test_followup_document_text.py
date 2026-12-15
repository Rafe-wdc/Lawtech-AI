"""A follow-up question or draft must see the thread's documents even when
their ChromaDB collection is gone or was never stored.

Dev, 14 Dec 2026: every new web worker wiped chroma_store/ while the runner
had it open. The next message on a thread was then drafted with no document
text at all, with placeholders for names the documents state, and nothing
told the lawyer.
"""
from __future__ import annotations

import asyncio
import contextlib
import os
import time
import types
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

from agents.memory import _restore_file_context
from core.state import FileContextData
from tests.test_page_status import _drafting_state, _run_drafting


def _row(name: str, text: str, coll: str = "", **kw) -> dict:
    return {"file_id": name, "filename": name, "extracted_text": text,
            "chromadb_collection": coll, "page_count": 3, "upload_error": "",
            "local_path": f"/uploads/t/{name}", **kw}


def _restore(rows: list[dict]) -> dict | None:
    with patch("agents.memory.chat_store.load_thread_files", AsyncMock(return_value=rows)):
        return asyncio.run(_restore_file_context("t"))


def _no_collection(*_a, **_kw):
    raise RuntimeError("attempt to write a readonly database")


# --- restoring ---------------------------------------------------------------

def test_restore_brings_back_the_text_from_the_record():
    out = _restore([_row("lease.pdf", "--- Page 1 ---\nRent is Rs. 41,735.", "inline_t_lease")])
    assert out["chromadb_collections"] == ["inline_t_lease"]
    assert out["extracted_texts"] == [
        {"name": "lease.pdf", "text": "--- Page 1 ---\nRent is Rs. 41,735.", "page_count": 3}]


def test_restore_works_for_a_file_that_was_never_stored():
    out = _restore([_row("lease.pdf", "Rent is Rs. 41,735.", "")])
    assert out is not None and FileContextData(**{
        k: out[k] for k in ("chromadb_collections", "extracted_texts", "file_names")}).has_content


def test_restore_is_none_when_nothing_was_read():
    assert _restore([_row("blank.pdf", "  ", "")]) is None


# --- drafting ----------------------------------------------------------------

def _state(restored: dict) -> dict:
    return {**_drafting_state([]), "file_context": restored}


def test_followup_draft_gets_the_text_when_the_collection_is_gone():
    restored = _restore([_row("lease.pdf", "Rent is Rs. 41,735.", "inline_t_lease")])
    with patch("tools.shared.vectordb_tools.get_full_attachment",
               types.SimpleNamespace(invoke=_no_collection)):
        draft, facts = _run_drafting(_state(restored))
    assert "Rent is Rs. 41,735." in facts
    assert "could not be opened" not in draft


def test_draft_names_a_document_that_could_not_be_opened():
    restored = {"chromadb_collections": ["inline_t_lease"], "file_names": ["lease.pdf"],
                "extracted_texts": [], "file_kinds": [], "summary": ""}
    with patch("tools.shared.vectordb_tools.get_full_attachment",
               types.SimpleNamespace(invoke=lambda _a: {"full_text": "", "source_file": ""})):
        draft, facts = _run_drafting(_state(restored))
    assert draft.startswith("> ⚠ **Pages not read.**")
    assert '"lease.pdf": could not be opened' in draft
    assert "this document could not be opened" in facts

    from core.lawyer_notes import strip_from_markdown
    assert "could not be opened" not in strip_from_markdown(draft, is_draft=True)


def test_facts_are_not_taken_out_when_a_document_is_missing():
    from agents.drafting import _take_out_added_facts
    from core.page_status import UNOPENED_HEADER
    with patch("core.added_facts.check_added_facts", AsyncMock()) as check:
        out = asyncio.run(_take_out_added_facts(
            "Smt. Rekha lives in Pune.", f"[Uploaded document — a.pdf]\n{UNOPENED_HEADER}\n",
            "draft it", {}))
    assert out == "Smt. Rekha lives in Pune."
    check.assert_not_called()


# --- questions on a big bundle whose search index is gone --------------------

def test_question_on_a_huge_bundle_without_an_index_uses_selected_pages():
    from agents.document import document_node
    pages = "\n".join(f"--- Page {i} ---\n" + f"page {i} text " * 400 for i in range(1, 401))
    assert len(pages) > 2_000_000
    restored = _restore([_row("bundle.pdf", pages, "inline_t_bundle")])
    sent: dict = {}

    def fake_generate(query, docs, *a, **kw):
        sent["text"] = "\n\n".join(d.page_content for d in docs)
        return "the answer", 10

    class NoEmbeddings:
        def embed_documents(self, _t):
            raise RuntimeError("offline")
        embed_query = embed_documents

    with patch("tools.shared.vectordb_tools.get_full_attachment",
               types.SimpleNamespace(invoke=_no_collection)), \
         patch("tools.shared.vectordb_tools.retrieve_attachment_context_impl",
               lambda *a, **k: {"chunks": [], "total": 0}), \
         patch("core.source_selection.GeminiEmbedder", NoEmbeddings), \
         patch("core.source_selection.RATE_ON", False), \
         patch("agents.document._generate_from_docs", fake_generate):
        out = asyncio.run(document_node({
            "original_query": "Who is the landlord?", "query": "Who is the landlord?",
            "thread_id": "t", "user_language": "en", "file_context": restored}))
    assert "the answer" in out["agent_results"]["Document"].content
    assert 500_000 < len(sent["text"]) <= 1_000_000
    assert "left out here" in sent["text"]


# --- nothing deletes the store under a running process -----------------------

def test_starting_a_web_worker_keeps_the_document_store(tmp_path):
    import core.gateway as gw
    store = tmp_path / "chroma_store"
    (store / ".ocr_cache").mkdir(parents=True)
    (store / "chroma.sqlite3").write_bytes(b"db")
    (store / ".ocr_cache" / "page.txt").write_text("page text", encoding="utf-8")

    async def fake_checkpointer():
        return None, None

    async def start():
        with contextlib.suppress(Exception):
            async with gw.lifespan(gw.app):
                pass

    with patch.object(gw, "CHROMA_STORE_ROOT", str(store)), \
         patch.object(gw, "create_checkpointer", fake_checkpointer), \
         patch.object(gw, "compile_graph", lambda **kw: object()), \
         patch("core.settings.FILE_GC_ENABLED", False), \
         patch("tools.shared.newacts_vector.warm_in_background", lambda: None):
        asyncio.run(start())
    assert (store / "chroma.sqlite3").exists()
    assert (store / ".ocr_cache" / "page.txt").exists()


# --- cleanup by age, in place of the wipe ------------------------------------

def test_old_ocr_cache_files_go_and_new_ones_stay(tmp_path):
    from core import file_gc
    cache = tmp_path / ".ocr_cache"
    cache.mkdir()
    old, new = cache / "old.txt", cache / "new.txt"
    old.write_text("x"), new.write_text("x")
    past = time.time() - 8 * 86400
    os.utime(old, (past, past))
    with patch.object(file_gc, "CHROMA_STORE_ROOT", str(tmp_path)):
        assert file_gc.sweep_ocr_cache(ttl_days=7).removed == 1
    assert not old.exists() and new.exists()


def test_only_expired_collections_are_deleted(tmp_path):
    chromadb = pytest.importorskip("chromadb")
    from core import file_gc
    client = chromadb.PersistentClient(path=str(tmp_path))
    for name in ("inline_old", "inline_new", "inline_not_recorded_yet"):
        client.get_or_create_collection(name)
    with patch.object(file_gc, "CHROMA_STORE_ROOT", str(tmp_path)), \
         patch("core.clients.get_chroma_client", lambda: client), \
         patch("core.chat_store.chat_store.expired_collections",
               lambda days: ["inline_old", "inline_already_gone"]):
        r = file_gc.sweep_collections(ttl_days=30)
    assert (r.removed, r.errors) == (1, 0)
    left = {c if isinstance(c, str) else c.name for c in client.list_collections()}
    assert left == {"inline_new", "inline_not_recorded_yet"}


def test_expired_collections_sqlite(tmp_path):
    from core.chat_store import _SqliteChatHistoryStore
    store = _SqliteChatHistoryStore(str(tmp_path / "chat.db"))
    store._ensure_schema()
    conn = store._get_connection()
    for tid, coll, age in (("t_old", "inline_old", 31), ("t_new", "inline_new", 1),
                           ("t_none", "", 31)):
        conn.execute("INSERT INTO threads (thread_id, total_turns) VALUES (?, 0)", (tid,))
        conn.execute("INSERT INTO thread_files (thread_id, file_id, filename, file_type, "
                     "mime_type, chromadb_collection, created_at) "
                     "VALUES (?, 'f', 'a.pdf', 'pdf', '', ?, datetime('now', ?))",
                     (tid, coll, f"-{age} days"))
    conn.commit()
    conn.close()
    assert store.expired_collections(30) == ["inline_old"]
