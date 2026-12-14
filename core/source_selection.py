"""Which pages of the uploaded documents a drafting call sees when they are
too long to send in full (14 Dec 2026).

Before this, a request over the whole-request limit was refused ("The
uploaded documents are too large to draft from..."), and between the
per-call limit and that, every section call got the first N characters and
nothing after them: a Marathi charge sheet lost everything past roughly its
first third, with no word to the lawyer.

Now, when the uploads do not fit:

- every document keeps its name line, its reading-status line and its
  opening pages (cause title, parties, index, list of dates);
- a document small enough to fit easily is kept whole;
- the rest of the room goes to the pages most like what is being written
  (the user's request and the sections of this call), ranked with
  gemini-embedding-001. It matches an English section brief to a Marathi or
  Hindi page; the local MiniLM model cannot (0.23 similarity for a Marathi
  sentence against its own English translation, measured 14 Dec 2026);
- pages keep their order, and each run of pages left out is marked with its
  page numbers, so the writer knows what it has not seen;
- the draft opens with a lawyer's note saying which pages no part of it used.

No page is summarised or reworded: a page is sent verbatim or left out and
named. CLAUDE.md drafting invariant 3 holds for every page that is sent.
"""

from __future__ import annotations

import hashlib
import math
import os
import re
import threading
import time
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor, wait as _wait_futures
from contextvars import ContextVar
from dataclasses import dataclass, field

from core.logger import get_logger
from core.page_status import page_ranges

log = get_logger("SourceSelection")

# ---------------------------------------------------------------------------
# Tunables
# ---------------------------------------------------------------------------

EMBED_MODEL = os.getenv("SOURCE_SELECTION_EMBED_MODEL", "gemini-embedding-001")
EMBED_DIMS = 768
# The model reads at most 2,048 tokens of each input; Devanagari runs at about
# 2.5 characters a token, so 5,000 characters is the whole of a typical page.
EMBED_MAX_CHARS = 5_000
EMBED_BATCH = 100
EMBED_WORKERS = 8
EMBED_TIMEOUT_S = float(os.getenv("SOURCE_SELECTION_EMBED_TIMEOUT_S", "90"))
_EMBED_CACHE_MAX = 6_000          # about 18 MB of float32 vectors

# Opening pages kept from every document that is not kept whole.
HEAD_UNITS = 3
# A document at most this share of the room is kept whole (smallest first),
# while the documents kept whole stay within WHOLE_DOCS_SHARE of it.
SMALL_DOC_SHARE = 0.10
WHOLE_DOCS_SHARE = 0.40
# Pages this short (a page-not-read marker, a blank page) are always kept.
TINY_UNIT_CHARS = 300
# A document without page markers is cut into passages of about this size.
PASSAGE_CHARS = 3_000

# ---------------------------------------------------------------------------
# Text conventions
# ---------------------------------------------------------------------------

_DOC_HEAD_RE = re.compile(r"(?m)^\[(?:Uploaded document — [^\n]*|Pasted context)\][ \t]*$")
_PAGE_RE = re.compile(r"(?m)^--- Pages? (\d+)(?:-(\d+))? ---[ \t]*$")
_GAP_RE = re.compile(r"(?m)^\[… (?:pages? [\d\-–, and]+|a passage) of this document (?:is|are) left out here[^\n]*\][ \t]*\n?")
_HEADER_RE = re.compile(r"(?m)^\[SOURCE SELECTION:[^\n]*\][ \t]*\n?")
_PARA_SPLIT_RE = re.compile(r"\n\s*\n")


@dataclass
class _Unit:
    doc: int
    first: int          # page number (paged) or passage index (unpaged)
    last: int
    text: str
    pinned: bool = False


@dataclass
class _Doc:
    name: str
    head: str           # name line and anything before the first page
    units: list[_Unit] = field(default_factory=list)
    paged: bool = False
    # Highest page named by a gap line of an earlier selection, so a text
    # selected twice still knows the document's last page.
    declared_last: int = 0

    @property
    def chars(self) -> int:
        return len(self.head) + sum(len(u.text) + 2 for u in self.units)

    @property
    def total(self) -> int:
        """Pages (or passages) in the document as sent to this call."""
        if not self.units:
            return 0
        if self.paged:
            return max(max(u.last for u in self.units), self.declared_last)
        return len(self.units)


def _clean(text: str) -> str:
    """The text without this module's own header and gap lines, so a text
    selected once can be selected again (the per-call preflight may trim a
    text the section loop already trimmed)."""
    return _GAP_RE.sub("", _HEADER_RE.sub("", text))


def _passages(body: str, doc: int) -> list[_Unit]:
    """An unpaged text cut into passages of about PASSAGE_CHARS at paragraph
    breaks (or hard cuts, when there are none)."""
    units: list[_Unit] = []
    buf: list[str] = []
    size = 0

    def flush():
        nonlocal buf, size
        if buf:
            i = len(units) + 1
            units.append(_Unit(doc, i, i, "\n\n".join(buf)))
            buf, size = [], 0

    for para in (p.strip() for p in _PARA_SPLIT_RE.split(body)):
        if not para:
            continue
        while len(para) > PASSAGE_CHARS * 2:
            flush()
            i = len(units) + 1
            units.append(_Unit(doc, i, i, para[:PASSAGE_CHARS]))
            para = para[PASSAGE_CHARS:]
        if size and size + len(para) > PASSAGE_CHARS:
            flush()
        buf.append(para)
        size += len(para) + 2
    flush()
    return units


_GAP_PAGES_RE = re.compile(r"^\[… pages? (\d+)(?:-(\d+))? of this document", re.M)


def _split_documents(user_facts: str) -> list[_Doc]:
    text = _HEADER_RE.sub("", user_facts)
    starts = [m.start() for m in _DOC_HEAD_RE.finditer(text)]
    if not starts or starts[0] != 0:
        starts = [0] + starts
    blocks = [text[a:b] for a, b in zip(starts, starts[1:] + [len(text)])]
    docs: list[_Doc] = []
    for block in blocks:
        declared_last = max((int(g.group(2) or g.group(1))
                             for g in _GAP_PAGES_RE.finditer(block)), default=0)
        block = _clean(block)
        if not block.strip():
            continue
        di = len(docs)
        m = _DOC_HEAD_RE.match(block)
        name = (m.group(0)[1:-1].replace("Uploaded document — ", "", 1).strip()
                if m else "the uploaded text")
        pages = list(_PAGE_RE.finditer(block))
        if pages:
            doc = _Doc(name=name, head=block[:pages[0].start()].rstrip(), paged=True,
                       declared_last=declared_last)
            for pm, nxt in zip(pages, pages[1:] + [None]):
                end = nxt.start() if nxt else len(block)
                first = int(pm.group(1))
                last = int(pm.group(2) or first)
                doc.units.append(_Unit(di, first, max(first, last), block[pm.start():end].strip()))
        else:
            head = ""
            body = block
            if m:
                head = block[:m.end()]
                body = block[m.end():]
                # A reading-status line right after the name stays with it.
                nl = body.lstrip("\n")
                if nl.startswith("[READING STATUS:"):
                    end = nl.find("\n")
                    end = len(nl) if end < 0 else end
                    head += "\n" + nl[:end]
                    body = nl[end:]
            doc = _Doc(name=name, head=head.rstrip(), units=_passages(body, di))
        docs.append(doc)
    return docs


def _gap_line(doc: _Doc, first: int, last: int) -> str:
    if doc.paged:
        span = f"page {first}" if first == last else f"pages {first}-{last}"
        verb = "is" if first == last else "are"
        return (f"[… {span} of this document {verb} left out here: the documents "
                f"are too long to send in full. Do not guess what they say. …]")
    return ("[… a passage of this document is left out here: the documents are "
            "too long to send in full. Do not guess what it says. …]")


def _header_line(kept: int, total: int, paged: bool) -> str:
    what = "pages" if paged else "pages or passages"
    return (f"[SOURCE SELECTION: the uploaded documents are too long to send in "
            f"full. Below are {kept:,} of their {total:,} {what}: the opening "
            f"pages of each document and the pages that best match the sections "
            f"being written, word for word and in their original order. Each "
            f"place where pages are left out is marked. Do not state or imply "
            f"that every page was reviewed, and do not guess what the left-out "
            f"pages contain.]")


def _assemble(docs: list[_Doc], keep: set[tuple[int, int]]) -> str:
    out: list[str] = []
    for di, doc in enumerate(docs):
        parts: list[str] = [doc.head] if doc.head else []
        prev_last = 0
        prev_idx = -1
        for ui, u in enumerate(doc.units):
            if (di, ui) not in keep:
                continue
            if doc.paged:
                if u.first > prev_last + 1:
                    parts.append(_gap_line(doc, prev_last + 1, u.first - 1))
            elif ui > prev_idx + 1:
                parts.append(_gap_line(doc, prev_idx + 2, ui))
            parts.append(u.text)
            prev_last = max(prev_last, u.last)
            prev_idx = ui
        if doc.paged and doc.units and prev_last < doc.total:
            parts.append(_gap_line(doc, prev_last + 1, doc.total))
        elif not doc.paged and doc.units and prev_idx < len(doc.units) - 1:
            parts.append(_gap_line(doc, prev_idx + 2, len(doc.units)))
        out.append("\n".join(parts) if doc.paged else "\n\n".join(parts))
    return "\n\n".join(p for p in out if p)


# ---------------------------------------------------------------------------
# Embeddings
# ---------------------------------------------------------------------------

_cache: "OrderedDict[tuple[str, str], object]" = OrderedDict()
_cache_lock = threading.Lock()
_inflight: dict[str, threading.Lock] = {}


def _key(name: str, text: str) -> tuple[str, str]:
    return name, hashlib.sha1(text.encode("utf-8", "replace")).hexdigest()


class GeminiEmbedder:
    """gemini-embedding-001 behind the LangChain embeddings interface
    (embed_documents / embed_query), batched and run in parallel."""

    cache_name = f"gemini:{EMBED_MODEL}:{EMBED_DIMS}"

    def _batch(self, texts: list[str], task_type: str) -> list[list[float]]:
        from google.genai import types
        from core.clients import get_genai_client
        cfg = types.EmbedContentConfig(task_type=task_type,
                                       output_dimensionality=EMBED_DIMS)
        contents = [(t or "").strip()[:EMBED_MAX_CHARS] or "(blank page)" for t in texts]
        last_err: Exception | None = None
        for attempt in range(3):
            try:
                resp = get_genai_client().models.embed_content(
                    model=EMBED_MODEL, contents=contents, config=cfg)
                vecs = [list(e.values) for e in resp.embeddings]
                if len(vecs) != len(contents):
                    raise RuntimeError(f"{len(vecs)} vectors for {len(contents)} texts")
                return vecs
            except Exception as e:  # rate limit or transport: back off, retry
                last_err = e
                time.sleep(2.0 * (attempt + 1))
        raise last_err  # type: ignore[misc]

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        batches = [texts[i:i + EMBED_BATCH] for i in range(0, len(texts), EMBED_BATCH)]
        pool = ThreadPoolExecutor(max_workers=min(EMBED_WORKERS, max(len(batches), 1)))
        try:
            futs = [pool.submit(self._batch, b, "RETRIEVAL_DOCUMENT") for b in batches]
            done, pending = _wait_futures(futs, timeout=EMBED_TIMEOUT_S)
            if pending:
                for f in pending:
                    f.cancel()
                raise TimeoutError(f"embedding took over {EMBED_TIMEOUT_S:.0f}s")
            out: list[list[float]] = []
            for f in futs:
                out.extend(f.result())
            return out
        finally:
            pool.shutdown(wait=False, cancel_futures=True)

    def embed_query(self, text: str) -> list[float]:
        return self._batch([text], "RETRIEVAL_QUERY")[0]


def _embed_units(embed, texts: list[str]):
    """Unit vectors (rows L2-normalised) for ``texts``, from the cache where
    possible. Returns (matrix, cache_state)."""
    import numpy as np
    name = getattr(embed, "cache_name", type(embed).__name__)
    keys = [_key(name, t) for t in texts]
    # Section calls after the first run in parallel on the same upload: the
    # second one waits for the first one's vectors instead of paying for
    # them again.
    batch_key = hashlib.sha1("".join(k[1] for k in keys).encode()).hexdigest()
    with _cache_lock:
        gate = _inflight.setdefault(batch_key, threading.Lock())
    with gate:
        vecs: list = [None] * len(texts)
        with _cache_lock:
            for i, k in enumerate(keys):
                v = _cache.get(k)
                if v is not None:
                    _cache.move_to_end(k)
                    vecs[i] = v
        todo = [i for i, v in enumerate(vecs) if v is None]
        if todo:
            got = embed.embed_documents([texts[i] for i in todo])
            with _cache_lock:
                for i, v in zip(todo, got):
                    arr = np.asarray(v, dtype=np.float32)
                    vecs[i] = arr
                    _cache[keys[i]] = arr
                    while len(_cache) > _EMBED_CACHE_MAX:
                        _cache.popitem(last=False)
    with _cache_lock:
        if _inflight.get(batch_key) is gate and not gate.locked():
            _inflight.pop(batch_key, None)
    mat = np.vstack(vecs) if vecs else np.zeros((0, EMBED_DIMS), dtype=np.float32)
    norms = np.linalg.norm(mat, axis=1, keepdims=True)
    norms[norms == 0] = 1.0
    state = "hit" if not todo else ("miss" if len(todo) == len(texts) else "partial")
    return mat / norms, state


def _spread_order(n: int) -> list[int]:
    """Indices 0..n-1 in an order whose every prefix is spread evenly over
    the range (golden-ratio sequence). Used when embeddings are unavailable:
    better than keeping only the first pages."""
    phi = (math.sqrt(5) - 1) / 2
    return sorted(range(n), key=lambda i: (i * phi) % 1.0)


def clear_cache() -> None:
    with _cache_lock:
        _cache.clear()


# ---------------------------------------------------------------------------
# Selection
# ---------------------------------------------------------------------------

def select_source(user_facts: str, queries: list[str] | str, target_chars: int,
                  *, embed=None) -> tuple[str, dict]:
    """``user_facts`` cut down to about ``target_chars`` (never more), by the
    rules in the module docstring. ``queries`` are what the call is writing
    (the request, the sections); a page's score is its best match against
    any of them. ``embed`` is any object with ``embed_documents`` and
    ``embed_query``; defaults to :class:`GeminiEmbedder`.

    Returns ``(text, info)``. ``info["docs"]`` lists, per document, its
    total pages and the pages kept, for the lawyer's note.
    """
    if isinstance(queries, str):
        queries = [queries]
    queries = [q for q in (q.strip() for q in queries) if q] or ["legal draft"]
    info: dict = {"chars_before": len(user_facts or ""), "target_chars": target_chars,
                  "mode": "whole", "docs": []}
    if not user_facts or len(user_facts) <= target_chars:
        info["chars_after"] = len(user_facts or "")
        return user_facts, info

    docs = _split_documents(user_facts)
    units = [(di, ui) for di, d in enumerate(docs) for ui in range(len(d.units))]
    paged_all = all(d.paged for d in docs if d.units)
    header_room = len(_header_line(10**6, 10**6, paged_all)) + 2
    room = target_chars - header_room - sum(len(d.head) + 2 for d in docs)

    keep: set[tuple[int, int]] = set()
    used = 0

    def take(di: int, ui: int) -> None:
        nonlocal used
        if (di, ui) not in keep:
            keep.add((di, ui))
            used += len(docs[di].units[ui].text) + 2

    # Small documents whole, smallest first.
    whole_used = 0
    whole: set[int] = set()
    for di in sorted(range(len(docs)), key=lambda i: docs[i].chars):
        c = docs[di].chars
        if c <= room * SMALL_DOC_SHARE and whole_used + c <= room * WHOLE_DOCS_SHARE:
            whole.add(di)
            whole_used += c
            for ui in range(len(docs[di].units)):
                take(di, ui)
    # Opening pages, and pages too short to matter.
    for di, d in enumerate(docs):
        if di in whole:
            continue
        for ui, u in enumerate(d.units):
            if ui < HEAD_UNITS or len(u.text) < TINY_UNIT_CHARS:
                if used + len(u.text) + 2 <= room * 0.5 or len(u.text) < TINY_UNIT_CHARS:
                    take(di, ui)
    pinned = set(keep)
    candidates = [k for k in units if k not in keep]

    t0 = time.monotonic()
    order: list[int]
    try:
        import numpy as np
        if embed is None:
            embed = GeminiEmbedder()
        mat, info["embed_cache"] = _embed_units(
            embed, [docs[di].units[ui].text for di, ui in candidates])
        qmat = np.asarray([embed.embed_query(q) for q in queries], dtype=np.float32)
        qn = np.linalg.norm(qmat, axis=1, keepdims=True)
        qn[qn == 0] = 1.0
        scores = (mat @ (qmat / qn).T).max(axis=1) if len(candidates) else np.zeros(0)
        order = [int(i) for i in np.argsort(-scores, kind="stable")]
        info["mode"] = "embedding"
    except Exception as e:
        log.warning("Source selection: embeddings unavailable, spreading the "
                    "pages evenly instead", error=str(e)[:200])
        order = _spread_order(len(candidates))
        info["mode"] = "spread"
        info["embed_error"] = str(e)[:200]
    info["rank_s"] = round(time.monotonic() - t0, 2)

    ranked = [candidates[i] for i in order]
    for di, ui in ranked:
        n = len(docs[di].units[ui].text) + 2
        if used + n <= room:
            take(di, ui)

    def build() -> str:
        kept_total = len(keep)
        body = _assemble(docs, keep)
        return _header_line(kept_total, len(units), paged_all) + "\n\n" + body

    out = build()
    # Gap lines are not counted above; drop the lowest-ranked pages until the
    # text fits.
    dropped = [k for k in reversed(ranked) if k in keep and k not in pinned]
    while len(out) > target_chars and dropped:
        batch = max(1, (len(out) - target_chars) // 2_000 + 1)
        for k in dropped[:batch]:
            keep.discard(k)
        dropped = dropped[batch:]
        out = build()
    if len(out) > target_chars:
        # Only pinned material left and it still does not fit (a single
        # enormous document head): a hard cut is the last resort.
        out = out[:target_chars]
        info["hard_cut"] = True

    for di, d in enumerate(docs):
        kept_units = [d.units[ui] for ui in range(len(d.units)) if (di, ui) in keep]
        if d.paged:
            kept = sorted({p for u in kept_units for p in range(u.first, u.last + 1)})
            # Pages with text: a blank page is not in the text, so it is
            # neither used nor left out.
            present = sorted({p for u in d.units for p in range(u.first, u.last + 1)})
        else:
            kept = sorted(u.first for u in kept_units)
            present = list(range(1, len(d.units) + 1))
        info["docs"].append({"name": d.name, "paged": d.paged, "total": d.total,
                             "kept": kept, "present": present, "whole": di in whole})
    info.update(chars_after=len(out), units_total=len(units), units_kept=len(keep),
                units_pinned=len(pinned))
    return out, info


# ---------------------------------------------------------------------------
# Recording, for the lawyer's note
# ---------------------------------------------------------------------------
#
# The drafting node opens a holder before it generates; every selection made
# while it runs (section calls, single pass, repairs, in threads too) is added
# to it. A mutable holder, as with core.audit_status: tasks and threads get a
# COPY of the context, so only a shared object carries the record back.

_RECORD: ContextVar[dict | None] = ContextVar("source_selection_record", default=None)


def start_record() -> dict:
    holder: dict = {"selections": []}
    _RECORD.set(holder)
    return holder


def record(info: dict) -> None:
    holder = _RECORD.get()
    if holder is not None and info.get("mode") not in (None, "whole"):
        holder["selections"].append(info)


NOTE_LEAD = "**Drafted from selected pages.**"
_MAX_RANGES = 10


def _ranges_text(pages: list[int]) -> str:
    rng = page_ranges(pages).split(", ")
    if len(rng) <= _MAX_RANGES:
        return ", ".join(rng)
    return ", ".join(rng[:_MAX_RANGES]) + f" and {len(rng) - _MAX_RANGES} more ranges"


def selection_note(holder: dict | None) -> str:
    """The note a draft opens with when any call drafted from selected pages.
    Empty when none did."""
    sels = (holder or {}).get("selections") or []
    if not sels:
        return ""
    per_doc: "OrderedDict[str, dict]" = OrderedDict()
    for s in sels:
        for d in s.get("docs", []):
            agg = per_doc.setdefault(d["name"], {"paged": d["paged"], "present": set(),
                                                 "used": set()})
            agg["present"].update(d.get("present") or range(1, d["total"] + 1))
            agg["used"].update(d["kept"])
    clauses: list[str] = []
    for name, a in per_doc.items():
        total = len(a["present"])
        if not total:
            continue
        unused = sorted(a["present"] - a["used"])
        if not unused:
            continue
        what = "pages" if a["paged"] else "passages"
        clause = f"\"{name}\": {total - len(unused):,} of {total:,} {what} used"
        if a["paged"]:
            clause += f"; no part of this draft used {'page' if len(unused) == 1 else 'pages'} {_ranges_text(unused)}"
        clauses.append(clause)
    several = len(sels) > 1
    how = ("each part of this draft was written from the pages that best match "
           "it" if several else "this draft was written from the pages that best "
           "match the request")
    lead = (f"> ⚠ {NOTE_LEAD} The documents are too long for the drafting model "
            f"to read in one go, so {how}, plus the opening pages of every "
            f"document. Pages were used word for word; none was summarised. ")
    if clauses:
        body = (". ".join(clauses) + ". Check those pages for anything the draft "
                "should mention, or ask for a draft on a narrower point so the "
                "pages that matter to it are used.")
    else:
        body = ("Every page was used by at least one part of the draft, but no "
                "single part saw all of them.")
    return lead + body + "\n\n---\n\n"


_NOTE_BLOCK_RE = re.compile(
    r"(?m)^[ \t]*>[ \t]*(?:⚠[ \t]*)?" + re.escape(NOTE_LEAD) + r"[^\n]*(?:\n|\Z)"
    r"(?:[ \t]*>[^\n]*(?:\n|\Z))*"
    r"(?:[ \t]*\n)*"
    r"(?:[ \t]*-{3,}[ \t]*(?:\n|\Z))?"
    r"(?:[ \t]*\n)*"
)


def strip_selection_note(md: str) -> str:
    return _NOTE_BLOCK_RE.sub("", md or "")


def extract_selection_note(md: str) -> str:
    """The selected-pages note ``md`` carries ("" if none), so an edit of a
    draft keeps it: the draft is still built on those pages."""
    m = _NOTE_BLOCK_RE.search(md or "")
    return m.group(0) if m else ""


def with_selection_note(md: str, holder: dict | None, *, carried: str = "") -> str:
    """``md`` opening with the note for this turn's selections, or with the
    note ``carried`` over from the draft it edits when this turn selected
    nothing."""
    note = selection_note(holder) or carried
    return note + strip_selection_note(md)
