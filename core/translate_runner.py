"""Wires core/translate.py into /pyapi/chat as a translate branch.

When a turn attaches a document and asks to translate it, this runs the
map-reduce translator (core/translate.py) over the file's page-marked
extracted text INSTEAD of the Q&A/drafting agent graph, streams progress and
the translation as the turn's answer, and persists it with chat_store.save_turn
so the existing /pyapi/export download and background-run delivery work
unchanged.

Why a dedicated branch (not an agent/intent in the graph):
  * A 140-page translation is a map-reduce over the whole document, not a
    retrieval+synthesis turn. Routing it through the graph would waste the
    orchestrator/retrieval/critic path and risk the output-token ceiling the
    translator exists to avoid.
  * It lives inside gateway._chat_request_events, which both the inline
    endpoint and the background runner (core/run_executor.py) call — so long
    translations run as background runs for free, surviving the request wall.

Detection is deterministic (no model call) to avoid the intent-timeout
flakiness that has bitten drafting language before: a translate stem in the
query + a document attached THIS turn. Target language is resolved from the
query via core.language.requested_language, defaulting to English.

Scope (v1): the document must be attached (or OCR-confirmed) on the same turn
— file_context carries its text. "Translate the file I sent earlier" (no new
attachment) is a later enhancement (would pull prior text from the thread).
"""
from __future__ import annotations

import json
import re
from typing import AsyncIterator, Optional

from core.logger import get_logger
from core.language import requested_language, language_name

log = get_logger("TranslateRunner")

# Translate intent: an explicit translate verb. Kept tight to avoid firing on
# "draft a translation clause" etc. English stem + common Hindi/Hinglish words.
# (The branch also requires a document with text this turn, which filters most
# incidental matches.)
_TRANSLATE_RE = re.compile(
    r"\b(translate|translating|translated|translation)\b"
    r"|अनुवाद"          # Hindi: anuvaad
    r"|भाषांतर"         # Marathi/Hindi: bhashantar
    r"|\b(tarjuma|anuvad|anuwad|bhashantar)\b",
    re.IGNORECASE,
)

# Phrases where "translation" is a noun in an unrelated drafting ask, not a
# request to translate the attachment. Cheap guard against the obvious ones.
_TRANSLATE_FALSE_POSITIVE_RE = re.compile(
    r"\btranslation\s+(clause|agreement|services?\s+agreement|rights?)\b",
    re.IGNORECASE,
)

# Streamed answer-body token size (chars). The frontend concatenates
# {"type":"token","content":...} events; ~3 KB keeps SSE frames small.
_TOKEN_CHUNK = 3000


def detect_translate_request(query: str) -> Optional[str]:
    """Return the target language DISPLAY name (e.g. "English", "Marathi") if
    this query is a document-translation request, else None.

    Deterministic. Target comes from core.language.requested_language; when the
    query names no language (just "translate this"), defaults to English — the
    overwhelmingly common direction for the Hindi/regional case files this
    serves.
    """
    if not query or not query.strip():
        return None
    if not _TRANSLATE_RE.search(query):
        return None
    if _TRANSLATE_FALSE_POSITIVE_RE.search(query):
        return None
    code = requested_language(query)       # ISO code or None
    return language_name(code) if code else "English"


def pick_document(file_context_dict: dict) -> Optional[tuple[str, str]]:
    """Choose the attached document to translate: the extracted_texts entry
    with the most text (the real document, not a one-line cover image).

    Returns (display_name, page_marked_text) or None when no attachment has
    usable text (caller then falls through to the normal pipeline).
    """
    if not file_context_dict:
        return None
    texts = file_context_dict.get("extracted_texts") or []
    best_name, best_text = None, ""
    for entry in texts:
        t = (entry.get("text") or "").strip()
        if len(t) > len(best_text):
            best_name, best_text = entry.get("name") or "document", t
    if not best_text:
        return None
    return best_name, best_text


def _sse(event: dict) -> str:
    return f"data: {json.dumps(event)}\n\n"


def _progress(message: str) -> str:
    # Reuse the file_processing status channel the frontend already renders
    # during this phase, so progress shows without a new event contract.
    return _sse({"type": "file_processing", "message": message})


def _build_answer(target_language: str, doc_name: str, translation: str,
                  failed_pages: list) -> str:
    """Markdown answer persisted as the turn's ai_response and fed to
    /pyapi/export. Page markers are left intact so the reader can line the
    translation up against the source."""
    header = f"# Translation to {target_language}\n\n*Source document: {doc_name}*\n"
    if failed_pages:
        ranges = ", ".join(f"{a}" if a == b else f"{a}-{b}" for a, b in failed_pages)
        header += (f"\n> ⚠️ {len(failed_pages)} section(s) could not be translated "
                   f"(pages {ranges}); they are marked inline below and left in the "
                   f"original language.\n")
    return header + "\n" + translation


async def translate_events(
    *,
    query: str,
    thread_id: str,
    doc_name: str,
    source_text: str,
    target_language: str,
    user_id: Optional[str],
    run_id: Optional[str],
    preferred_language: Optional[str] = None,
) -> AsyncIterator[str]:
    """SSE generator for a document-translation turn.

    Emits file_processing progress + the translation as {"type":"token"} body
    + a final "done", and persists the turn so export/delivery work. Mirrors
    the done-event shape of core.chat_runner.run_chat_pipeline.
    """
    from core.translate import translate_document, split_pages

    page_count = len(split_pages(source_text))
    log.info("Translation run start", thread_id=thread_id[:12],
             doc=doc_name[:60], pages=page_count, target=target_language,
             run_id=(run_id or "")[:12])
    yield _progress(f"Translating {doc_name} ({page_count} pages) to "
                    f"{target_language}…")

    # Progress events from the translator are coalesced onto the SSE channel.
    _events: list[str] = []

    def _writer(evt: dict) -> None:
        msg = evt.get("message")
        if msg:
            _events.append(_progress(msg))

    try:
        result = await translate_document(
            source_text, target_language, writer=_writer,
        )
    except Exception as e:
        log.error("Translation failed", thread_id=thread_id[:12],
                  error=str(e)[:200])
        from core.token_tracker import get_tracker as _get_tracker
        _tracker = _get_tracker()
        yield _sse({"type": "error",
                    "data": f"Translation failed: {str(e)[:200]}"})
        yield _sse({"type": "done", "agents_used": ["Translation"],
                    "token_usage": _tracker.to_dict() if _tracker else {},
                    "thread_id": thread_id, "conversation_turn": 0,
                    "query_rewritten": False, "effective_query": None})
        return

    # Flush any progress the translator emitted (it runs chunks concurrently,
    # so these arrive together once gather returns).
    for ev in _events:
        yield ev

    answer = _build_answer(target_language, doc_name, result.text,
                           result.failed_pages)

    # Stream the answer body as token events (same contract as the pipeline).
    for i in range(0, len(answer), _TOKEN_CHUNK):
        yield _sse({"type": "token", "content": answer[i:i + _TOKEN_CHUNK]})

    # Persist the turn so it survives reload, /pyapi/export can load it by
    # turn_number, and background-run delivery picks it up.
    conversation_turn = 0
    try:
        from core.chat_store import chat_store
        conversation_turn = await chat_store.save_turn(
            thread_id, query, answer,
            primary_artifact_kind="translation",
            user_id=user_id or "",
            run_id=run_id or "",
        )
    except Exception as e:
        log.error("Failed to save translation turn", error=str(e)[:200])

    from core.token_tracker import get_tracker as _get_tracker
    _tracker = _get_tracker()
    log.info("Translation run done", thread_id=thread_id[:12],
             chunks=result.chunks, failed=len(result.failed_pages),
             out_chars=len(result.text), turn=conversation_turn)
    yield _sse({
        "type": "done",
        "agents_used": ["Translation"],
        "token_usage": _tracker.to_dict() if _tracker else {},
        "thread_id": thread_id,
        "conversation_turn": conversation_turn,
        "query_rewritten": False,
        "effective_query": None,
    })
