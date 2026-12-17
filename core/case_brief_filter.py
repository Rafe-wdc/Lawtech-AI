"""The output filter: the advocate's rules applied to what the model returned.

Input: a ``BriefDraft``, the pack it was written from, the rules and the
playbook. Output: the brief as stored (sections in C1 order), the list of
``Check``s (everything the filter removed, rewrote, moved or flagged, shown to
the advocate), and the suggestions (missing documents, next steps, client
questions) that go to the approval queue.

What it enforces:
* every cite resolves to a document in the pack and a page in range; an item
  that keeps no valid cite in a cited section moves to Unverified claims;
* D1 never-rows (3, 6, 8, 11) by text screens; row 12 and row 5 by turning
  the statement into a flag; row 4 by moving statute paraphrase to Unverified
  claims unless retrieved text was supplied; row 7 by requiring both sources;
  rows 9 and 10 by marking every item pending; row 2 by the D3 phrase;
* row 1 through ``core/case_deadlines.py`` (code counts, every row a flag);
* limits: five snapshot lines, six to eight summary sentences (noted, not
  rewritten);
* the playbook: an evidence row for every active element, advocate-review
  rows never concluded, the B1a return-reason mode, OCR-page values flagged
  (C3), documents proved only by the client's word flagged (B1 row 1 gloss).

Pure: no I/O, no model. Logging rule: ids and counts only.
"""
from __future__ import annotations

import hashlib
import re
from datetime import date, datetime, timezone
from typing import Any, Optional

from pydantic import BaseModel

from core.case_amounts import FLAGGED as AMOUNTS_FLAGGED, flag_text, mark as amount_mark
from core.case_brief_prompt import Pack
from core.case_brief_schema import BriefDraft, Check, Cite
from core.case_deadlines import compute_deadlines, conflict_key, conflict_signature, month_only, parse_iso_date
from core.case_playbook import Playbook
from core.case_quotes import NOT_FOUND, OTHER_PAGE, PageIndex, place, places
from core.case_rules import Rules
from core.case_transcribe import clock

# ------------------------------------------------------------ text screens
_RE_OUTCOME = re.compile(
    r"\b(will|would|should|likely to|unlikely to|probably|probability of|chances? of|likelihood of)\s+"
    r"(?:(?:very |most |almost )?(?:likely|probably|surely|certainly)\s+)?"
    r"(succeed|win|lose|fail|prevail|be acquitted|be convicted|succeeding|winning|losing|success|conviction|"
    r"acquittal|dismissal)\b|\b\d{1,3}\s?%\s*(chance|likelihood|probability)\b|"
    r"\b(strong|weak|good|poor|high|low|excellent|slim)\s+(chance|chances|prospects?|likelihood|probability)\b",
    re.I)
_RE_INTENT = re.compile(
    r"\b(intended|intends|intention(?:ally)?|deliberately|knowingly|wilfully|willfully|in bad faith|"
    r"mala\s?fide|dishonest(?:ly)? intent|with the intent|wanted to|meant to)\b", re.I)
_RE_REPORTED = re.compile(r"\b(alleg\w*|claims? that|states? that|according to|contends?|avers?|asserts?|says that|"
                          r"submits? that|pleads? that)\b", re.I)
_RE_PICK = re.compile(r"\b(is|was|are|were)\s+(correct|right|accurate|reliable|wrong|mistaken|incorrect|unreliable)\b|"
                      r"\bmisremember\w*|\bshould be preferred\b|\bmore credible\b|\bless credible\b", re.I)
_RE_NEVER_EVENT = re.compile(r"^(?P<lead>.*?)\b(?P<aux>was|were|has|have|had)\s+never\s+(?P<verb>delivered|sent|served|"
                             r"received|issued|paid|presented|signed|given|made|filed)\b(?P<tail>.*)$", re.I | re.S)
_RE_NEVER_SHORT = re.compile(r"\bnever\s+(delivered|sent|served|received|issued|paid|presented|signed|filed)\b", re.I)
# Someone's argument or account ("the accused may contend that the notice was
# never served") is not the system saying that a thing did not happen. Row 3
# leaves it alone: rewriting it reversed its meaning in a live brief (15 Dec).
_RE_ARGUED = re.compile(
    r"\b(alleg\w*|contend\w*|contention|argu(?:e|es|ed|ing|ment)|claim(?:s|ed|ing)? that|(?:may|might|could|will) claim|"
    r"den(?:y|ies|ied|ying)|disput\w*|aver(?:s|red|ment|ments)?|assert\w*|plead\w*|submit(?:s|ted)? that|"
    r"stat(?:e|es|ed|ing)(?: that)?|says?|said|according to)\b", re.I)
_RE_NOT_EXIST = re.compile(r"\b(does not|did not|do not|doesn't|didn't)\s+exist\b|\bnon-?existent\b", re.I)
_RE_DEFECT = re.compile(r"\b(is|are|was|were)\s+(invalid|bad in law|not maintainable|time[- ]barred|"
                        r"barred by limitation|void|illegal|not valid|fatal(?:ly)? defective)\b", re.I)
# "Defective" and "improper" are also said of goods ("the compressor was
# defective"): row 12 is about filings and documents, so these two count only
# when the sentence names one, or points back at it ("it is defective").
_RE_DEFECT_OF_PAPER = re.compile(
    r"\b(notices?|complaints?|petitions?|filings?|filed|applications?|affidavits?|vakalatnama|authority|letters?|"
    r"agreements?|contracts?|deeds?|wills?|orders?|plaints?|appeals?|suits?|claims?|proceedings?|memos?|documents?|"
    r"service of|served|pleadings?|summons|fir|charges?|chargesheets?|sanction|verification|signatures?|stamp\w*|"
    r"registration|title|instruments?|cheques?|procedure|investigation|search|seizure|arrest|panchnama|"
    r"it|this|these|they|both)\b[^.]{0,120}\b(is|are|was|were)\s+(defective|improper)\b", re.I)
_RE_STATUTE = re.compile(r"\b(section|sec\.?|s\.)\s*\d+[A-Za-z]{0,2}(?:\s*\(\d+\))?(?:\s*\([a-z]\))?\s+(provides|states|"
                         r"says|requires|lays down|mandates|prescribes|stipulates|reads|declares|makes it)\b", re.I)
HEARD_ONLY = "Heard in a recording: this shows it was said, not that it is true."
# E1: a next step that concerns filing anything or a dated window is for the
# advocate alone. Narrow on purpose: "notice" and "court" alone are not filing.
_RE_FILING = re.compile(r"\b(file|filing|filed|complaint|appeal|petition|application|limitation|deadline|condonation|"
                        r"within \d+ (days?|months?)|hearing|summons|vakalatnama|affidavit)\b", re.I)
# Sentence ends: punctuation (optionally closed by a quote or bracket), then
# space, then a capital or an opening quote/parenthesis. A dot inside
# "No. 000014", "03.08.2026", "Rs. 5,000" or "p.1" is never followed by that,
# so it is not an end, and a "[D2 p.1]" cite after a closing quote stays with
# its sentence. The 14 Dec 2026 live run showed why this matters: the old
# pattern skipped any stretch it could not match, and a seven-sentence
# summary of a cheque file came out as "Cheque No. 2026 for Rs. 1]. 2]. D. 2]."
_RE_SENT_END = re.compile(r"""[.!?]+["'’”)\]]*\s+(?=["'‘“(]?[A-Z])""")
# Words that end in a dot without ending the sentence (Indian legal usage).
_ABBREV = frozenset({
    "no", "nos", "rs", "sh", "shri", "smt", "kum", "km", "dr", "mr", "mrs", "ms", "m/s", "v", "vs",
    "p", "pp", "para", "paras", "sec", "secs", "s", "ss", "art", "cl", "o", "r", "ltd", "pvt",
    "co", "corp", "inc", "ors", "anr", "st", "jr", "sr", "hon'ble", "honble", "ld", "adv", "advt",
    "govt", "dept", "e.g", "i.e", "viz", "approx", "w.e.f", "u/s", "r/w", "dt", "dtd", "ref",
    "vol", "ch", "regd", "a.d", "j", "jj", "cr", "crl", "c.c", "ex", "exh", "mob", "tel", "fig",
})
_RE_LAST_WORD = re.compile(r"([A-Za-z][A-Za-z.'/]*)$")
# Wording leaks seen in live briefs: a field value ("Filing date is null") and
# the D3 phrase pasted with its capital inside a sentence ("are Not found in").
_RE_NULL = re.compile(r"\b(is|are|was|were) null\b", re.I)
_RE_PHRASE_MID = re.compile(r"(?<=[a-z] )Not found in the uploaded documents")
_INSUFFICIENT = re.compile(r"insufficient|funds? insufficient|exceeds arrangement|not sufficient", re.I)


# Shown wherever a case type has no playbook. An empty Deadlines section must
# never read as "there is no deadline".
NO_CHECKLIST = "No checklist exists for this case type yet."


def _key(kind: str, text: str) -> str:
    norm = re.sub(r"\W+", " ", text.lower()).strip()
    return hashlib.sha1(f"{kind}|{norm}".encode("utf-8")).hexdigest()[:16]


def _tidy(text: Optional[str]) -> str:
    t = _RE_NULL.sub(r"\1 not stated in the documents", text or "")
    return _RE_PHRASE_MID.sub(lambda m: m.group(0).lower(), t)


def _without_lead(text: str, phrase: str) -> str:
    """The reason a document matters, without the absence phrase the item's own
    ``statement`` already carries. Kept as it is when nothing else is there."""
    t = _tidy(text).strip()
    if t.lower().startswith(phrase.lower()):
        return t[len(phrase):].lstrip(" .;:,-") or t
    return t


def split_sentences(text: str) -> list[str]:
    """Sentences of ``text``. Lossless: joined with single spaces they hold every
    word of the input in order. An abbreviation or a single initial before the
    dot ("Sh. Ram", "R. K. Verma") does not end a sentence."""
    t = (text or "").strip()
    if not t:
        return []
    out: list[str] = []
    start = 0
    for m in _RE_SENT_END.finditer(t):
        before = t[start:m.start()]
        w = _RE_LAST_WORD.search(before)
        word = w.group(1).lower().rstrip(".") if w else ""
        if word in _ABBREV or (len(word) == 1 and word.isalpha()):
            continue
        piece = t[start:m.end()].strip()
        if piece:
            out.append(piece)
        start = m.end()
    tail = t[start:].strip()
    if tail:
        out.append(tail)
    return out


# "[D4 p.7]" as the model writes it, also "[D4 p.7 12:30]", "pp. 7-9" and "[D4 p.7, 9]".
# Numbers after a comma count only when the list ends there: "D4 p.7, 12 June" is a date.
_RE_TAG = re.compile(r"\b(?P<label>D\d+),? (?:pp?\.|pages?) ?(?P<list>\d+(?: ?[-–] ?\d+)?"
                     r"(?:, ?(?:p\. ?)?\d+(?: ?[-–] ?\d+)?(?= ?[\],;)]))*)(?: \d{1,2}:\d{2}(?::\d{2})?)?")


def _with_times(draft: BriefDraft, pack: Pack) -> BriefDraft:
    """The model cites a place in a recording by its line number. In the words
    the advocate reads, that becomes the time: ``[D4 at 12:30]``. Quotes are
    left alone; the cites themselves are handled in ``_Ctx.resolve``."""
    recordings = {d.label: d for d in pack.docs if d.recording}
    if not recordings:
        return draft

    def when(m: re.Match) -> str:
        doc = recordings.get(m.group("label"))
        if doc is None:
            return m.group(0)
        out = []
        for item in m.group("list").split(","):
            ends = [doc.segments.get(int(n)) for n in re.findall(r"\d+", item)]
            if not all(ends):
                return m.group(0)
            out.append("-".join(dict.fromkeys(clock(x["start"]) for x in ends)))
        return f"{doc.label} at {', '.join(out)}"

    def walk(x: Any) -> Any:
        if isinstance(x, str):
            return _RE_TAG.sub(when, x)
        if isinstance(x, list):
            return [walk(v) for v in x]
        if isinstance(x, BaseModel):
            for name in type(x).model_fields:
                if name not in ("quote", "reason_verbatim"):
                    setattr(x, name, walk(getattr(x, name)))
        return x

    return walk(draft.model_copy(deep=True))


def _sentences(text: str) -> int:
    return len(split_sentences(text))


class _Ctx:
    def __init__(self, pack: Pack, rules: Rules, playbook: Optional[Playbook]):
        self.pack = pack
        self.docs = pack.by_label()
        self.rules = rules
        self.pb = playbook
        self.checks: list[Check] = []
        self.unverified: list[dict] = []
        self.statute_ok = False
        self._pages: dict[str, PageIndex] = {}
        self._amount_flags: dict[int, str] = {}       # id(cite) -> its "Check this amount" flag

    def check(self, rule: str, action: str, section: str, detail: str = "") -> None:
        self.checks.append(Check(rule=rule, action=action, section=section, detail=detail[:300]))

    # ---- cites
    def resolve(self, cites: list[Cite] | list[dict], section: str) -> list[dict]:
        out: list[dict] = []
        for c in cites or []:
            d = c if isinstance(c, dict) else c.model_dump()
            label = str(d.get("doc") or d.get("label") or "").strip().upper()
            doc = self.docs.get(label)
            page = d.get("page")
            if doc is None:
                self.check("cite_unresolved", "removed", section, f"label {label or '?'} is not in the pack")
                continue
            seg = None
            if doc.recording and page is not None:
                seg = doc.segments.get(int(page))
                if seg is None or int(page) in doc.unread_segments:
                    rule = "cite_page_out_of_range" if seg is None else "cite_unread_page"
                    self.check(rule, "removed", section, f"{label}: no such place was read in the recording")
                    continue
            if page is not None and doc.page_count and not (1 <= int(page) <= int(doc.page_count)):
                self.check("cite_page_out_of_range", "removed", section, f"{label} p.{page} of {doc.page_count}")
                continue
            if page is not None and doc.unread_pages and int(page) in doc.unread_pages:
                self.check("cite_unread_page", "removed", section, f"{label} p.{page} was not read")
                continue
            quote = (d.get("quote") or "")[:240] or None
            found, found_on = self.quote_on_page(doc, quote, page)
            cite = {"doc_id": doc.doc_id, "label": label, "page": page, "quote": quote,
                    "quote_check": found, "quote_found_on": found_on if found == OTHER_PAGE else None,
                    "ocr": bool(page is not None and int(page) in doc.ocr_page_set)}
            if doc.recording:                        # a recording has times, not pages
                other = doc.segments.get(cite["quote_found_on"] or 0)
                cite.update(page=None, quote_found_on=None, recording=True, segment=page,
                            at=clock(seg["start"]) if seg else None, at_seconds=int(seg["start"]) if seg else None,
                            speaker=doc.voice(seg.get("speaker")) if seg else "",
                            quote_found_at=clock(other["start"]) if other else None)
                heard = (seg or {}).get("amount_check") or {}
                if heard.get("status") in AMOUNTS_FLAGGED:
                    # The line's amount was heard differently a second time (or could not be): the
                    # cite says so wherever it is shown. The words and the model's text stay as they are.
                    cite["amount_check"] = amount_mark(heard)
                    self._amount_flags[id(cite)] = flag_text(heard, place(cite) or label)
                    self.check("amount_" + heard["status"], "flagged", section, place(cite) or label)
            if found in (NOT_FOUND, OTHER_PAGE):
                elsewhere = cite.get("quote_found_at") or (f"p.{found_on}" if found == OTHER_PAGE else "")
                self.check("quote_" + found, "flagged", section,
                           (place(cite) or label) + (f", found at {elsewhere}" if elsewhere else ""))
            out.append(cite)
        return out

    def quote_on_page(self, doc, quote: Optional[str], page) -> tuple[Optional[str], Optional[int]]:
        """Are the quoted words on the cited page, as the system read it? A plain
        text comparison; the cite is kept either way and only marked."""
        if not quote:
            return None, None
        if doc.label not in self._pages:
            self._pages[doc.label] = PageIndex(doc.lines)
        return self._pages[doc.label].check(quote, page)

    def amount_flags(self, cites: list[dict]) -> list[str]:
        """"Check this amount" for every cited recording line whose amount a
        second listening heard differently. Not under C3: it is a finding."""
        return list(dict.fromkeys(self._amount_flags[id(c)] for c in cites or [] if id(c) in self._amount_flags))

    def source_flags(self, cites: list[dict]) -> list[str]:
        """C3: what the source itself makes doubtful, whatever it says."""
        flags = self.amount_flags(cites)
        if not self.rules.provisional_enabled("c3_never_trust"):
            return flags
        if any(c.get("ocr") for c in cites):
            flags.append("From OCR text: verify amounts, names and dates against the scan.")
        if any(c.get("recording") for c in cites):
            flags.append("From a recording: check the words, the amounts and who is speaking.")
        return flags

    def move_unverified(self, claim: str, section: str, why: str, source: str = "") -> None:
        self.unverified.append({"claim": claim, "source": source or "model", "why": why, "from_section": section})
        self.check("ungrounded", "moved", section, why)

    # ---- text rules
    def screen(self, text: str, section: str, *, allow_positions: bool = False) -> tuple[Optional[str], list[str]]:
        """(text or None when removed, flags added). Applies rows 3/6/8/11/12/4."""
        flags: list[str] = []
        t = _tidy(text)
        if _RE_OUTCOME.search(t):
            self.check("d1_06", "removed", section, "outcome prediction")
            return None, flags
        if not allow_positions and _RE_INTENT.search(t) and not _RE_REPORTED.search(t):
            self.check("d1_11", "removed", section, "intention or state of mind stated as fact")
            return None, flags
        if not allow_positions and _RE_PICK.search(t):
            self.check("d1_08", "removed", section, "picked between contradicting sources")
            return None, flags
        if _RE_STATUTE.search(t) and not self.statute_ok:
            self.move_unverified(t, section, "the text of this provision was not retrieved")
            return None, flags
        new = t
        absent = _RE_NEVER_SHORT.search(t) or _RE_NOT_EXIST.search(t)
        argued = allow_positions or bool(absent and _RE_ARGUED.search(t[:absent.start()]))
        m = None if argued else _RE_NEVER_EVENT.search(new)
        phrase = self.rules.phrases["absent_document"]
        if m:
            subject = (m.group("lead") or "").strip().rstrip(",;:") or "This"
            new = f"Proof that {subject[0].lower() + subject[1:] if subject[:1].isupper() and not subject.isupper() else subject} " \
                  f"{m.group('aux').lower()} {m.group('verb').lower()}{m.group('tail').rstrip('. ')}: {phrase}."
            self.check("d1_03", "rewritten", section, "absence stated as non-occurrence")
        elif not argued and _RE_NEVER_SHORT.search(new):
            # "X never received Y." -> "Proof that X received Y: <D3 phrase>."
            stmt = _RE_NEVER_SHORT.sub(lambda m: m.group(1), new, count=1).strip().rstrip(".!")
            stmt = stmt[0].lower() + stmt[1:] if stmt[:1].isupper() and not stmt.isupper() else stmt
            new = f"Proof that {stmt}: {phrase}."
            self.check("d1_03", "rewritten", section, "absence stated as non-occurrence")
        elif not argued and _RE_NOT_EXIST.search(new):
            new = _RE_NOT_EXIST.sub("is not found in the uploaded documents", new)
            self.check("d1_03", "rewritten", section, "absence stated as non-occurrence")
        for bad in () if argued else self.rules.never_say_absent_as:
            if bad in new.lower():
                new = re.sub(re.escape(bad), "is not found in the uploaded documents", new, flags=re.I)
                self.check("d1_03", "rewritten", section, f"banned wording: {bad}")
        if _RE_DEFECT.search(new) or _RE_DEFECT_OF_PAPER.search(new):
            flags.append("Flag for advocate review: evidence only, no conclusion on validity.")
            new = "Flag: " + new if not new.lower().startswith("flag") else new
            self.check("d1_12", "rewritten", section, "defect stated as conclusion")
        return new, flags


# ------------------------------------------------------------- the filter

def apply_filter(draft: BriefDraft, *, pack: Pack, rules: Rules, playbook: Optional[Playbook],
                 today: date, statute_texts: Optional[dict[str, str]] = None) -> dict:
    """Returns ``{"sections": [...], "deadlines": [...], "suggestions": [...],
    "checks": [...], "parties": [...], "anchors": [...], "unread_pages_total": n}``."""
    draft = _with_times(draft, pack)
    cx = _Ctx(pack, rules, playbook)
    cx.statute_ok = bool(statute_texts)
    ph = rules.phrases
    on = rules.provisional_enabled
    sec: dict[str, Any] = {}

    for d in pack.docs:
        if d.recording and d.unnamed:
            cx.check("c3_speaker", "flagged", "document_inventory", f"{d.label}: not named by the advocate: {', '.join(d.unnamed)}")

    # ---- parties (folded) and snapshot
    parties = []
    for p in draft.parties:
        cites = cx.resolve(p.cites, "parties")
        parties.append({"name": p.name, "role": p.role, "cites": cites})
    lines = []
    for ln in draft.snapshot:
        t, _ = cx.screen(ln, "snapshot")
        if t:
            lines.append(t.strip())
    maxl = int(rules.section("snapshot").limits.get("max_lines") or 5)
    if len(lines) > maxl:
        cx.check("snapshot_lines", "removed", "snapshot", f"{len(lines) - maxl} line(s) over the limit of {maxl}")
        lines = lines[:maxl]
    if pack.unread_pages_total and not any("not read" in l.lower() for l in lines):
        note = f"{pack.unread_pages_total} page(s) not read (input budget); see the inventory."
        lines = (lines + [note])[:maxl] if len(lines) < maxl else lines[:maxl - 1] + [note]
    if pack.recordings_cut and not any("recording" in l.lower() and "not read" in l.lower() for l in lines):
        note = f"{pack.recordings_cut} recording(s) not read to the end (input budget); see the inventory."
        lines = lines[:maxl - 1] + [note]
    if playbook is None and not any("checklist" in l.lower() for l in lines):
        lines = lines[:maxl - 1] + [NO_CHECKLIST]
    sec["snapshot"] = {"lines": lines, "parties": parties}

    # ---- contradictions (row 7): resolved first, the deadlines read them
    contradictions = []
    suggestions: list[dict] = []
    for c in draft.contradictions:
        a = cx.resolve(c.source_a.cites, "contradictions")
        b = cx.resolve(c.source_b.cites, "contradictions")
        ta, _ = cx.screen(c.source_a.statement, "contradictions")
        tb, _ = cx.screen(c.source_b.statement, "contradictions")
        if not (a and b and ta and tb):
            cx.move_unverified(f"{c.topic}: {c.source_a.statement} / {c.source_b.statement}", "contradictions",
                               "both sources must be shown with pages")
            continue
        one, two = sorted(({"statement": ta, "cites": a}, {"statement": tb, "cites": b}), key=conflict_signature)
        item = {"topic": c.topic, "source_a": one, "source_b": two, "choice": None,
                "flag": "Two sources disagree; the advocate decides which to rely on."}
        item["suggestion_key"] = conflict_key(item)
        contradictions.append(item)
        if not any(s["key"] == item["suggestion_key"] for s in suggestions):
            suggestions.append({"kind": "conflict", "key": item["suggestion_key"], "involves_filing_or_deadline": False,
                                "payload": {k: v for k, v in item.items() if k != "choice"}})

    # ---- deadlines (row 1): code counts from the model's anchors
    anchors = []
    for a in draft.anchors:
        cites = cx.resolve(a.cites, "deadlines")
        # a date no paper shows is not "read from a document", whatever the model calls it
        heard = a.certainty == "document" and cites and all(c.get("recording") for c in cites)
        anchors.append({"kind": a.kind, "date": a.date, "certainty": "recording" if heard else a.certainty,
                        "basis": a.basis, "cites": cites})
    rows = [r.model_dump() for r in compute_deadlines(playbook, anchors, today, contradictions)] if playbook else []
    for r in rows:
        if r["status"] != "computed":
            cx.check("d1_01", "flagged", "deadlines", f"{r['deadline_id']}: {r['status']}")
    sec["deadlines"] = {"rows": rows, "note": "Every row is a flag: check the date counted from against the document. "
                                                "Court holidays are not checked."} if playbook else \
        {"rows": [], "available": False, "note": f"{NO_CHECKLIST} The system has not worked out any deadline: "
                                                 "check limitation and every other time limit yourself."}

    # ---- missing documents (row 2, D3 phrase) -> suggestions
    known_elements = {e.id for e in playbook.active_elements(on)} if playbook else set()
    missing = []
    taken: set[str] = set()
    for m in draft.missing_documents:
        name = m.name.strip()
        if not name:
            continue
        # the key follows the paper, not the wording; two of one sort in the same brief keep their own names
        key = _key("missing_document", (playbook.paper_sort(name) if playbook else None) or name)
        if key in taken:
            key = _key("missing_document", name)
        taken.add(key)
        el = m.element if m.element in known_elements else None
        item = {"name": name, "statement": f"{name}: {ph['absent_document']}", "element": el,
                "why_it_matters": _without_lead(m.why_it_matters, ph["absent_document"]), "who_can_supply": m.who_can_supply, "priority": m.priority,
                "approval_status": "pending", "suggestion_key": key}
        missing.append(item)
        suggestions.append({"kind": "missing_document", "key": item["suggestion_key"], "payload": item,
                            "involves_filing_or_deadline": False})
    if playbook is None:
        # A2: "Show the brief without the missing-documents section and say clearly that no checklist exists for
        # this case type. Never invent a checklist."
        if missing:
            cx.check("a2_no_checklist", "removed", "missing_documents", f"{len(missing)} item(s)")
        missing, suggestions = [], [s for s in suggestions if s["kind"] != "missing_document"]
    sec["missing_documents"] = {"items": missing} if playbook else \
        {"items": [], "available": False, "note": f"{NO_CHECKLIST} Missing documents are not listed."}

    # ---- chronology (cited)
    events = []
    for ev in draft.chronology:
        cites = cx.resolve(ev.cites, "chronology")
        t, flags = cx.screen(ev.event, "chronology")
        if t is None:
            continue
        if not cites:
            cx.move_unverified(f"{ev.date or ''} {t}".strip(), "chronology", "no page reference")
            continue
        flags.extend(cx.source_flags(cites))
        if month_only(parse_iso_date(ev.date), " ".join([ev.event] + [c.get("quote") or "" for c in cites])):
            flags.append("The papers give only the month, not the day.")
        events.append({"date": ev.date, "event": t, "cites": cites, "flags": flags})
    events.sort(key=lambda e: (e["date"] is None, e["date"] or ""))
    sec["chronology"] = {"events": events}

    # ---- executive summary (6-8 sentences, noted)
    summary_sentences = []
    for s in split_sentences(draft.executive_summary or ""):
        t, _ = cx.screen(s, "executive_summary")
        if t:
            summary_sentences.append(t)
    summary = " ".join(summary_sentences)
    lim = rules.section("executive_summary").limits
    n = _sentences(summary)
    if n and not (int(lim.get("min_sentences", 6)) <= n <= int(lim.get("max_sentences", 8))):
        cx.check("summary_length", "noted", "executive_summary", f"{n} sentences; the advocate asked for "
                 f"{lim.get('min_sentences', 6)} to {lim.get('max_sentences', 8)}")
    sec["executive_summary"] = {"text": summary, "sentence_count": n}

    # ---- facts (three-way) + contradictions (row 7)
    def _facts(items, section, need_cites: bool):
        out = []
        for f in items:
            cites = cx.resolve(f.cites, section)
            t, flags = cx.screen(f.statement, section)
            if t is None:
                continue
            if need_cites and not cites:
                cx.move_unverified(t, section, "no page reference")
                continue
            flags.extend(cx.source_flags(cites))
            if need_cites and all(c.get("recording") for c in cites):
                # "Proved" next to words on a recording reads as if the words were true.
                flags.append(HEARD_ONLY)
            out.append({"statement": t, "cites": cites, "flags": flags})
        return out
    facts = {
        "proved_by_documents": _facts(draft.facts.proved_by_documents, "facts.proved_by_documents", True),
        "disputed": _facts(draft.facts.disputed, "facts.disputed", False),
        "client_word_only": [{**x, "flags": x["flags"] + ["Client's word only: nothing in the file behind it."]}
                             for x in _facts(draft.facts.client_word_only, "facts.client_word_only", False)],
    }
    facts["contradictions"] = contradictions
    sec["facts"] = facts

    # ---- next steps (row 9) -> suggestions
    steps = []
    for st in draft.next_steps:
        t, flags = cx.screen(st.action, "next_steps")
        if t is None:
            continue
        filing = bool(st.involves_filing_or_deadline or _RE_FILING.search(t))
        item = {"action": t, "owner": st.owner, "urgency": st.urgency, "involves_filing_or_deadline": filing,
                "basis": st.basis, "approval_status": "pending", "flags": flags,
                "suggestion_key": _key("next_step", t)}
        steps.append(item)
        suggestions.append({"kind": "next_step", "key": item["suggestion_key"], "payload": item,
                            "involves_filing_or_deadline": filing})
    sec["next_steps"] = {"items": steps, "note": "Every step is pending until approved."}

    # ---- issues (positions allowed; evidence cited)
    issues = []
    for i in draft.issues:
        t, _ = cx.screen(i.issue, "issues")
        if t is None:
            continue
        ours, _ = cx.screen(i.our_position, "issues", allow_positions=True)
        theirs, _ = cx.screen(i.their_likely_position, "issues", allow_positions=True)
        issues.append({"issue": t, "our_position": ours or "", "their_likely_position": theirs or "",
                       "evidence_have": cx.resolve(i.evidence_have, "issues"),
                       "evidence_lack": [f"{x.strip().rstrip('.;:,')}: {ph['absent_document']}"
                                         if ph["absent_document"].lower() not in x.lower() else _tidy(x)
                                         for x in i.evidence_lack if x.strip()]})
    sec["issues"] = {"items": issues}

    # ---- applicable law (row 4)
    law = []
    for l in draft.applicable_law:
        prov = l.provision.strip()
        text = (statute_texts or {}).get(prov)
        law.append({"provision": prov, "why_relevant": l.why_relevant, "text_retrieved": bool(text),
                    "text": text, "note": None if text else "Reference only: the text of this provision was not retrieved."})
    sec["applicable_law"] = {"items": law, "note": "Only retrieved statute text is quoted; everything else is a reference."}

    # ---- evidence table (playbook coverage, B1a, advocate-review rows)
    table: dict[str, dict] = {}
    for r in draft.evidence_table:
        el = r.element.strip()
        if playbook and el not in known_elements:
            cx.check("unknown_element", "removed", "evidence_table", el[:40])
            continue
        docs = cx.resolve(r.documents, "evidence_table")
        gap, gflags = cx.screen(r.gap, "evidence_table") if r.gap else ("", [])
        flags = list(gflags)
        for f in r.flags:
            ft, _ = cx.screen(f, "evidence_table")
            if ft:
                flags.append(ft)
        status = r.status
        if status in ("met", "met_flagged") and not docs:
            status, gap = "gap", gap or ph["absent_document"]
            cx.check("evidence_without_documents", "rewritten", "evidence_table", el)
        flags.extend(cx.source_flags(docs))
        table[el] = {"element": el, "status": status, "documents": docs, "gap": gap or "", "flags": flags}
    if playbook:
        memo = draft.return_memo
        mode = rules.provisional_value("b1a_return_reason_mode")
        for e in playbook.active_elements(on):
            row = table.setdefault(e.id, {"element": e.id, "status": "gap", "documents": [], "gap": ph["absent_document"],
                                          "flags": []})
            row["text"] = e.text
            row["proof"] = e.proof
            if e.proof == "advocate_review":
                row["status"] = "review"
                row["gap"] = ""
                row["flags"].append("For advocate review: the system reports what the file shows and draws no conclusion.")
            if e.id == "dishonoured" and memo is not None:
                cites = cx.resolve(memo.cites, "evidence_table")
                if memo.readable and memo.reason_verbatim:
                    where = places(cites) or "page not given"
                    row["flags"].append(f"Return reason as written on the memo: \"{memo.reason_verbatim.strip()}\" "
                                        f"({where}). For advocate review.")
                    row["return_reason"] = {"verbatim": memo.reason_verbatim.strip(), "cites": cites}
                    if not _INSUFFICIENT.search(memo.reason_verbatim):
                        if mode == "met_flagged":
                            if row["status"] in ("met", "gap") and (row["documents"] or cites):
                                row["status"] = "met_flagged"
                            row["flags"].append("Reason is not insufficient funds: whether Section 138 applies is for "
                                                "the advocate; the system takes no view.")
                        else:
                            row["status"], row["gap"] = "gap", "Dishonour for a reason other than insufficient funds: " \
                                                               "reported as a gap."
                    elif row["status"] == "gap" and (row["documents"] or cites):
                        row["status"] = "met"
                    if cites and not row["documents"]:
                        row["documents"] = cites
                else:
                    row["flags"].append("The return reason cannot be read from the memo.")
                    row["status"] = "met_flagged" if row["documents"] else "gap"
            if e.id == "debt" and on("b1_row1_presumption_gloss") and row["status"] in ("met", "met_flagged") \
                    and not row["documents"]:
                row["status"] = "met_flagged"
                row["flags"].append("Only the client's word supports the debt: no document behind it.")
            if e.id == "debt" and on("b1_row1_presumption_gloss"):
                row["flags"].append("The presumption of debt (Section 139) is rebuttable; the brief does not conclude "
                                    "that the debt is enforceable.")
        ordered = [table[e.id] for e in playbook.active_elements(on)]
    else:
        if table:
            cx.check("a2_no_checklist", "removed", "evidence_table", f"{len(table)} row(s)")
        ordered = []
    sec["evidence_table"] = {"rows": ordered,
                             "note": f"An empty row reads \"{ph['absent_document']}\"; every row links to a page."} \
        if playbook else {"rows": [], "available": False, "note": f"{NO_CHECKLIST} There is no evidence table."}

    # ---- strengths and risks (row 5: flag only)
    points = []
    for p in draft.strengths_and_risks:
        t, flags = cx.screen(p.point, "strengths_and_risks")
        if t is None:
            continue
        cites = cx.resolve(p.cites, "strengths_and_risks")
        points.append({"kind": p.kind, "point": t, "cites": cites, "mode": "flag",
                       "flags": flags + cx.amount_flags(cites)})
    sec["strengths_and_risks"] = {"items": points, "note": "Flags for the advocate, not assessments. "
                                                             "The other side's arguments are under Issues."}

    # ---- questions for the client (row 10) -> suggestions
    qs = []
    for q in draft.questions_for_client:
        t, _ = cx.screen(q.question, "questions_for_client")
        if t is None:
            continue
        item = {"question": t, "question_local": q.question_local, "settles_fact": q.settles_fact,
                "cites": cx.resolve(q.cites, "questions_for_client"), "approval_status": "pending",
                "delivery": rules.provisional_value("e3_client_questions_delivery"),
                "suggestion_key": _key("client_question", t)}
        qs.append(item)
        suggestions.append({"kind": "client_question", "key": item["suggestion_key"], "payload": item,
                            "involves_filing_or_deadline": False})
    sec["questions_for_client"] = {"items": qs, "note": "Pending until approved. For the advocate only: nothing is sent to the client."}

    # ---- unverified claims (last): the model's plus everything moved here
    unv = [{"claim": u.claim, "source": u.source, "why": _tidy(u.why), "from_section": "model"}
           for u in draft.unverified_claims if u.claim.strip()]
    unv.extend(cx.unverified)
    sec["unverified_claims"] = {"items": unv}

    # ---- document inventory (appendix): the pack is the source of truth
    by_label = pack.by_label()
    model_rows = {r.doc.strip().upper(): r for r in draft.document_inventory}
    inv = []
    for d in pack.docs:
        r = model_rows.get(d.label)
        inv.append({"doc_id": d.doc_id, "label": d.label, "kind": d.kind, "ext": d.ext,
                    "what_it_is": (r.what_it_is if r else "") or "", "date": r.date if r else None,
                    "language": (r.language if r else "") or "", "pages": d.page_count, "ocr_pages": d.ocr_pages,
                    "unread_pages": d.unread_pages, "unread_sections": d.unread_sections,
                    **({"recording": True, "length": clock(d.recording.get("duration_s") or 0),
                        "unread_from": d.unread_from} if d.recording else {}),
                    "quality_flags": list(d.quality) + ([_tidy(q) for q in r.quality_flags] if r else [])})
    for x in pack.not_extracted:
        inv.append({"doc_id": x["doc_id"], "label": None, "kind": x.get("kind") or "", "ext": x.get("ext") or "",
                    "what_it_is": "", "date": None, "language": "", "pages": None, "ocr_pages": 0,
                    "unread_pages": [], "unread_sections": 0,
                    "quality_flags": [f"no readable text: {x['status']}" + (f" (duplicate of {x['duplicate_of'][:8]})"
                                                                          if x.get("duplicate_of") else "")]})
    sec["document_inventory"] = {"rows": inv, "unread_pages_total": pack.unread_pages_total}

    # ---- assemble in C1 order
    sections = []
    for s in rules.sections_in_order():
        sections.append({"id": s.id, "position": s.position, "rank": s.rank, "title": s.title,
                         "placement": s.placement, "collapsed": s.collapsed, "content": sec.get(s.id, {})})
    return {"sections": sections, "deadlines": rows, "suggestions": suggestions,
            "checks": [c.model_dump() for c in cx.checks], "parties": parties, "anchors": anchors,
            "unread_pages_total": pack.unread_pages_total, "footer": ph["brief_footer"]}


__all__ = ["apply_filter"]
