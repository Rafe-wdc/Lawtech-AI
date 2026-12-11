"""Paragraphs of a judgment's full text (core/judgment_paragraphs.py).

The fixtures are two real judgments, as judgements_v2 / supreme_court_judgement
store them:
- tests/fixtures/judgments/bombay_HCBM010262992025_2025-11-25_8.txt: Ramesh
  Niwas Co-op. Hsg. Soc. v. Divisional Joint Registrar (Bombay HC, WP 6822 of
  2025, 25 Nov 2025): numbers alone on their line ("1.\\nThe petitioner").
- tests/fixtures/judgments/sc_39194.txt: Satinder Singh Bhasin v. Government
  of NCT of Delhi (Supreme Court, 6 Nov 2019): words separated by U+00A0.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from core.judgment_paragraphs import HEAD_ID, numbered_text, split_paragraphs

FIX = Path(__file__).parent / "fixtures" / "judgments"


def _read(name: str) -> str:
    return (FIX / name).read_text(encoding="utf-8")


RAMESH = _read("bombay_HCBM010262992025_2025-11-25_8.txt")
SC = _read("sc_39194.txt")


@pytest.mark.parametrize("text, ids", [
    (RAMESH, [HEAD_ID] + [str(n) for n in range(1, 19)]),
    (SC, [HEAD_ID] + [str(n) for n in range(1, 18)]),
])
def test_real_judgments_use_their_own_paragraph_numbers(text, ids):
    paras = split_paragraphs(text)
    assert [p.id for p in paras] == ids
    # nothing is cut: the paragraphs are the whole text, in order
    assert "".join(p.text for p in paras) == text
    assert all(text[p.start:p.end] == p.text for p in paras)


def test_a_wrapped_line_starting_with_a_number_stays_in_its_paragraph():
    # real: "... in favour of respondent No. \n3. On 6 March 2023, the petitioner-society declined ..."
    p3 = next(p for p in split_paragraphs(RAMESH) if p.id == "3")
    assert "3. On 6 March 2023, the petitioner-society declined" in p3.text
    assert p3.text.startswith("3.\nRespondents 3 to 5 submitted")


def test_operative_paragraphs_are_where_the_judgment_puts_them():
    paras = {p.id: p.text for p in split_paragraphs(RAMESH)}
    assert "Mumbai is set aside" in paras["16"] and "No order as to costs" in paras["18"]
    assert "CORAM" in paras[HEAD_ID]


@pytest.mark.parametrize("text, ids", [
    ("1. The petitioner seeks bail.\n2. Heard. The application is allowed.", ["1", "2"]),
    ("ORDER\n[1] Heard learned advocates.\n[2] Rule is made absolute.", [HEAD_ID, "1", "2"]),
    ("1.00. Present application under section 389 Cr.P.C.\n2.00. Heard. Allowed.", ["1", "2"]),
    ("1) Heard.\n2) Dismissed.", ["1", "2"]),
    ("1. Leave granted.\n2. Allowed.\nKURIAN, J. (dissenting)\n1. I differ.\n2. Dismissed.", ["1", "2", "1#2", "2#2"]),
    ("1.1 A sub-paragraph is not a paragraph.\n1/8 is a page counter.\nNo numbers here.", ["s1"]),
])
def test_numbering_shapes(text, ids):
    assert [p.id for p in split_paragraphs(text)] == ids


def test_no_numbering_splits_at_blank_lines():
    text = "IN THE HIGH COURT OF KERALA\n\nHeard both sides.\n\nThe petition is disposed of."
    assert [p.id for p in split_paragraphs(text)] == ["s1", "s2", "s3"]
    assert "".join(p.text for p in split_paragraphs(text)) == text


def test_long_text_without_blank_lines_splits_at_line_breaks():
    text = "\n".join(f"line {i} of an OCR layout with short lines only" for i in range(200))
    paras = split_paragraphs(text)
    assert len(paras) > 3 and paras[0].id == "s1"
    assert "".join(p.text for p in paras) == text
    assert split_paragraphs(text) == paras          # the same text always gives the same ids


def test_windows_line_endings_keep_the_numbering():
    assert [p.id for p in split_paragraphs("ORDER\r\n1.\r\nHeard.\r\n2.\r\nAllowed.\r\n")] == [HEAD_ID, "1", "2"]


def test_empty_text_has_no_paragraphs():
    assert split_paragraphs("") == [] and split_paragraphs("  \n ") == [] and split_paragraphs(None) == []


def test_numbered_text_marks_every_paragraph_and_keeps_the_end():
    out = numbered_text(RAMESH)
    assert out.startswith("[¶head] ") and "[¶18] 18.\nNo order as to costs." in out
    assert out.endswith(RAMESH[-40:])
