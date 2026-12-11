"""Unit tests for the map-reduce document translator (core/translate.py).

The LLM boundary is injected (`translate_fn`), so chunking, ordering, retry and
failure-marker behaviour are all tested deterministically without a model or an
API key.
"""
import asyncio

from core.translate import (
    _TRANSLATE_SYSTEM,
    chunk_by_pages,
    split_pages,
    translate_document,
)


def _doc(n_pages: int, page_chars: int = 200) -> str:
    return "\n".join(f"--- Page {i} ---\n" + ("x" * page_chars)
                     for i in range(1, n_pages + 1))


# --------------------------------------------------------------- split_pages

def test_split_pages_markers_and_preamble():
    txt = "preamble here\n--- Page 1 ---\nalpha\n--- Page 2 ---\nbeta"
    pages = split_pages(txt)
    assert [p for p, _ in pages] == [1, 2]
    assert "preamble here" in pages[0][1]        # preamble kept on page 1
    assert "alpha" in pages[0][1] and "beta" in pages[1][1]


def test_split_pages_no_markers():
    assert split_pages("just text") == [(1, "just text")]
    assert split_pages("   ") == []


# --------------------------------------------------------------- chunker

def test_chunk_tiny_budget_one_page_each():
    chunks = chunk_by_pages(_doc(5), max_input_tokens=1)
    assert [(c.page_start, c.page_end) for c in chunks] == [(1, 1), (2, 2), (3, 3), (4, 4), (5, 5)]


def test_chunk_huge_budget_single_chunk():
    chunks = chunk_by_pages(_doc(5), max_input_tokens=10_000_000)
    assert len(chunks) == 1
    assert chunks[0].page_start == 1 and chunks[0].page_end == 5


def test_chunk_is_contiguous_and_covers_all_pages():
    chunks = chunk_by_pages(_doc(7, page_chars=400), max_input_tokens=250)
    prev_end = 0
    for c in chunks:
        assert c.page_start == prev_end + 1      # contiguous, no gap/overlap
        assert c.page_start <= c.page_end
        prev_end = c.page_end
    assert prev_end == 7                          # every page covered
    assert len(chunks) > 1                        # actually split


# --------------------------------------------------------------- translate_document

def test_translate_preserves_page_order():
    async def fake(text, _gl):
        return "T[" + text.split("\n", 1)[0] + "]"   # tag with the chunk's first line

    res = asyncio.run(translate_document(_doc(4), "Hindi",
                                         max_input_tokens=1, translate_fn=fake))
    assert res.ok and res.chunks == 4 and res.failed_pages == []
    positions = [res.text.index(f"T[--- Page {i} ---]") for i in (1, 2, 3, 4)]
    assert positions == sorted(positions)        # emitted in page order


def test_translate_marks_failed_chunk_not_dropped():
    async def fake(text, _gl):
        if "--- Page 2 ---" in text:
            raise RuntimeError("boom")
        return "OK"

    res = asyncio.run(translate_document(_doc(3), "Hindi",
                                         max_input_tokens=1, translate_fn=fake))
    assert not res.ok
    assert (2, 2) in res.failed_pages
    assert "Pages 2-2: translation failed" in res.text
    assert res.text.count("OK") == 2             # the other two still translated


def test_translate_retries_once_then_succeeds():
    seen: dict[str, int] = {}

    async def flaky(text, _gl):
        seen[text] = seen.get(text, 0) + 1
        if seen[text] == 1:
            raise RuntimeError("transient")
        return "OK"

    res = asyncio.run(translate_document(_doc(2), "Hindi",
                                         max_input_tokens=1, translate_fn=flaky))
    assert res.ok and res.failed_pages == []


def test_translate_empty_document():
    res = asyncio.run(translate_document("   ", "Hindi", translate_fn=lambda t, g: None))
    assert res.chunks == 0 and res.text == "" and res.ok


# --------------------------------------------------------------- prompt rules

def test_system_prompt_keeps_sensitive_tokens_verbatim():
    s = _TRANSLATE_SYSTEM.lower().replace("'", "")
    assert "verbatim" in s
    assert "--- page n ---" in s                  # page markers preserved
    assert "citations" in s and "proper nouns" in s and "section" in s
