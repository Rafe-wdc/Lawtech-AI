"""Brief pipeline (slice 4): evidence pack, prompt, filter, orchestration,
worker dispatch, routes and the approval queue. No model, no database, no
AWS: the model is a fake that returns a ``BriefDraft``; FakeCaseStore and
FakeCaseS3 stand in for Postgres and S3 (the SQL is covered by
tests/test_case_store_pg_briefs.py)."""
from __future__ import annotations

import json
import time
import uuid
from datetime import date
from types import SimpleNamespace

import pytest

from core import settings as _settings
from core.case_brief import BriefJobError, collect_evidence, generate_brief
from core.case_brief_filter import apply_filter
from core.case_brief_llm import BriefLLMResult, BriefModelError, resolve_model
from core.case_brief_prompt import build_pack, build_prompt, render_pack
from core.case_brief_schema import BriefDraft
from core.case_ingest import sidecar_bytes
from core.case_playbook import load_playbook
from core.case_rules import load_rules
from core.case_s3 import raw_key, text_key
from tests.case_support import (
    FakeCaseS3, FakeCaseStore, auth_headers, enable_feature, make_client, make_pdf,
)
from workers.case_worker import CaseWorker

TODAY = date(2026, 6, 1)
U1 = auth_headers("u1")


# ----------------------------------------------------------------- fixtures

def _lines(pages: list[str], source="text") -> list[dict]:
    return [{"unit": "page", "page": i + 1, "index": i, "heading": None, "text": t, "source": source,
             "confidence": None, "chars": len(t)} for i, t in enumerate(pages)]


def _doc(doc_id, ext="pdf", status="ready", pages=None, **kw):
    d = {"doc_id": doc_id, "ext": ext, "status": status, "created_at": kw.pop("created_at", doc_id),
         "page_count": pages, "ocr_pages": 0, "kind": "", "duplicate_of": None}
    d.update(kw)
    return d


def _pack(docs, sidecars, max_chars=600_000):
    return build_pack(docs, sidecars, max_chars=max_chars)


def _draft(**over) -> BriefDraft:
    base = {
        "snapshot": ["Cheque of Rs 5,00,000 dated 10 Jan 2026 returned unpaid.", "Notice sent 10 May 2026."],
        "parties": [{"name": "Rakesh Sharma", "role": "payee", "cites": [{"doc": "D1", "page": 1}]},
                    {"name": "Mehta Builders", "role": "drawer", "cites": [{"doc": "D1", "page": 1}]}],
        "anchors": [
            {"kind": "cheque_date", "date": "2026-01-10", "cites": [{"doc": "D1", "page": 1}]},
            {"kind": "presentation_date", "date": "2026-04-15", "cites": [{"doc": "D2", "page": 1}]},
            {"kind": "memo_date", "date": "2026-04-16", "cites": [{"doc": "D2", "page": 1}]},
            {"kind": "notice_sent_date", "date": "2026-05-10", "cites": [{"doc": "D3", "page": 1}]},
        ],
        "return_memo": {"reason_verbatim": "Funds Insufficient", "readable": True,
                        "cites": [{"doc": "D2", "page": 1}]},
        "missing_documents": [{"name": "Postal receipt of the notice", "element": "notice_in_time",
                               "why_it_matters": "fixes the date the notice was sent", "who_can_supply": "client",
                               "priority": "high"}],
        "chronology": [
            {"date": "2026-01-10", "event": "Cheque no. 123456 for Rs 5,00,000 drawn on HDFC Bank.",
             "cites": [{"doc": "D1", "page": 1}]},
            {"date": "2026-04-16", "event": "Cheque returned with memo.", "cites": [{"doc": "D2", "page": 1}]},
            {"date": "2026-05-10", "event": "Demand notice sent by speed post.", "cites": [{"doc": "D3", "page": 1}]},
            {"date": None, "event": "The drawer never received the notice.", "cites": [{"doc": "D3", "page": 1}]},
            {"date": "2026-05-20", "event": "The accused will likely lose at trial.",
             "cites": [{"doc": "D3", "page": 1}]},
            {"date": "2026-05-21", "event": "A meeting happened at the client's office.", "cites": []},
        ],
        "executive_summary": "The client holds a cheque for Rs 5,00,000. It was returned unpaid on 16 April 2026. "
                             "A demand notice went by speed post on 10 May 2026. The file has no proof of service. "
                             "No complaint has been filed yet. The drawer is a partnership firm. "
                             "The notice named the firm and both partners.",
        "facts": {
            "proved_by_documents": [
                {"statement": "The cheque is for Rs 5,00,000.", "cites": [{"doc": "D1", "page": 1}]},
                {"statement": "Section 138 provides that the drawer is deemed to have committed an offence.",
                 "cites": [{"doc": "D3", "page": 1}]},
                {"statement": "The drawer deliberately stopped payment.", "cites": [{"doc": "D2", "page": 1}]},
            ],
            "disputed": [],
            "client_word_only": [{"statement": "The loan was given in cash in December 2025.", "cites": []}],
        },
        "contradictions": [
            {"topic": "Cheque amount", "source_a": {"statement": "Rs 5,00,000", "cites": [{"doc": "D1", "page": 1}]},
             "source_b": {"statement": "Rs 50,000", "cites": [{"doc": "D3", "page": 1}]}},
            {"topic": "Notice date", "source_a": {"statement": "10 May", "cites": [{"doc": "D3", "page": 1}]},
             "source_b": {"statement": "12 May", "cites": []}},
        ],
        "next_steps": [
            {"action": "Obtain the postal tracking report for the notice.", "owner": "client",
             "urgency": "this_week", "involves_filing_or_deadline": False,
             "basis": "service date fixes the 15-day window"},
            {"action": "File the complaint under Section 138 before the window closes.", "owner": "advocate",
             "urgency": "before_next_date", "involves_filing_or_deadline": True, "basis": "s.142(1)(b)"},
        ],
        "issues": [{"issue": "Whether the notice was served.",
                    "our_position": "Speed post to the registered address.",
                    "their_likely_position": "They intended to pay and never received the notice.",
                    "evidence_have": [{"doc": "D3", "page": 1}], "evidence_lack": ["Postal tracking report"]}],
        "applicable_law": [{"provision": "NI Act s.138", "why_relevant": "the offence"},
                           {"provision": "NI Act s.142(1)(b)", "why_relevant": "the complaint window"}],
        "evidence_table": [
            {"element": "debt", "status": "met", "documents": [{"doc": "D1", "page": 1}], "gap": "", "flags": []},
            {"element": "dishonoured", "status": "met", "documents": [{"doc": "D2", "page": 1}], "gap": "",
             "flags": []},
            {"element": "notice_in_time", "status": "met", "documents": [], "gap": "", "flags": []},
            {"element": "made_up_element", "status": "met", "documents": [{"doc": "D1", "page": 1}], "gap": "",
             "flags": []},
        ],
        "strengths_and_risks": [
            {"kind": "strength", "point": "The memo names insufficient funds.", "cites": [{"doc": "D2", "page": 1}]},
            {"kind": "risk", "point": "The notice is defective because it does not state the amount.",
             "cites": [{"doc": "D3", "page": 1}]},
            {"kind": "risk", "point": "Good chances of conviction.", "cites": [{"doc": "D2", "page": 1}]},
        ],
        "questions_for_client": [{"question": "When did you hand over the loan amount?",
                                  "question_local": "कर्जाची रक्कम कधी दिली?",
                                  "settles_fact": "date of the debt", "cites": []}],
        "unverified_claims": [{"claim": "The drawer has other bounced cheques.", "source": "client",
                               "why": "no document"}],
        "document_inventory": [{"doc": "D1", "what_it_is": "Cheque", "date": "2026-01-10", "language": "en",
                                "quality_flags": []},
                               {"doc": "D9", "what_it_is": "ghost", "date": None, "language": "",
                                "quality_flags": []}],
    }
    base.update(over)
    return BriefDraft.model_validate(base)


def _fake_llm(draft: BriefDraft | None = None):
    calls = []

    def llm(prompt: str) -> BriefLLMResult:
        calls.append(prompt)
        return BriefLLMResult(draft=draft or _draft(), model_requested="gemini-3.8-flash",
                             model_version="gemini-3.8-flash", thinking_level="medium",
                             usage={"input": 1000, "output": 200, "thinking": 50}, usd=0.01,
                             finish_reason="STOP")
    llm.calls = calls
    return llm


THREE_DOCS = [_doc("a", pages=1), _doc("b", pages=1), _doc("c", pages=2)]
THREE_SIDECARS = {
    "a": _lines(["Cheque No. 123456 dated 10/01/2026 for Rs 5,00,000 in favour of Rakesh Sharma. "
                 "Drawer: Mehta Builders."]),
    "b": _lines(["Cheque Return Memo dated 16/04/2026. Reason: Funds Insufficient. Presented 15/04/2026."],
                source="ocr"),
    "c": _lines(["Legal notice dated 10/05/2026 under Section 138 NI Act demanding Rs 5,00,000 within 15 days.",
                 "Speed post receipt."]),
}


# ------------------------------------------------------------------- pack

def test_pack_labels_in_upload_order_and_lists_unreadable_documents():
    docs = THREE_DOCS + [_doc("d", ext="mp3", status="unsupported"),
                         _doc("e", status="duplicate", duplicate_of="a"), _doc("f", status="failed")]
    pack = _pack(docs, THREE_SIDECARS)
    assert [d.label for d in pack.docs] == ["D1", "D2", "D3"]
    assert pack.by_label()["D2"].ocr_page_set == {1} and pack.by_label()["D2"].quality == []
    assert {x["doc_id"] for x in pack.not_extracted} == {"d", "e", "f"}
    text = render_pack(pack)
    assert "[D1 p.1]" in text and "[D2 p.1 OCR]" in text and "[D3 p.2]" in text
    assert "audio/video" in text and "duplicate" in text and "extraction failed" in text
    assert pack.unread_pages_total == 0
    assert pack.chars == sum(len(l["text"]) for v in THREE_SIDECARS.values() for l in v)


def test_pack_budget_cuts_the_longest_document_from_the_end_and_names_unread_pages():
    long_pages = [f"Page {i} " + "x" * 5000 for i in range(1, 11)]
    docs = [_doc("a", pages=1), _doc("b", pages=10)]
    sidecars = {"a": _lines(["short cheque text"]), "b": _lines(long_pages)}
    pack = _pack(docs, sidecars, max_chars=20_000)
    a, b = pack.by_label()["D1"], pack.by_label()["D2"]
    assert a.included_chars == a.total_chars                     # the short one is whole
    assert b.included_chars < b.total_chars and b.unread_pages    # the long one is cut
    assert b.unread_pages == list(range(len(b.lines) + 1, 11))
    assert pack.unread_pages_total == len(b.unread_pages)
    assert any("not read" in q for q in b.quality)
    assert "NOT READ pages" in render_pack(pack)


def test_prompt_carries_the_rules_the_checklist_and_the_file():
    rules, pb = load_rules(), load_playbook("cheque_dishonour_ni138")
    pack = _pack(THREE_DOCS, THREE_SIDECARS)
    case = {"title": "Sharma v. Mehta", "matter_type": "cheque_dishonour_ni138", "stage": "notice_sent",
            "client_name": "Rakesh Sharma", "our_side": "complainant"}
    p = build_prompt(case=case, rules=rules, playbook=pb, pack=pack, today=TODAY)
    assert "Row 1 (FLAG ONLY)" in p and "Row 3 (NEVER)" in p and "Row 12 (FLAG ONLY)" in p
    assert rules.phrases["absent_document"] in p and rules.phrases["brief_footer"] in p
    assert "territorial_jurisdiction" in p and "company_drawer_persons" in p      # the three confirmed B1 rows
    assert "Anchor kind(s): cheque_date" in p and "fallback memo_date" in p
    assert "derived from payment_15_days" in p
    assert "Return memo (B1a)" in p and "met-but-flagged" in p
    assert "Never trust" in p and "Any date the system computed" in p
    assert "- matter_type: cheque_dishonour_ni138" in p and "Notice sent" in p
    assert "THE FILE:" in p and "[D2 p.1 OCR] Cheque Return Memo" in p
    assert "Today is 2026-06-01" in p


def test_prompt_without_a_playbook_says_so():
    rules = load_rules()
    pack = _pack(THREE_DOCS, THREE_SIDECARS)
    p = build_prompt(case={"matter_type": "unknown_matter"}, rules=rules, playbook=None, pack=pack, today=TODAY)
    assert "No checklist exists for this matter type" in p


# ----------------------------------------------------------------- filter

@pytest.fixture(scope="module")
def filtered():
    rules, pb = load_rules(), load_playbook("cheque_dishonour_ni138")
    pack = _pack(THREE_DOCS, THREE_SIDECARS)
    return apply_filter(_draft(), pack=pack, rules=rules, playbook=pb, today=TODAY)


def _section(out, sid):
    return next(s for s in out["sections"] if s["id"] == sid)["content"]


def _rules(out, rule):
    return [c for c in out["checks"] if c["rule"] == rule]


def test_sections_come_out_in_c1_order_with_the_footer(filtered):
    ids = [s["id"] for s in filtered["sections"]]
    assert ids == ["snapshot", "deadlines", "missing_documents", "chronology", "executive_summary", "facts",
                   "next_steps", "issues", "applicable_law", "evidence_table", "strengths_and_risks",
                   "questions_for_client", "unverified_claims", "document_inventory"]
    assert filtered["footer"] == "AI-prepared from the uploaded documents only. For advocate review."
    assert filtered["sections"][-1]["placement"] == "appendix"


def test_cites_resolve_to_document_ids_and_unresolved_ones_are_removed(filtered):
    ev = _section(filtered, "chronology")["events"]
    first = ev[0]
    assert first["cites"][0]["doc_id"] == "a" and first["cites"][0]["label"] == "D1"
    assert any(c["ocr"] for e in ev for c in e["cites"] if c["label"] == "D2")
    assert any("OCR" in f for e in ev for f in e["flags"] if e["cites"][0]["label"] == "D2")
    inv = _section(filtered, "document_inventory")["rows"]
    assert [r["label"] for r in inv] == ["D1", "D2", "D3"]                   # D9 ghost never appears
    assert inv[0]["what_it_is"] == "Cheque"


def test_never_rules_remove_or_move_the_offending_statements(filtered):
    ev_texts = [e["event"] for e in _section(filtered, "chronology")["events"]]
    assert not any("likely lose" in t for t in ev_texts)                        # row 6: outcome
    assert any("Not found in the uploaded documents" in t for t in ev_texts)   # row 3: 'never received' rewritten
    assert not any("never received" in t for t in ev_texts)
    assert _rules(filtered, "d1_06") and _rules(filtered, "d1_03")
    unv = _section(filtered, "unverified_claims")["items"]
    assert any("meeting happened" in u["claim"] for u in unv)                  # no cite -> moved
    assert any("Section 138 provides" in u["claim"] for u in unv)              # row 4: statute paraphrase moved
    facts = _section(filtered, "facts")
    assert not any("deliberately" in f["statement"] for f in facts["proved_by_documents"])   # row 11
    assert _rules(filtered, "d1_11")
    assert facts["client_word_only"][0]["flags"][-1].startswith("Client's word only")
    assert len(facts["contradictions"]) == 1 and facts["contradictions"][0]["topic"] == "Cheque amount"
    assert any("both sources" in u["why"] for u in unv)                        # row 7: one-sided -> moved


def test_defect_conclusions_become_flags_and_predictions_vanish(filtered):
    pts = _section(filtered, "strengths_and_risks")["items"]
    texts = [p["point"] for p in pts]
    assert not any("chances of conviction" in t for t in texts)
    defect = next(p for p in pts if "defective" in p["point"])
    assert defect["point"].startswith("Flag:") and any("no conclusion on validity" in f for f in defect["flags"])
    assert all(p["mode"] == "flag" for p in pts)


def test_deadlines_are_computed_by_code_from_the_anchors(filtered):
    rows = {r["deadline_id"]: r for r in _section(filtered, "deadlines")["rows"]}
    v = rows["validity"]
    assert (v["counted_from_date"], v["computed_date"], v["status"]) == ("2026-01-10", "2026-04-10", "computed")
    assert v["checked_against_date"] == "2026-04-15" and v["overrun"] is True
    n = rows["notice_30_days"]
    assert n["counted_from_kind"] == "memo_date" and n["status"] == "computed_uncertain"
    assert n["computed_date"] == "2026-05-16" and n["overrun"] is False
    assert rows["payment_15_days"]["status"] == "unknown"
    assert all(r["mode"] == "flag" for r in rows.values())
    assert filtered["deadlines"] == _section(filtered, "deadlines")["rows"]


def test_evidence_table_covers_every_active_element_and_applies_b1a(filtered):
    rows = {r["element"]: r for r in _section(filtered, "evidence_table")["rows"]}
    assert list(rows) == ["debt", "presented_in_time", "dishonoured", "notice_in_time", "not_paid_in_15_days",
                          "complaint_in_time", "territorial_jurisdiction", "complainant_standing",
                          "company_drawer_persons"]
    assert "made_up_element" not in rows and _rules(filtered, "unknown_element")
    d = rows["dishonoured"]
    assert d["status"] == "met" and d["return_reason"]["verbatim"] == "Funds Insufficient"
    assert any('"Funds Insufficient"' in f and "D2 p.1" in f for f in d["flags"])
    assert rows["notice_in_time"]["status"] == "gap"                         # met without documents -> gap
    assert rows["notice_in_time"]["gap"] == "Not found in the uploaded documents"
    assert rows["complaint_in_time"]["status"] == "gap"                      # never mentioned -> absent phrase
    for el in ("territorial_jurisdiction", "complainant_standing", "company_drawer_persons"):
        assert rows[el]["status"] == "review" and any("draws no conclusion" in f for f in rows[el]["flags"])
    assert any("Section 139" in f for f in rows["debt"]["flags"])             # B1 row 1 gloss


def test_other_return_reason_is_met_flagged_not_a_verdict():
    rules, pb = load_rules(), load_playbook("cheque_dishonour_ni138")
    pack = _pack(THREE_DOCS, THREE_SIDECARS)
    d = _draft(return_memo={"reason_verbatim": "Account Closed", "readable": True,
                            "cites": [{"doc": "D2", "page": 1}]})
    out = apply_filter(d, pack=pack, rules=rules, playbook=pb, today=TODAY)
    row = next(r for r in _section(out, "evidence_table")["rows"] if r["element"] == "dishonoured")
    assert row["status"] == "met_flagged"
    assert any("takes no view" in f for f in row["flags"])
    assert not any("does not apply" in f for f in row["flags"])


def test_suggestions_are_pending_and_filing_steps_are_marked(filtered):
    sg = filtered["suggestions"]
    kinds = sorted(s["kind"] for s in sg)
    assert kinds == ["client_question", "conflict", "missing_document", "next_step", "next_step"]
    filing = [s for s in sg if s["kind"] == "next_step" and s["involves_filing_or_deadline"]]
    assert len(filing) == 1 and "complaint" in filing[0]["payload"]["action"].lower()
    assert all(s["payload"]["approval_status"] == "pending" for s in sg if s["kind"] != "conflict")
    assert all(s["key"] for s in sg) and len({s["key"] for s in sg}) == len(sg)
    q = _section(filtered, "questions_for_client")["items"][0]
    assert q["question_local"] and q["delivery"] == "internal_only"
    md = _section(filtered, "missing_documents")["items"][0]
    assert md["statement"] == "Postal receipt of the notice: Not found in the uploaded documents"


def test_applicable_law_is_references_only_without_retrieved_text(filtered):
    law = _section(filtered, "applicable_law")["items"]
    assert all(not l["text_retrieved"] and "not retrieved" in l["note"] for l in law)


def test_summary_length_is_noted_not_rewritten(filtered):
    es = _section(filtered, "executive_summary")
    assert es["sentence_count"] == 7 and not _rules(filtered, "summary_length")
    rules, pb = load_rules(), load_playbook("cheque_dishonour_ni138")
    pack = _pack(THREE_DOCS, THREE_SIDECARS)
    short = apply_filter(_draft(executive_summary="One sentence only."), pack=pack, rules=rules, playbook=pb,
                         today=TODAY)
    assert _rules(short, "summary_length")


def test_summary_keeps_every_word_when_sentences_carry_abbreviations_dates_and_cites():
    # The 14 Dec 2026 live run: the old splitter skipped any stretch it could not
    # match, so "No. 000014", "03.08.2026", "A.D." and "[D1 p.1]" lost whole sentences.
    from core.case_brief_filter import split_sentences
    text = ("Sh. R. K. Verma issued Cheque No. 000014 dated 03.08.2026 for Rs. 5,00,000/- [D1 p.1, D2 p.1]. "
            "It was returned by memo dated 16.04.2026 with \"Funds Insufficient.\" [D2 p.1] "
            "Then the notice went by Regd. A.D. post to M/s. Mehta Builders on 10.05.2026 [D3 p.1]. "
            "Was it served? The tracking report shows the item was taken out for delivery [D3 p.2]. "
            "The complaint u/s 138 r/w Sec. 142 is to be drafted. The ledger is not in the file. "
            "The client says the debt is Rs. 5 lakh.")
    parts = split_sentences(text)
    assert " ".join(parts) == text and len(parts) == 7          # the quoted end + cite stays one sentence
    assert parts[0].endswith("[D1 p.1, D2 p.1].") and parts[2] == "Was it served?"
    assert parts[1].startswith("It was returned") and "[D2 p.1] Then the notice" in parts[1]
    assert split_sentences("") == [] and split_sentences("No end here") == ["No end here"]
    rules, pb = load_rules(), load_playbook("cheque_dishonour_ni138")
    out = apply_filter(_draft(executive_summary=text), pack=_pack(THREE_DOCS, THREE_SIDECARS), rules=rules,
                       playbook=pb, today=TODAY)
    es = _section(out, "executive_summary")
    assert "Cheque No. 000014 dated 03.08.2026 for Rs. 5,00,000/-" in es["text"]
    assert "Regd. A.D. post to M/s. Mehta Builders" in es["text"] and es["sentence_count"] == 7


def test_snapshot_is_capped_at_five_lines_and_notes_unread_pages():
    rules, pb = load_rules(), load_playbook("cheque_dishonour_ni138")
    long_pages = [f"Page {i} " + "x" * 5000 for i in range(1, 11)]
    pack = _pack([_doc("a", pages=1), _doc("b", pages=10)], {"a": _lines(["cheque"]), "b": _lines(long_pages)},
                 max_chars=20_000)
    out = apply_filter(_draft(snapshot=[f"line {i}" for i in range(8)]), pack=pack, rules=rules, playbook=pb,
                       today=TODAY)
    lines = _section(out, "snapshot")["lines"]
    assert len(lines) == 5 and "not read" in lines[-1]
    assert _rules(out, "snapshot_lines")


# ------------------------------------------------------- generate + job

def test_generate_brief_records_the_model_and_the_pack():
    pack = _pack(THREE_DOCS, THREE_SIDECARS)
    llm = _fake_llm()
    out = generate_brief({"case_id": "c1", "matter_type": "cheque_dishonour_ni138", "title": "T"}, pack,
                         today=TODAY, llm=llm)
    assert len(llm.calls) == 1 and "THE FILE:" in llm.calls[0]
    m = out["meta"]
    assert m["model_version"] == "gemini-3.8-flash" and m["playbook_id"] == "cheque_dishonour_ni138"
    assert [d["label"] for d in m["documents_used"]] == ["D1", "D2", "D3"] and m["usd"] == 0.01
    assert out["brief"]["footer"].startswith("AI-prepared") and out["suggestions"]


def test_generate_brief_maps_model_errors_to_job_errors():
    pack = _pack(THREE_DOCS, THREE_SIDECARS)

    def bad(prompt):
        raise BriefModelError("CASE_BRIEF_MODEL is wrong")
    with pytest.raises(BriefJobError) as ei:
        generate_brief({"matter_type": "cheque_dishonour_ni138"}, pack, today=TODAY, llm=bad)
    assert ei.value.code == "model_error" and ei.value.permanent

    def flaky(prompt):
        raise ConnectionError("boom")
    with pytest.raises(BriefJobError) as ei:
        generate_brief({"matter_type": "cheque_dishonour_ni138"}, pack, today=TODAY, llm=flaky)
    assert ei.value.code == "model_unavailable" and not ei.value.permanent


def test_an_over_long_quote_or_page_zero_is_repaired_not_a_failed_brief():
    # 14 Dec 2026 live runs: Google does not enforce maxLength, and two of three
    # briefs on one cheque file were discarded for one 250-400 character quote.
    import json
    from core.case_brief_llm import BriefParseError, _parse
    from core.case_brief_schema import QUOTE_MAX
    long_quote = "Item Returned to Sender 17/11/2026 14:24:51 Umarsia BO Refused " * 8
    data = _draft().model_dump()
    data["chronology"] = [{"date": "2026-11-17", "event": "Notice returned refused",
                           "cites": [{"doc": "D2", "page": 0, "quote": long_quote}]}]
    draft = _parse(json.dumps(data))
    c = draft.chronology[0].cites[0]
    assert c.page is None and len(c.quote) <= QUOTE_MAX and c.quote.endswith("…")
    assert long_quote.startswith(c.quote[:-1])                    # still exact words, a prefix
    short = _parse(json.dumps({**data, "chronology": [{"date": None, "event": "x",
                                                       "cites": [{"doc": "D1", "page": 2, "quote": "as is"}]}]}))
    assert short.chronology[0].cites[0].quote == "as is" and short.chronology[0].cites[0].page == 2
    with pytest.raises(BriefParseError):                          # a real shape error still fails
        _parse(json.dumps({**data, "chronology": [{"date": None, "event": "x", "cites": [{"page": 1}]}]}))


def test_resolve_model_refuses_unknown_models_and_levels():
    assert resolve_model("gemini-3.8-flash", "medium").model == "gemini-3.8-flash"
    with pytest.raises(BriefModelError):
        resolve_model("gemini-2.5-pro", "medium")
    with pytest.raises(BriefModelError):
        resolve_model("gemini-3.8-flash", "minimal")


def test_collect_evidence_reads_sidecars_and_tolerates_a_missing_one():
    s3 = FakeCaseS3()
    s3.put_bytes(text_key("case1", "a"), sidecar_bytes(THREE_SIDECARS["a"], "a"), "application/x-ndjson")
    docs = [_doc("a", pages=1, text_key=text_key("case1", "a")),
            _doc("b", pages=1, text_key=text_key("case1", "b"))]
    pack = collect_evidence("case1", docs, s3, max_chars=100_000)
    assert [d.doc_id for d in pack.docs] == ["a"]
    assert pack.not_extracted[0]["doc_id"] == "b" and pack.not_extracted[0]["status"] == "failed"


# ------------------------------------------------------------- end to end

@pytest.fixture
def env(tmp_path, monkeypatch):
    enable_feature(monkeypatch)
    monkeypatch.setattr(_settings, "CASE_BRIEF_MAX_ATTEMPTS", 2, raising=False)
    monkeypatch.setattr(_settings, "CASE_BRIEF_MAX_INPUT_CHARS", 600_000, raising=False)
    now = [time.time()]
    store, s3 = FakeCaseStore(clock=lambda: now[0]), FakeCaseS3()
    client = make_client(store, s3)
    llm = _fake_llm()
    worker = CaseWorker(store, s3, worker_id="w1", lock_ttl_s=30, tmp_root=str(tmp_path / "case_tmp"),
                        in_process=True, backoff_s=(1, 2), shutdown_grace_s=0, poll_s=0.1, brief_llm=llm)
    worker.startup()

    def advance(seconds):
        now[0] += seconds
    return SimpleNamespace(store=store, s3=s3, client=client, worker=worker, llm=llm, advance=advance)


def _case(env, **over) -> str:
    body = {"title": "Sharma v. Mehta Builders", "matter_type": "cheque_dishonour_ni138", "stage": "notice_sent"}
    body.update(over)
    r = env.client.post("/pyapi/cases", json=body, headers=U1)
    assert r.status_code == 201, r.text
    return r.json()["case_id"]


def _upload(env, cid, filename, data) -> dict:
    p = env.client.post(f"/pyapi/cases/{cid}/documents/presign",
                        json={"filename": filename, "size_bytes": len(data)}, headers=U1)
    assert p.status_code == 201, p.text
    p = p.json()
    env.s3.put_object(raw_key(cid, p["doc_id"], p["ext"]), data, p["upload"]["headers"]["Content-Type"])
    r = env.client.post(f"/pyapi/cases/{cid}/documents/{p['doc_id']}/complete", headers=U1)
    assert r.status_code == 200, r.text
    return r.json()


def _ingest_all(env):
    while env.worker.run_once() is not None:
        pass


def _ready_case(env) -> str:
    cid = _case(env)
    _upload(env, cid, "cheque.pdf", make_pdf(["Cheque No. 123456 dated 10/01/2026 for Rs 5,00,000."]))
    _upload(env, cid, "memo.pdf", make_pdf(["Return memo 16/04/2026. Reason: Funds Insufficient."]))
    _upload(env, cid, "notice.pdf", make_pdf(["Legal notice dated 10/05/2026 under s.138.", "Speed post receipt."]))
    _ingest_all(env)
    docs = env.client.get(f"/pyapi/cases/{cid}/documents", headers=U1).json()
    assert docs["counts"] == {"ready": 3}, docs["counts"]
    return cid


def test_brief_end_to_end_through_routes_and_worker(env):
    cid = _ready_case(env)
    r = env.client.post(f"/pyapi/cases/{cid}/brief", headers=U1)
    assert r.status_code == 202, r.text
    b = r.json()
    assert b["status"] == "queued" and b["version"] == 1 and b["inputs"]["ready"] == 3
    # a second request while one is in flight
    again = env.client.post(f"/pyapi/cases/{cid}/brief", headers=U1)
    assert again.status_code == 409 and again.json()["detail"]["code"] == "brief_in_progress"
    st = env.client.get(f"/pyapi/cases/{cid}/status", headers=U1).json()
    assert st["brief"]["status"] == "queued" and st["suggestions_pending"] == 0
    assert env.worker.run_once() == "done"
    g = env.client.get(f"/pyapi/cases/{cid}/brief", headers=U1)
    assert g.status_code == 200, g.text
    body = g.json()
    assert body["status"] == "ready" and body["playbook_id"] == "cheque_dishonour_ni138"
    # which model wrote it is kept, but never sent to the browser (user, 17 Dec 2026)
    kept = env.store.briefs[body["brief_id"]]
    assert kept["model_version"] == kept["meta"]["model_version"] == "gemini-3.8-flash"
    for shown in (body, r.json(), env.client.get(f"/pyapi/cases/{cid}/briefs", headers=U1).json(),
                  env.client.get(f"/pyapi/cases/{cid}/briefs/{body['brief_id']}", headers=U1).json()):
        assert "model_requested" not in json.dumps(shown) and "model_version" not in json.dumps(shown)
        assert "gemini" not in json.dumps(shown).lower()
    assert [s["id"] for s in body["brief"]["sections"]][0] == "snapshot"
    assert body["brief"]["footer"].startswith("AI-prepared")
    assert body["checks"] and body["meta"]["documents_used"][0]["label"] == "D1"
    # the prompt the fake saw contained the real sidecar text, labelled
    assert "[D2 p.1] Return memo 16/04/2026" in env.llm.calls[0]
    # inventory rows carry real doc ids, not labels only
    inv = next(s for s in body["brief"]["sections"] if s["id"] == "document_inventory")["content"]["rows"]
    doc_ids = {d["doc_id"] for d in env.client.get(f"/pyapi/cases/{cid}/documents", headers=U1).json()["items"]}
    assert {r["doc_id"] for r in inv} == doc_ids
    # status + lists
    st = env.client.get(f"/pyapi/cases/{cid}/status", headers=U1).json()
    assert st["brief"]["status"] == "ready" and st["suggestions_pending"] == 5
    lst = env.client.get(f"/pyapi/cases/{cid}/briefs", headers=U1).json()
    assert lst["total"] == 1 and "brief" not in lst["items"][0]
    one = env.client.get(f"/pyapi/cases/{cid}/briefs/{b['brief_id']}", headers=U1)
    assert one.status_code == 200 and one.json()["brief_id"] == b["brief_id"]
    # the brief is the owner's only
    assert env.client.get(f"/pyapi/cases/{cid}/brief", headers=auth_headers("u2")).status_code == 404
    # audit
    assert any(a["action"] == "brief_request" for a in env.store.audit)


def test_brief_needs_a_ready_document_and_an_existing_case(env):
    cid = _case(env)
    r = env.client.post(f"/pyapi/cases/{cid}/brief", headers=U1)
    assert r.status_code == 409 and r.json()["detail"]["code"] == "no_ready_documents"
    assert env.client.get(f"/pyapi/cases/{cid}/brief", headers=U1).status_code == 404
    assert env.client.post(f"/pyapi/cases/{uuid.uuid4()}/brief", headers=U1).status_code == 404


def test_the_owner_decides_on_every_suggestion(env):
    cid = _ready_case(env)
    env.client.post(f"/pyapi/cases/{cid}/brief", headers=U1)
    assert env.worker.run_once() == "done"
    lst = env.client.get(f"/pyapi/cases/{cid}/suggestions", headers=U1).json()
    assert lst["total"] == 5 and lst["counts"] == {"pending": 5}
    by_kind = {}
    for it in lst["items"]:
        by_kind.setdefault(it["kind"], []).append(it)
    filing = next(s for s in by_kind["next_step"] if s["involves_filing_or_deadline"])
    plain = next(s for s in by_kind["next_step"] if not s["involves_filing_or_deadline"])
    md = by_kind["missing_document"][0]
    base = f"/pyapi/cases/{cid}/suggestions"
    # the owner's ordinary token is enough: no role claim anywhere
    r = env.client.post(f"{base}/{md['suggestion_id']}/approve", headers=U1)
    assert r.status_code == 200 and r.json()["status"] == "approved"
    assert r.json()["decided_by"] == "u1" and r.json()["decided_role"] is None
    r = env.client.post(f"{base}/{plain['suggestion_id']}/approve", headers=U1, json={"note": "ask the client"})
    assert r.status_code == 200 and r.json()["decision_note"] == "ask the client"
    # a filing step too; it keeps its mark so the screen can ask twice
    r = env.client.post(f"{base}/{filing['suggestion_id']}/reject", headers=U1)
    assert r.status_code == 200 and r.json()["status"] == "rejected"
    assert r.json()["involves_filing_or_deadline"] is True
    assert env.client.post(f"{base}/{uuid.uuid4()}/approve", headers=U1).status_code == 404
    # filters + counts
    pend = env.client.get(f"{base}?status=pending", headers=U1).json()
    assert pend["total"] == 2 and pend["counts"] == {"approved": 2, "rejected": 1, "pending": 2}
    assert env.client.get(f"{base}?status=bogus", headers=U1).status_code == 422
    # another owner sees nothing
    assert env.client.get(base, headers=auth_headers("u2")).status_code == 404
    assert env.client.post(f"{base}/{md['suggestion_id']}/approve",
                           headers=auth_headers("u2")).status_code == 404
    assert env.client.get(f"/pyapi/cases/{cid}/status", headers=U1).json()["suggestions_pending"] == 2
    actions = [a["action"] for a in env.store.audit]
    assert "suggestion_approve" in actions and "suggestion_reject" in actions


def test_second_brief_keeps_earlier_decisions(env):
    cid = _ready_case(env)
    env.client.post(f"/pyapi/cases/{cid}/brief", headers=U1)
    assert env.worker.run_once() == "done"
    base = f"/pyapi/cases/{cid}/suggestions"
    md = env.client.get(f"{base}?kind=missing_document", headers=U1).json()["items"][0]
    env.client.post(f"{base}/{md['suggestion_id']}/reject", headers=U1, json={"note": "have it"})
    r = env.client.post(f"/pyapi/cases/{cid}/brief", headers=U1)
    assert r.status_code == 202 and r.json()["version"] == 2
    assert env.worker.run_once() == "done"
    again = env.client.get(f"{base}?kind=missing_document", headers=U1).json()["items"]
    assert len(again) == 1 and again[0]["status"] == "rejected" and again[0]["decision_note"] == "have it"
    assert again[0]["brief_id"] == r.json()["brief_id"]                     # re-proposed by brief 2, decision kept
    assert env.client.get(f"/pyapi/cases/{cid}/briefs", headers=U1).json()["total"] == 2
    assert env.client.get(f"/pyapi/cases/{cid}/brief", headers=U1).json()["version"] == 2


def test_permanent_model_error_fails_the_brief_visibly(env):
    cid = _ready_case(env)

    def bad(prompt):
        raise BriefModelError("CASE_BRIEF_MODEL='x' is not a model the brief has been run on "
                              "(gemini-3.8-flash); Google says models/gemini-x is not available")
    env.worker.brief_llm = bad
    env.client.post(f"/pyapi/cases/{cid}/brief", headers=U1)
    assert env.worker.run_once() == "failed"
    b = env.client.get(f"/pyapi/cases/{cid}/brief", headers=U1).json()
    assert b["status"] == "failed" and b["error_code"] == "model_error"
    assert "CASE_BRIEF_MODEL" in b["error_detail"] and b["brief"] is None
    # the browser is not told which model or company: the stored row still says it
    assert b["error_detail"].endswith("(the AI model); the provider says the AI model is not available")
    assert "gemini" in env.store.briefs[b["brief_id"]]["error_detail"]
    # a new request is allowed after a failure
    assert env.client.post(f"/pyapi/cases/{cid}/brief", headers=U1).status_code == 202


def test_transient_error_retries_then_fails_the_row_when_attempts_run_out(env):
    cid = _ready_case(env)
    calls = []

    def flaky(prompt):
        calls.append(1)
        raise TimeoutError("gateway")
    env.worker.brief_llm = flaky
    env.client.post(f"/pyapi/cases/{cid}/brief", headers=U1)
    assert env.worker.run_once() == "retry"
    assert env.client.get(f"/pyapi/cases/{cid}/brief", headers=U1).json()["status"] == "running"
    assert env.worker.run_once() is None                                    # backoff not yet passed
    env.advance(5)
    assert env.worker.run_once() == "failed"                                 # CASE_BRIEF_MAX_ATTEMPTS = 2
    b = env.client.get(f"/pyapi/cases/{cid}/brief", headers=U1).json()
    assert b["status"] == "failed" and b["error_code"] == "model_unavailable" and len(calls) == 2


def test_case_purge_blanks_brief_and_suggestion_text(env):
    cid = _ready_case(env)
    env.client.post(f"/pyapi/cases/{cid}/brief", headers=U1)
    assert env.worker.run_once() == "done"
    bid = env.client.get(f"/pyapi/cases/{cid}/brief", headers=U1).json()["brief_id"]
    assert env.client.delete(f"/pyapi/cases/{cid}", headers=U1).status_code == 200
    env.advance(8 * 86400)
    assert env.worker.run_once() == "done"                                   # the purge job
    b = env.store.briefs[bid]
    assert b["brief"] is None and b["checks"] == [] and b["purged_at"]
    assert all(s["payload"] == {} for s in env.store.suggestions.values() if s["case_id"] == cid)


# ---- what a reader of the first live brief tripped over (15 Dec 2026)

def _strings(o):
    if isinstance(o, dict):
        for v in o.values():
            yield from _strings(v)
    elif isinstance(o, list):
        for v in o:
            yield from _strings(v)
    elif isinstance(o, str):
        yield o


def test_rule_codes_never_reach_the_brief(filtered):
    """"D1" is also a document label: "(D1 row 7)" reads like a page reference."""
    import re
    shown = list(_strings(filtered["sections"])) + list(_strings(filtered["suggestions"]))
    bad = [s for s in shown if re.search(r"\bD\d rows?\b|\(E\d\)|\bB1a\b", s)]
    assert bad == []


def test_contradicting_delivery_dates_reach_the_deadline_rows():
    rules, pb = load_rules(), load_playbook("cheque_dishonour_ni138")
    cite = [{"doc": "D2", "page": 1}]
    d = _draft(anchors=[{"kind": "notice_receipt_date", "date": "2026-03-17", "cites": cite}],
               contradictions=[{"topic": "Delivery of the notice",
                                "source_a": {"statement": "Delivered to the addressee on 17.03.2026.", "cites": cite},
                                "source_b": {"statement": "Returned to sender, refused, on 21.03.2026.", "cites": cite}}])
    out = apply_filter(d, pack=_pack(THREE_DOCS, THREE_SIDECARS), rules=rules, playbook=pb, today=TODAY)
    rows = {r["deadline_id"]: r for r in _section(out, "deadlines")["rows"]}
    assert rows["payment_15_days"]["status"] == "computed_uncertain"
    assert any("21 Mar 2026" in f and "D2 p.1" in f for f in rows["payment_15_days"]["flags"])
    assert rows["complaint_1_month"]["status"] == "computed_uncertain"
    assert "Court holidays are not checked." in _section(out, "deadlines")["note"]
    assert len(_section(out, "facts")["contradictions"]) == 1
    assert {c["detail"].split(":")[0] for c in _rules(out, "d1_01")} >= {"payment_15_days", "complaint_1_month"}


def test_wording_leaks_are_repaired_and_a_bare_month_is_flagged():
    rules, pb = load_rules(), load_playbook("cheque_dishonour_ni138")
    cite = [{"doc": "D2", "page": 1}]
    d = _draft(
        chronology=[{"date": "2025-08-01", "event": "Loans were paid between August 2025 and September 2025.", "cites": cite},
                    {"date": "2025-10-01", "event": "The cheque was handed over on 01.10.2025.", "cites": cite}],
        strengths_and_risks=[{"kind": "risk", "point": "The original cheque and memo are Not found in the uploaded documents.",
                              "cites": cite},
                             {"kind": "risk", "point": "The filing date is null.", "cites": cite}],
        missing_documents=[{"name": "Ledger", "why_it_matters": "Not found in the uploaded documents. Shows the loans."},
                           {"name": "Receipt", "why_it_matters": "Not found in the uploaded documents."}])
    out = apply_filter(d, pack=_pack(THREE_DOCS, THREE_SIDECARS), rules=rules, playbook=pb, today=TODAY)
    ev = _section(out, "chronology")["events"]
    assert "The papers give only the month, not the day." in ev[0]["flags"]
    assert not any("only the month" in f for f in ev[1]["flags"])
    pts = [p["point"] for p in _section(out, "strengths_and_risks")["items"]]
    assert pts == ["The original cheque and memo are not found in the uploaded documents.",
                   "The filing date is not stated in the documents."]
    md = _section(out, "missing_documents")["items"]
    assert [m["why_it_matters"] for m in md] == ["Shows the loans.", "Not found in the uploaded documents."]
    assert md[0]["statement"] == "Ledger: Not found in the uploaded documents"


def test_a_case_type_without_a_checklist_says_so_and_invents_nothing():
    """Advocate's answer A2. An empty Deadlines list alone would read as "no deadline"."""
    rules = load_rules()
    out = apply_filter(_draft(), pack=_pack(THREE_DOCS, THREE_SIDECARS), rules=rules, playbook=None, today=TODAY)
    for sid, key in (("missing_documents", "items"), ("evidence_table", "rows"), ("deadlines", "rows")):
        s = _section(out, sid)
        assert s[key] == [] and s["available"] is False
        assert s["note"].startswith("No checklist exists for this case type yet.")
    assert "check limitation" in _section(out, "deadlines")["note"]
    assert not [s for s in out["suggestions"] if s["kind"] == "missing_document"]
    assert [s for s in out["suggestions"] if s["kind"] == "next_step"]                 # the rest of the brief stays
    assert _section(out, "chronology")["events"] and _section(out, "executive_summary")["text"]
    lines = _section(out, "snapshot")["lines"]
    assert any("No checklist exists" in l for l in lines) and len(lines) <= 5
    assert {c["section"] for c in _rules(out, "a2_no_checklist")} == {"missing_documents", "evidence_table"}


def test_a_case_type_with_a_checklist_is_not_marked_unavailable(filtered):
    for sid in ("missing_documents", "evidence_table", "deadlines"):
        assert "available" not in _section(filtered, sid)


@pytest.mark.parametrize("text,flagged", [
    ("The technician said the compressor was defective.", False),
    ("The brakes were improper and defective.", False),
    ("The notice dated 2 June was defective.", True),
    ("The notice does not state the amount. It is defective.", True),
    ("Service of the summons was improper.", True),
    ("The sale is void.", True),
    ("The claim is time-barred.", True),
])
def test_the_defect_rule_is_about_papers_not_goods(text, flagged):
    d = _draft(strengths_and_risks=[{"kind": "risk", "point": text, "cites": [{"doc": "D2", "page": 1}]}])
    out = apply_filter(d, pack=_pack(THREE_DOCS, THREE_SIDECARS), rules=load_rules(),
                       playbook=load_playbook("cheque_dishonour_ni138"), today=TODAY)
    assert _section(out, "strengths_and_risks")["items"][0]["point"].startswith("Flag:") is flagged


def test_missing_evidence_reads_as_one_clean_phrase():
    d = _draft(issues=[{"issue": "Cause of the fault", "our_position": "", "their_likely_position": "",
                        "evidence_have": [], "evidence_lack": ["Report signed by the technician."]}])
    out = apply_filter(d, pack=_pack(THREE_DOCS, THREE_SIDECARS), rules=load_rules(),
                       playbook=load_playbook("cheque_dishonour_ni138"), today=TODAY)
    assert _section(out, "issues")["items"][0]["evidence_lack"] == [
        "Report signed by the technician: Not found in the uploaded documents"]


@pytest.mark.parametrize("text", [
    "The accused may contend that the notice was never served, or was sent to a wrong address.",
    "The drawer may argue that the debt did not exist.",
])
def test_an_argument_is_never_turned_into_its_opposite(text):
    """15 Dec live brief: "never served" came out as "Proof that ... was served: Not found ..."."""
    d = _draft(issues=[{"issue": "Service of the notice", "our_position": text, "their_likely_position": text,
                        "evidence_have": [], "evidence_lack": []}])
    out = apply_filter(d, pack=_pack(THREE_DOCS, THREE_SIDECARS), rules=load_rules(),
                       playbook=load_playbook("cheque_dishonour_ni138"), today=TODAY)
    i = _section(out, "issues")["items"][0]
    assert i["their_likely_position"] == text and i["our_position"] == text


@pytest.mark.parametrize("text,kept", [
    ("The complainant alleges that the notice was never received.", True),
    ("The reply states the amount was never paid.", True),
    ("The notice was never received.", False),
    ("The claim was never filed.", False),
    ("The notice was never received, the accused says.", False),       # the attribution must come first
])
def test_row_3_still_rewrites_the_systems_own_statements(text, kept):
    d = _draft(strengths_and_risks=[{"kind": "risk", "point": text, "cites": [{"doc": "D2", "page": 1}]}])
    out = apply_filter(d, pack=_pack(THREE_DOCS, THREE_SIDECARS), rules=load_rules(),
                       playbook=load_playbook("cheque_dishonour_ni138"), today=TODAY)
    point = _section(out, "strengths_and_risks")["items"][0]["point"]
    assert (point == text) is kept
    if not kept:
        assert "never" not in point and "Not found in the uploaded documents" in point
