"""Evidence pack and prompt for the case brief.

``build_pack`` turns the case's extracted documents (sidecar lines with page
numbers) into labelled documents ``D1``, ``D2``, ... under a character budget;
pages that did not fit are listed as unread (F2). ``build_prompt`` writes the
instructions from the rules (C1 order and limits, D1 rows, D3 phrases, C3
never-trust list) and the playbook (elements, documents, deadline anchors,
defences, stage map), then appends the pack. The model answers under the
``BriefDraft`` schema; ``core/case_brief_filter.py`` enforces the rules again
on what comes back.

Logging rule: nothing in this module logs text or filenames; labels and ids only.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from typing import Optional

from core.case_brief_schema import ANCHOR_KINDS
from core.case_playbook import Playbook
from core.case_rules import Rules
from core.case_transcribe import clock, recording_notes, speaker_label

MIN_CHARS_PER_DOC = 4_000          # every document shows at least this much before pro-rata cuts
LINE_TEXT_CAP = 6_000              # one sidecar line longer than this is cut (a page is rarely more)


@dataclass
class PackDoc:
    label: str
    doc_id: str
    ext: str
    kind: str = ""
    status: str = "ready"
    page_count: Optional[int] = None
    ocr_pages: int = 0
    duplicate_of: Optional[str] = None
    lines: list[dict] = field(default_factory=list)      # the sidecar lines that made it in
    included_chars: int = 0
    total_chars: int = 0
    unread_pages: list[int] = field(default_factory=list)
    unread_sections: int = 0
    ocr_page_set: set = field(default_factory=set)
    quality: list[str] = field(default_factory=list)
    recording: Optional[dict] = None                     # audio / video: length, voices and their names
    segments: dict[int, dict] = field(default_factory=dict)      # recording: segment number -> its line
    unread_segments: set = field(default_factory=set)
    unread_from: Optional[str] = None                    # recording: "41:20", nothing after it was read

    def voice(self, speaker_id: Optional[str]) -> str:
        """"Speaker 1", with the name the advocate gave it, if any."""
        label = speaker_label(speaker_id)
        name = next((s.get("name") for s in (self.recording or {}).get("speakers") or []
                     if s.get("id") == speaker_id), "")
        return f"{label} ({name})" if label and name else label

    @property
    def unnamed(self) -> list[str]:
        return [s["label"] for s in (self.recording or {}).get("speakers") or [] if not s.get("name")]

    @property
    def unit(self) -> str:
        if self.recording:
            return "segment"
        return "page" if any((ln.get("unit") == "page") for ln in self.lines) or self.page_count else "section"


@dataclass
class Pack:
    docs: list[PackDoc]
    chars: int
    budget: int
    unread_pages_total: int
    not_extracted: list[dict]        # documents with no text (unsupported, failed, media)

    @property
    def recordings_cut(self) -> int:
        return sum(1 for d in self.docs if d.unread_from)

    def by_label(self) -> dict[str, PackDoc]:
        return {d.label: d for d in self.docs}

    def by_id(self) -> dict[str, PackDoc]:
        return {d.doc_id: d for d in self.docs}


# ----------------------------------------------------------------- the pack

def build_pack(documents: list[dict], sidecars: dict[str, list[dict]], *, max_chars: int) -> Pack:
    """``documents`` are case document rows (any status); ``sidecars`` maps
    doc_id -> parsed sidecar lines for the ones that have text. Duplicates
    are listed but their text is not repeated."""
    docs: list[PackDoc] = []
    not_extracted: list[dict] = []
    ordered = sorted(documents, key=lambda d: (str(d.get("created_at") or ""), d["doc_id"]))
    n = 0
    for d in ordered:
        status = d.get("status") or ""
        lines = sidecars.get(d["doc_id"])
        if status == "duplicate" or not lines:
            not_extracted.append({"doc_id": d["doc_id"], "status": status, "ext": d.get("ext") or "",
                                  "duplicate_of": d.get("duplicate_of"), "kind": d.get("kind") or ""})
            continue
        n += 1
        pd = PackDoc(label=f"D{n}", doc_id=d["doc_id"], ext=d.get("ext") or "", kind=d.get("kind") or "",
                     status=status, page_count=d.get("page_count"), ocr_pages=int(d.get("ocr_pages") or 0),
                     duplicate_of=d.get("duplicate_of"))
        clean = []
        for ln in lines:
            text = (ln.get("text") or "")
            if len(text) > LINE_TEXT_CAP:
                text = text[:LINE_TEXT_CAP] + " [cut]"
            rec = {**ln, "text": text}
            clean.append(rec)
            if ln.get("source") == "ocr" and ln.get("page"):
                pd.ocr_page_set.add(int(ln["page"]))
        if d.get("recording"):
            pd.recording = d["recording"]
            pd.segments = {int(x["page"]): x for x in clean if x.get("page")}
            pd.quality.extend(recording_notes(d["recording"], pd.ext))
            if pd.unnamed:
                pd.quality.append("Not named yet: " + ", ".join(pd.unnamed) + ". Say who they are before relying on "
                                  "who said what.")
        pd.lines = clean
        pd.total_chars = sum(len(x["text"]) for x in clean)
        if pd.ocr_pages:
            pd.quality.append(f"{pd.ocr_pages} page(s) read by OCR; verify amounts, names and dates")
        empties = sum(1 for x in clean if x.get("unit") == "page" and not x["text"].strip())
        if empties:
            pd.quality.append(f"{empties} page(s) with no readable text")
        docs.append(pd)
    _fit_budget(docs, max_chars)
    chars = sum(d.included_chars for d in docs)
    return Pack(docs=docs, chars=chars, budget=max_chars,
                unread_pages_total=sum(len(d.unread_pages) for d in docs), not_extracted=not_extracted)


def _fit_budget(docs: list[PackDoc], max_chars: int) -> None:
    """Keep every document's head; cut from the end of the longest ones first."""
    total = sum(d.total_chars for d in docs)
    if not docs:
        return
    if total <= max_chars:
        for d in docs:
            d.included_chars = d.total_chars
        return
    floor = min(MIN_CHARS_PER_DOC, max_chars // max(1, len(docs)))
    # pro-rata on the part above the floor
    above = {d.label: max(0, d.total_chars - floor) for d in docs}
    spare = max(0, max_chars - sum(min(floor, d.total_chars) for d in docs))
    above_total = sum(above.values()) or 1
    for d in docs:
        allow = min(d.total_chars, min(floor, d.total_chars) + int(spare * above[d.label] / above_total))
        kept, used = [], 0
        for ln in d.lines:
            L = len(ln["text"])
            if used + L > allow and kept:
                break
            kept.append(ln)
            used += L
        dropped = d.lines[len(kept):]
        d.lines = kept
        d.included_chars = used
        if d.unit == "segment":
            if dropped:
                d.unread_segments = {int(x["page"]) for x in dropped}
                d.unread_from = clock(dropped[0]["start"])
                d.quality.append(f"Not read from {d.unread_from} on: over the brief's input budget")
        elif d.unit == "page":
            d.unread_pages = sorted({int(x["page"]) for x in dropped if x.get("page") and x["text"].strip()})
        else:
            d.unread_sections = sum(1 for x in dropped if x["text"].strip())
        if d.unread_pages or d.unread_sections:
            what = f"{len(d.unread_pages)} page(s)" if d.unread_pages else f"{d.unread_sections} section(s)"
            d.quality.append(f"{what} not read: over the brief's input budget")


def _recording_head(d: PackDoc) -> str:
    voices = [d.voice(s["id"]) + ("" if s.get("name") else " (not named)") for s in d.recording.get("speakers") or []]
    head = f"### {d.label} | RECORDING | type={d.ext} | length={clock(d.recording.get('duration_s') or 0)}"
    if voices:
        head += f" | voices: {', '.join(voices)}"
    if d.unread_from:
        head += f" | NOT READ from {d.unread_from} on"
    return head


def render_pack(pack: Pack) -> str:
    out: list[str] = []
    for d in pack.docs:
        if d.recording:
            out.append(_recording_head(d))
            for ln in d.lines:
                who = d.voice(ln.get("speaker"))
                out.append(f"[{d.label} p.{ln['page']} {clock(ln['start'])}{' ' + who if who else ''}] {ln['text'].strip()}")
            out.append("")
            continue
        head = f"### {d.label} | kind={d.kind or 'unknown'} | type={d.ext} | pages={d.page_count or '?'}"
        if d.ocr_pages:
            head += f" | ocr_pages={d.ocr_pages}"
        if d.unread_pages:
            head += f" | NOT READ pages {', '.join(map(str, d.unread_pages))}"
        if d.unread_sections:
            head += f" | NOT READ {d.unread_sections} section(s)"
        out.append(head)
        for ln in d.lines:
            text = ln["text"].strip()
            if not text:
                continue
            if ln.get("unit") == "page" and ln.get("page"):
                tag = f"[{d.label} p.{ln['page']}{' OCR' if ln.get('source') == 'ocr' else ''}]"
            else:
                h = f" {ln['heading']}" if ln.get("heading") else ""
                tag = f"[{d.label} s.{int(ln.get('index') or 0) + 1}{h}]"
            out.append(f"{tag} {text}")
        out.append("")
    if pack.not_extracted:
        out.append("### Documents in the file with no readable text (list them in the inventory; cite nothing from them):")
        for x in pack.not_extracted:
            why = {"duplicate": f"duplicate of another upload", "unsupported": "audio/video or unsupported type, not processed",
                   "failed": "extraction failed", "queued": "not yet processed", "processing": "not yet processed",
                   "uploading": "upload not completed"}.get(x["status"], x["status"])
            out.append(f"- {x['doc_id'][:8]} ({x['ext'] or '?'}): {why}")
        out.append("")
    return "\n".join(out)


# --------------------------------------------------------------- the prompt

def _d1_block(rules: Rules) -> str:
    verbs = {"state": "STATE", "flag": "FLAG ONLY", "never": "NEVER"}
    lines = []
    for r in rules.statement_rules:
        cond = f" Condition: {', '.join(r.requires)}." if r.requires else ""
        lines.append(f"- Row {r.row} ({verbs[r.mode]}): {r.situation}.{cond} Example of the situation: \"{r.example}\"")
    return "\n".join(lines)


def _sections_block(rules: Rules) -> str:
    lines = []
    for s in rules.sections_in_order():
        extra = []
        if s.limits.get("max_lines"):
            extra.append(f"at most {s.limits['max_lines']} lines")
        if s.limits.get("min_sentences"):
            extra.append(f"{s.limits['min_sentences']} to {s.limits['max_sentences']} sentences")
        if s.subsections:
            extra.append("split: " + ", ".join(s.subsections))
        if s.placement == "appendix":
            extra.append("appendix")
        lines.append(f"{s.position}. {s.title}: {s.holds}" + (f" ({'; '.join(extra)})" if extra else ""))
    folded = [s for s in rules.sections if s.placement == "folded"]
    for s in folded:
        lines.append(f"- {s.title}: {s.holds}; folded into {', '.join(s.folded_into)} (still list them in `parties`)")
    return "\n".join(lines)


def _playbook_block(pb: Playbook, rules: Rules, stage: str) -> str:
    on = rules.provisional_enabled
    out = [f"Checklist for {pb.title} (what must be shown; status per element goes in evidence_table):"]
    for e in pb.active_elements(on):
        proof = {"documents": "proved by documents", "deadline": f"a dated rule ({e.deadline})",
                 "document_field": f"a field on a document ({e.field})",
                 "advocate_review": "for advocate review only: report what the file shows, draw no conclusion"}[e.proof]
        out.append(f"- {e.id}: {e.text} [{proof}; law refs: {', '.join(e.law) or 'none'}]")
        for n in e.flags:
            if not n.switch or on(n.switch):
                out.append(f"    flag when: {n.text}")
        for n in e.notes:
            if not n.switch or on(n.switch):
                out.append(f"    note: {n.text}")
        docs = pb.documents_for(e.id)
        if docs:
            names = [f"{d.name}{' (often missing)' if d.often_missing else ''}" for d in docs]
            out.append(f"    documents that prove it: {'; '.join(names)}")
    out.append("")
    out.append("Deadline anchors to extract (dates only, each with a cite; the system computes the windows):")
    for dl in sorted(pb.deadlines, key=lambda d: d.order):
        out.append(f"- {dl.id}: {dl.rule}. Counts from: {dl.counts_from} Anchor kind(s): "
                   f"{dl.anchor or ('derived from ' + dl.derived_from['deadline'])}"
                   f"{', fallback ' + dl.fallback_anchor if dl.fallback_anchor else ''}"
                   f"{', check against ' + dl.check_against if dl.check_against else ''}.")
        for s in dl.service_rules:
            out.append(f"    service rule: {s}")
    out.append(f"Anchor kinds allowed: {', '.join(ANCHOR_KINDS)}. If a date is not in the file, give the anchor "
               f"with date null; if inferred or from the client's word, say so in certainty.")
    out.append("")
    out.append("Defences the other side commonly raises (use for Issues > their likely position; rate nothing):")
    for d in pb.defences:
        out.append(f"- {d.text} ({d.frequency})")
    out.append("")
    out.append("Stage map (candidate next steps, all pending the advocate's approval):")
    for s in sorted(pb.stages, key=lambda x: x.order):
        mark = "  <- matches this case's stage" if stage and s.stage_hint == stage else ""
        out.append(f"- {s.name}: {'; '.join(s.next_actions)}{mark}")
    mode = rules.provisional_value("b1a_return_reason_mode")
    out.append("")
    out.append("Return memo (B1a): copy the return reason exactly as written, with its page, into return_memo. "
               + ("Treat any reason as the element met-but-flagged; never say whether Section 138 applies. "
                  if mode == "met_flagged" else
                  "A reason other than insufficient funds is reported as a gap in dishonoured. ")
               + "If the reason cannot be read, set readable=false.")
    return "\n".join(out)


def _c3_block(rules: Rules) -> str:
    items = rules.provisional_value("c3_never_trust") if rules.provisional_enabled("c3_never_trust") else []
    if not items:
        return ""
    lines = ["Never trust, even with a page reference (each is a flag for the advocate, not a finding):"]
    for it in items:
        lines.append(f"- {it['item']}")
    return "\n".join(lines)


_RECORDINGS = (
    "RECORDINGS. A document marked RECORDING is sound written down by a machine. Every line starts with its number "
    "after \"p.\", the time it begins and the voice: [D4 p.7 12:30 Speaker 1]. Cite it like a page: doc D4, page 7; in "
    "running text write [D4 p.7] and never the time (the system puts it in).\n"
    "- What a recording shows is that a thing was SAID. Report it as said: \"Speaker 2 says the money was paid on 5 "
    "August\". That it is true is not proved by the recording: put the matter under client_word_only, or under disputed "
    "and contradictions when another source differs. Under proved_by_documents goes only a saying that matters in "
    "itself, such as an admission, a promise or a threat heard on the recording.\n"
    "- A voice is Speaker 1, Speaker 2 and so on. Use a person's name or role (client, advocate, accused) for a voice "
    "only where the advocate has given it, in brackets after the number. Never work out who is speaking, not even when "
    "a speaker gives a name: then write \"Speaker 1, who gives the name Asha\", not \"Speaker 1 (Asha)\", \"Speaker 1 "
    "(legal counsel)\", \"identified as Asha\" or \"the client said\". This holds in every section, the parties, the "
    "summary and the inventory too.\n"
    "- Words can be misheard. Amounts, dates and names heard only in a recording are given as heard.\n"
    "- Quotes are copied in the language of the line, in its own script.")


def build_prompt(*, case: dict, rules: Rules, playbook: Optional[Playbook], pack: Pack, today: date,
                 statute_texts: Optional[dict[str, str]] = None) -> str:
    """The full prompt text: instructions, case, checklist, pack."""
    ph = rules.phrases
    e4 = rules.provisional_value("e4_client_question_style") if rules.provisional_enabled("e4_client_question_style") else {}
    parts: list[str] = []
    parts.append(
        "You prepare a case brief for an Indian advocate from the uploaded documents ONLY. You are not the "
        "advocate: you organise what the file shows, you cite every statement to a document and page, and you "
        "leave every judgment to the advocate. Write in English. Today is " + today.isoformat() + ".")
    parts.append(
        "CITATIONS. Every event, fact, evidence row, party and strength/risk carries cites: the pack label "
        "(D1, D2, ...) and the page number shown in square brackets before the text, e.g. [D3 p.4]. A statement "
        "you cannot tie to a page goes to unverified_claims, not into facts or chronology. Never cite a document "
        "that has no readable text. Quotes are short and exact.")
    parts.append("WHAT YOU MAY SAY (the advocate's rules, D1):\n" + _d1_block(rules))
    parts.append(
        "FIXED WORDING (D3). A document that is not in the file is always written as \""
        + ph["absent_document"] + "\". Never write that something does not exist, was never sent, never "
        "delivered or never happened: the file not showing it is all you know. The brief ends with \""
        + ph["brief_footer"] + "\" (added by the system; do not write it).")
    parts.append(
        "NEVER: estimate the chance of winning or losing; state what a party intended, knew or meant; pick "
        "which of two contradicting documents is right (show both under contradictions); quote or paraphrase "
        "what a section of law provides (name the section in applicable_law only; the system attaches retrieved "
        "text when it has it); compute a deadline (give anchors; the system counts); say whether an offence is "
        "made out or a notice or filing is defective (give the evidence as a flag; no conclusion).")
    c3 = _c3_block(rules)
    if c3:
        parts.append(c3)
    if any(d.recording for d in pack.docs):
        parts.append(_RECORDINGS)
    parts.append("SECTIONS, in this order, with their limits:\n" + _sections_block(rules))
    parts.append(
        "FACTS are split three ways: proved_by_documents (cited), disputed (two sources disagree: list both under "
        "contradictions as well), client_word_only (the client's account with nothing in the file behind it). "
        "NEXT STEPS and QUESTIONS FOR THE CLIENT are proposals; every one is pending until the advocate approves "
        "it. Mark a next step involves_filing_or_deadline=true when it concerns filing anything in court or a "
        "dated window. "
        + ("Client questions: " + "; ".join(f"{k}={v}" for k, v in e4.items()) + "." if e4 else ""))
    meta = {k: case.get(k) or "" for k in ("title", "client_name", "opposite_party", "our_side", "matter_type", "stage", "forum",
                                           "case_number", "cnr", "objective")}
    parts.append("CASE:\n" + "\n".join(f"- {k}: {v}" for k, v in meta.items() if v))
    if playbook is not None:
        parts.append(_playbook_block(playbook, rules, case.get("stage") or ""))
    else:
        parts.append("No checklist exists for this matter type. Do not invent one: return evidence_table and "
                     "missing_documents as empty lists, and say in the snapshot that no checklist applies.")
    if statute_texts:
        parts.append("RETRIEVED STATUTE TEXT (the only text you may rely on for what the law says):\n" +
                     "\n".join(f"- {k}: {v}" for k, v in statute_texts.items()))
    if pack.unread_pages_total:
        parts.append(f"NOTE: {pack.unread_pages_total} page(s) across the file were not read (input budget); "
                     f"they are listed per document. Say so in the snapshot and the inventory.")
    if pack.recordings_cut:
        parts.append(f"NOTE: {pack.recordings_cut} recording(s) were not read to the end (input budget); the point is "
                     f"given per recording. Say so in the snapshot.")
    parts.append("THE FILE:\n" + render_pack(pack))
    return "\n\n".join(parts)


__all__ = ["Pack", "PackDoc", "build_pack", "build_prompt", "render_pack"]
