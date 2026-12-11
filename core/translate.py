"""Map-reduce translation for long documents (e.g. a 140-page file).

A single Gemini call caps output at ~65k tokens, so a one-pass translation of a
large document truncates. This splits the page-marked extracted text into
token-budgeted chunks, translates each chunk in parallel, and concatenates the
results in page order. The "reduce" is a plain join — no model call — because
translated page-ranges simply stack back together.

Design notes:
  * Chunks are budgeted on INPUT tokens, kept well below the per-call output
    ceiling so that even a 2-3x expansion (common for English -> Indic) stays
    under 65k output tokens per chunk.
  * Chunks cut on `--- Page N ---` markers (produced by core/file_processor),
    so a boundary never lands mid-page.
  * A glossary of party names / defined terms / Act titles is carried into
    every chunk so the same term renders consistently across chunk boundaries —
    the main quality risk when chunks are translated independently.
  * Numbers, dates, amounts, section numbers, citations and proper nouns are
    kept verbatim (prompt rule), the same discipline the drafting pipeline uses.
  * A chunk that fails after a retry is marked in place, never silently dropped.

Meant to run inside a background run (workers/run_worker.py) so a long document
survives the request wall and the app closing. The LLM boundary is injectable
(`translate_fn`) so the chunking/reduce/failure logic is unit-testable without
a model or an API key.
"""
from __future__ import annotations

import asyncio
import re
from dataclasses import dataclass, field
from typing import Awaitable, Callable, Optional

from core.logger import get_logger

log = get_logger("Translate")

# A page marker on its own line, as core/file_processor emits it.
_PAGE_RE = re.compile(r"(?m)^--- Page (\d+) ---[ \t]*$")

# Input tokens per chunk. Kept low so output (which can expand, especially for
# Indic targets) stays comfortably under the 65k per-call output ceiling.
DEFAULT_MAX_INPUT_TOKENS = 15_000
DEFAULT_CONCURRENCY = 4
_CHARS_PER_TOKEN = 4  # rough; we budget on input so a small error is harmless


class TranslationTruncated(RuntimeError):
    """A chunk came back truncated (hit the output ceiling) or empty."""


@dataclass
class Chunk:
    page_start: int
    page_end: int
    text: str


@dataclass
class TranslationResult:
    text: str
    chunks: int
    failed_pages: list[tuple[int, int]] = field(default_factory=list)
    page_count: int = 0

    @property
    def ok(self) -> bool:
        return not self.failed_pages


def estimate_tokens(text: str) -> int:
    return max(1, len(text) // _CHARS_PER_TOKEN)


def split_pages(full_text: str) -> list[tuple[int, str]]:
    """Split page-marked text into (page_number, segment) pairs, each segment
    including its own `--- Page N ---` marker. Text with no markers is one
    page. Any preamble before the first marker is attached to the first page."""
    matches = list(_PAGE_RE.finditer(full_text))
    if not matches:
        return [(1, full_text.strip())] if full_text.strip() else []
    pages: list[tuple[int, str]] = []
    for i, m in enumerate(matches):
        start = m.start()
        end = matches[i + 1].start() if i + 1 < len(matches) else len(full_text)
        pages.append((int(m.group(1)), full_text[start:end].rstrip()))
    pre = full_text[:matches[0].start()].strip()
    if pre:
        pno, seg = pages[0]
        pages[0] = (pno, pre + "\n" + seg)
    return pages


def chunk_by_pages(full_text: str,
                   max_input_tokens: int = DEFAULT_MAX_INPUT_TOKENS) -> list[Chunk]:
    """Pack whole pages into chunks up to ``max_input_tokens``. A single page
    larger than the budget becomes its own chunk (never split below a page)."""
    pages = split_pages(full_text)
    chunks: list[Chunk] = []
    cur: list[str] = []
    cur_tokens = 0
    cur_start: Optional[int] = None
    last_page = 0
    for pno, seg in pages:
        t = estimate_tokens(seg)
        if cur and cur_tokens + t > max_input_tokens:
            chunks.append(Chunk(cur_start, last_page, "\n\n".join(cur)))
            cur, cur_tokens, cur_start = [], 0, None
        if cur_start is None:
            cur_start = pno
        cur.append(seg)
        cur_tokens += t
        last_page = pno
    if cur:
        chunks.append(Chunk(cur_start, last_page, "\n\n".join(cur)))
    return chunks


_TRANSLATE_SYSTEM = (
    "You are a professional legal translator. Translate the document text the "
    "user sends into {lang}. Follow every rule:\n"
    "- Translate the prose faithfully. Do NOT summarise, omit, condense, or add "
    "anything that is not in the source.\n"
    "- Keep the following VERBATIM and untranslated: numbers, monetary amounts, "
    "dates, phone numbers, section / article / rule / order numbers, statute and "
    "Act titles, case citations, email addresses, URLs, and all proper nouns "
    "(party names, place names, court and authority names).\n"
    "- Keep every '--- Page N ---' marker exactly as it appears, in its place.\n"
    "- Use the GLOSSARY renderings consistently wherever those terms occur.\n"
    "- Output ONLY the translated text: no preface, no notes, no commentary, no "
    "code fences."
)


async def _default_translate(text: str, target_language: str, glossary: str) -> str:
    """Translate one chunk with Gemini Flash. Raises TranslationTruncated when
    the call hits the output ceiling or returns nothing, so the caller's retry
    and failure-marker path takes over."""
    from langchain_core.messages import HumanMessage, SystemMessage

    from core.clients import get_gemini_flash_full
    llm = get_gemini_flash_full(temperature=0.1, max_output_tokens=65535)
    system = _TRANSLATE_SYSTEM.format(lang=target_language)
    if glossary.strip():
        system += "\n\nGLOSSARY (source term -> keep/render as), be consistent:\n" + glossary.strip()
    resp = await asyncio.to_thread(
        llm.invoke,
        [SystemMessage(content=system), HumanMessage(content=text)],
    )
    try:
        from core.token_tracker import record as _record
        _record("Translation", "chunk", resp)
    except Exception:  # token accounting must never break a translation
        pass
    meta = getattr(resp, "response_metadata", None) or {}
    finish = str(meta.get("finish_reason") or "").upper()
    content = resp.content or ""
    if finish in ("MAX_TOKENS", "LENGTH") or not content.strip():
        raise TranslationTruncated(f"chunk truncated/empty (finish_reason={finish!r})")
    return content


async def build_glossary(full_text: str, target_language: str) -> str:
    """Best-effort: one cheap Flash-Lite pass over the opening of the document
    to fix renderings for party names, defined terms and Act titles. Returns a
    plain-text block to inject into every chunk, or "" on any failure (the
    translation still runs, just without the consistency aid)."""
    sample = full_text[:8000]
    try:
        from langchain_core.messages import HumanMessage, SystemMessage

        from core.clients import get_gemini_flash_lite
        llm = get_gemini_flash_lite(temperature=0.0, max_output_tokens=2048)
        sys = (
            "From the legal document excerpt, list the proper nouns and defined "
            "terms a translator must render CONSISTENTLY into {lang}: party "
            "names, place names, court/authority names, Act/statute titles, and "
            "any defined term. One per line as 'Source => Target'. Keep names "
            "and citations in their original form on the right side unless the "
            "target language has a standard rendering. No commentary."
        ).format(lang=target_language)
        resp = await asyncio.to_thread(
            llm.invoke,
            [SystemMessage(content=sys), HumanMessage(content=sample)],
        )
        try:
            from core.token_tracker import record as _record
            _record("Translation", "glossary", resp)
        except Exception:
            pass
        return (resp.content or "").strip()
    except Exception as e:
        log.warning("glossary build failed; translating without it", error=str(e)[:160])
        return ""


async def translate_document(
    full_text: str,
    target_language: str,
    *,
    max_input_tokens: int = DEFAULT_MAX_INPUT_TOKENS,
    concurrency: int = DEFAULT_CONCURRENCY,
    glossary: Optional[str] = None,
    translate_fn: Optional[Callable[[str, str], Awaitable[str]]] = None,
    writer: Optional[Callable[[dict], None]] = None,
) -> TranslationResult:
    """Translate a page-marked document into ``target_language``.

    ``translate_fn(text, glossary) -> awaitable str`` is the LLM boundary; the
    default calls Gemini Flash. Tests inject a fake. When no ``glossary`` is
    given and the real translator is used, one is built best-effort.
    """
    emit = writer or (lambda _e: None)
    real_path = translate_fn is None
    if real_path:
        translate_fn = lambda text, gl: _default_translate(text, target_language, gl)  # noqa: E731

    chunks = chunk_by_pages(full_text, max_input_tokens)
    page_count = len(split_pages(full_text))
    if not chunks:
        return TranslationResult(text="", chunks=0, failed_pages=[], page_count=0)

    if glossary is None and real_path:
        glossary = await build_glossary(full_text, target_language)
    glossary = glossary or ""

    emit({"type": "translation_progress",
          "message": f"Translating {page_count} pages in {len(chunks)} parts..."})

    sem = asyncio.Semaphore(max(1, concurrency))

    async def _one(idx: int, ch: Chunk):
        async with sem:
            for attempt in (1, 2):
                try:
                    out = await translate_fn(ch.text, glossary)
                    emit({"type": "translation_progress",
                          "message": f"part {idx + 1}/{len(chunks)} done "
                                     f"(pages {ch.page_start}-{ch.page_end})"})
                    return idx, out, None
                except Exception as e:
                    if attempt == 2:
                        log.warning("chunk translation failed after retry",
                                    pages=f"{ch.page_start}-{ch.page_end}",
                                    error=str(e)[:200])
                        return idx, None, (ch.page_start, ch.page_end)
            return idx, None, (ch.page_start, ch.page_end)

    results = await asyncio.gather(*[_one(i, c) for i, c in enumerate(chunks)])
    results.sort(key=lambda r: r[0])

    parts: list[str] = []
    failed: list[tuple[int, int]] = []
    for idx, out, fail in results:
        ch = chunks[idx]
        if out is not None:
            parts.append(out)
        else:
            parts.append(f"[Pages {ch.page_start}-{ch.page_end}: translation failed — not translated]")
            failed.append(fail)

    text = "\n\n".join(parts)
    emit({"type": "translation_progress",
          "message": f"Done: {len(chunks) - len(failed)}/{len(chunks)} parts translated"
                     + (f", {len(failed)} failed" if failed else "")})
    return TranslationResult(text=text, chunks=len(chunks),
                             failed_pages=failed, page_count=page_count)
