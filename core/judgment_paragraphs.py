"""A judgment's full text, split into paragraphs that evidence can point to.

Nothing is cut from the start or the end: the facts table quotes the
judgment, so every paragraph must be there.

Paragraph ids are the judgment's own numbers where it has them ("1.",
"12)", "[3]", Gujarat's "1.00."), taken in sequence from 1. A second run of
numbers starting again at 1 (a separate opinion, or a second judgment in the
same PDF) gets ids "1#2", "2#2", .... The text before the first numbered
paragraph is "head". A judgment without its own numbering is split at blank
lines into "s1", "s2", ...; a long text without blank lines (OCR layouts) is
split at the line break nearest every ~1,000 characters. The ids depend
only on the text, so the same text always gives the same ids.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

# A numbered paragraph at the start of a line: "1. The", "12) The", "[3] Heard",
# "1.00. Present" (Gujarat), or the number alone on its line ("1.\nThe
# petitioner", as Bombay and Supreme Court texts print it). "1.1 The" (a
# sub-paragraph) and "1/8" (a page counter) do not match.
_NUMBERED_RE = re.compile(
    r"(?m)^[ \t\xa0]*(?:\[(\d{1,3})\]|(\d{1,3})(?:\.0{1,2})?[ \t]*[.)])"
    r"(?:[ \t\xa0]+|[ \t\xa0\r]*\n[ \t\xa0]*)(?=\S)")
_BLANK_LINE_RE = re.compile(r"\r?\n[ \t\xa0\r]*\n")
MIN_NUMBERED = 2                 # fewer accepted numbers than this: no own numbering
WINDOW_CHARS = 1000
HEAD_ID = "head"


@dataclass(frozen=True)
class Paragraph:
    id: str
    start: int                   # offsets into the original text
    end: int
    text: str


def _numbered_starts(text: str) -> list[tuple[int, str]]:
    """(offset, id) of the paragraphs the judgment numbers itself, in order."""
    out: list[tuple[int, str]] = []
    expected, run = 1, 1
    for m in _NUMBERED_RE.finditer(text):
        n = int(m.group(1) or m.group(2))
        if n == expected:
            out.append((m.start(), str(n) if run == 1 else f"{n}#{run}"))
            expected += 1
        elif n == 1 and expected > MIN_NUMBERED:      # numbering starts again
            run += 1
            out.append((m.start(), f"1#{run}"))
            expected = 2
    return out


def _fallback_starts(text: str) -> list[tuple[int, str]]:
    starts = [0] + [m.end() for m in _BLANK_LINE_RE.finditer(text)]
    if len(starts) < 3 and len(text) > 3 * WINDOW_CHARS:
        starts, pos = [0], 0
        while pos + WINDOW_CHARS < len(text):
            cut = text.find("\n", pos + WINDOW_CHARS)
            if cut == -1:
                break
            starts.append(cut + 1)
            pos = cut + 1
    starts = sorted(set(s for s in starts if s < len(text)))
    return [(s, f"s{i}") for i, s in enumerate(starts, 1)]


def split_paragraphs(text: str | None) -> list[Paragraph]:
    """The whole text as consecutive paragraphs (see module doc)."""
    text = text or ""
    if not text.strip():
        return []
    starts = _numbered_starts(text)
    if len(starts) < MIN_NUMBERED:
        starts = _fallback_starts(text)
    elif starts[0][0] > 0 and text[: starts[0][0]].strip():
        starts = [(0, HEAD_ID)] + starts
    elif starts[0][0] > 0:
        starts[0] = (0, starts[0][1])                 # only whitespace before paragraph 1
    out = []
    for i, (start, pid) in enumerate(starts):
        end = starts[i + 1][0] if i + 1 < len(starts) else len(text)
        out.append(Paragraph(pid, start, end, text[start:end]))
    return out


def numbered_text(text: str | None) -> str:
    """The full text with a "[¶id]" marker before each paragraph, for an
    extractor that must cite paragraph ids. Nothing is cut."""
    return "".join(f"[¶{p.id}] {p.text}" for p in split_paragraphs(text))
