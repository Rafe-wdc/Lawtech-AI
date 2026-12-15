"""What the case screens need (15 Dec 2026): the case list with search, tabs,
counts and the next open deadline; the opposite party; undo; suggestions that
close when a later brief no longer raises them; the advocate's choice between
two conflicting papers; quotes checked against the page.

Made-up papers only. ``env`` is the fixture of tests/test_case_brief.py: real
routes, real worker, in-memory store and S3, a fake model."""
from __future__ import annotations

import uuid
from datetime import date, timedelta

import pytest

from core.case_brief_filter import apply_filter
from core.case_deadlines import (
    apply_choices, compute_deadlines, conflict_key, india_today, next_open_deadline, refresh_days_left,
)
from core.case_playbook import load_playbook
from core.case_quotes import PageIndex
from core.case_rules import load_rules
from core.case_store import ATTENTION_DAYS, cnr_pattern, like_pattern
from tests.case_support import auth_headers, make_pdf
from tests.test_case_brief import (
    THREE_DOCS, THREE_SIDECARS, TODAY, U1, _case, _draft, _fake_llm, _ingest_all, _lines, _pack, _ready_case,
    _section, _upload, env,
)

__all__ = ["env"]


def _brief(env, cid, draft=None) -> dict:
    if draft is not None:
        env.worker.brief_llm = _fake_llm(draft)
    r = env.client.post(f"/pyapi/cases/{cid}/brief", headers=U1)
    assert r.status_code == 202, r.text
    assert env.worker.run_once() == "done"
    return env.client.get(f"/pyapi/cases/{cid}/brief", headers=U1).json()


def _sg(env, cid, **params) -> list[dict]:
    return env.client.get(f"/pyapi/cases/{cid}/suggestions", headers=U1, params=params).json()["items"]


def _list(env, headers=U1, **params) -> dict:
    if "q" in params:
        r = env.client.post("/pyapi/cases/search", headers=headers, json=params)
    else:
        r = env.client.get("/pyapi/cases", headers=headers, params=params)
    assert r.status_code == 200, r.text
    return r.json()


# ------------------------------------------------------------ opposite party

def test_the_opposite_party_is_saved_searched_and_told_to_the_model(env):
    cid = _case(env, client_name="Rakesh Sharma", opposite_party="  Mehta   Builders Pvt. Ltd. ")
    got = env.client.get(f"/pyapi/cases/{cid}", headers=U1).json()
    assert got["opposite_party"] == "Mehta Builders Pvt. Ltd."
    r = env.client.patch(f"/pyapi/cases/{cid}", json={"opposite_party": "Mehta Infra LLP"}, headers=U1)
    assert r.json()["opposite_party"] == "Mehta Infra LLP"
    assert _list(env, q="infra llp")["total"] == 1
    _upload(env, cid, "cheque.pdf", make_pdf(["Cheque No. 123456 dated 10/01/2026 for Rs 5,00,000."]))
    _ingest_all(env)
    _brief(env, cid)
    assert "- opposite_party: Mehta Infra LLP" in env.llm.calls[0]


def test_a_case_without_an_opposite_party_gives_the_model_the_prompt_it_had_before(env):
    cid = _ready_case(env)
    _brief(env, cid)
    assert "opposite_party" not in env.llm.calls[0]


# ----------------------------------------------------------------- case list

def test_list_shows_what_each_case_needs(env):
    cid = _ready_case(env)
    row = _list(env)["items"][0]
    assert row["brief"] is None and row["has_checklist"] is True and row["needs_attention"] is False
    env.client.post(f"/pyapi/cases/{cid}/brief", headers=U1)
    row = _list(env, view="processing")["items"][0]                   # the brief is being written
    assert row["case_id"] == cid and row["brief"]["status"] == "queued"
    env.worker.run_once()
    out = _list(env)
    row = out["items"][0]
    assert row["brief"]["status"] == "ready" and row["brief"]["version"] == 1
    assert row["missing_documents_pending"] == 1 and row["conflicts_pending"] == 1 and row["suggestions_pending"] == 5
    assert row["needs_attention"] is True
    assert out["counts"] == {"active": 1, "needs_attention": 1, "processing": 0, "brief_ready": 1, "archived": 0}


def test_tabs_counts_search_and_matter_type(env):
    a = _case(env, title="Rao Traders v. HDFC Bank", cnr="MHPU01-001234-2026")
    b = _case(env, title="Khan v. Khan", matter_type="matrimonial")
    c = _case(env, title="Old 100% matter")
    env.client.patch(f"/pyapi/cases/{c}", json={"status": "archived"}, headers=U1)
    _case(env, title="Deleted one")
    gone = _list(env, q="deleted one")["items"][0]["case_id"]
    env.client.delete(f"/pyapi/cases/{gone}", headers=U1)
    every = _list(env)
    assert every["total"] == 3 and every["counts"]["active"] == 2 and every["counts"]["archived"] == 1
    assert {x["case_id"] for x in _list(env, view="active")["items"]} == {a, b}
    assert [x["case_id"] for x in _list(env, view="archived")["items"]] == [c]
    khan = _list(env, matter_type="matrimonial")
    assert [x["case_id"] for x in khan["items"]] == [b] and khan["items"][0]["has_checklist"] is False
    assert khan["counts"]["active"] == 1
    assert [x["case_id"] for x in _list(env, q="mhpu01 001234")["items"]] == [a]        # CNR, spaces or dashes
    assert [x["case_id"] for x in _list(env, q="100%")["items"]] == [c]                  # % is a character here
    assert _list(env, q="no such thing")["total"] == 0
    assert env.client.post("/pyapi/cases/search", headers=U1, json={"view": "bogus"}).status_code == 422
    assert env.client.post("/pyapi/cases/search", json={"q": "x"}).status_code in (401, 403)
    r = env.client.get("/pyapi/cases", headers=U1, params={"view": "bogus"})
    assert r.status_code == 422 and r.json()["detail"]["code"] == "bad_view"
    assert _list(env, headers=auth_headers("u2"))["total"] == 0


def test_a_failed_document_needs_attention(env):
    cid = _case(env)
    _upload(env, cid, "broken.pdf", b"%PDF-1.4 not really a pdf")
    _ingest_all(env)
    row = _list(env, view="needs_attention")["items"][0]
    assert row["documents_failed"] == 1 and row["documents_processing"] == 0


def test_search_patterns():
    assert like_pattern("  a  b ") == "%a b%" and like_pattern("  ") is None and like_pattern(None) is None
    assert like_pattern("50%_x\\") == "%50\\%\\_x\\\\%"
    assert cnr_pattern("mhpu 01-00") == "%MHPU0100%" and cnr_pattern("v.") is None


# ------------------------------------------------------------ next deadline

@pytest.fixture(scope="module")
def pb():
    return load_playbook("cheque_dishonour_ni138")


def _a(kind, d, label="D1", page=1):
    return {"kind": kind, "date": d, "certainty": "document", "basis": "",
            "cites": [{"doc_id": label.lower(), "label": label, "page": page}]}


def test_the_next_deadline_is_the_earliest_step_not_shown_as_done(pb):
    sent = [_a("memo_receipt_date", "2026-04-18"), _a("notice_sent_date", "2026-05-10")]
    rows = [r.model_dump() for r in compute_deadlines(pb, sent + [_a("notice_receipt_date", "2026-05-14")], TODAY)]
    assert {r["deadline_id"]: r["still_open"] for r in rows} == {
        "validity": False, "notice_30_days": False, "payment_15_days": False, "complaint_1_month": True}
    assert next_open_deadline(rows) == {"deadline_id": "complaint_1_month", "date": "2026-06-30", "uncertain": False,
                                        "rule": "File the complaint within 1 month"}
    # no notice in the papers: that step is the open one, although its last date has passed
    late = [r.model_dump() for r in compute_deadlines(pb, sent[:1], date(2026, 7, 1))]
    assert next_open_deadline(late)["deadline_id"] == "notice_30_days"
    assert next_open_deadline([]) is None and next_open_deadline(None) is None


def test_list_deadline_counts_from_today_and_raises_attention_when_close(env):
    cid = _ready_case(env)
    got = india_today() - timedelta(days=30)                    # window ends in about two weeks
    anchors = [{"kind": "notice_sent_date", "date": (got - timedelta(days=3)).isoformat(),
                "cites": [{"doc": "D3", "page": 1}]},
               {"kind": "memo_date", "date": (got - timedelta(days=9)).isoformat(), "cites": [{"doc": "D2", "page": 1}]},
               {"kind": "notice_receipt_date", "date": got.isoformat(), "cites": [{"doc": "D3", "page": 2}]}]
    quiet = {"missing_documents": [], "contradictions": []}
    b = _brief(env, cid, _draft(anchors=anchors, **quiet))
    row = _list(env)["items"][0]
    dl = row["next_deadline"]
    assert dl["deadline_id"] == "complaint_1_month" and 0 < dl["days_left"] <= ATTENTION_DAYS + 3
    assert row["missing_documents_pending"] == row["conflicts_pending"] == 0
    assert row["needs_attention"] is (dl["days_left"] <= ATTENTION_DAYS)
    in_brief = next(r for r in b["brief"]["deadlines"] if r["deadline_id"] == "complaint_1_month")
    assert in_brief["days_left"] == dl["days_left"]


def test_days_left_is_counted_on_the_day_it_is_read():
    brief = {"deadlines": [{"computed_date": "2026-06-30", "days_left": 29}, {"computed_date": None, "days_left": None}],
             "sections": [{"id": "deadlines", "content": {"rows": [{"computed_date": "2026-06-30", "days_left": 29}]}}]}
    out = refresh_days_left(brief, date(2026, 7, 2))
    assert [r["days_left"] for r in out["deadlines"]] == [-2, None]
    assert out["sections"][0]["content"]["rows"][0]["days_left"] == -2
    assert brief["deadlines"][0]["days_left"] == 29 and refresh_days_left(None, TODAY) is None


# --------------------------------------------------------------------- undo

def test_a_decision_can_be_taken_back(env):
    cid = _ready_case(env)
    _brief(env, cid)
    sid = _sg(env, cid, kind="missing_document")[0]["suggestion_id"]
    base = f"/pyapi/cases/{cid}/suggestions/{sid}"
    env.client.post(f"{base}/reject", headers=U1, json={"note": "have it"})
    r = env.client.post(f"{base}/reopen", headers=U1)
    assert r.status_code == 200
    out = r.json()
    assert out["status"] == "pending" and out["decided_by"] is out["decided_at"] is out["decision_note"] is None
    assert env.client.post(f"{base}/reopen", headers=auth_headers("u2")).status_code == 404
    assert env.client.post(f"/pyapi/cases/{cid}/suggestions/{uuid.uuid4()}/reopen", headers=U1).status_code == 404
    assert "suggestion_reopen" in [a["action"] for a in env.store.audit]


# ------------------------------------------------- closing what is answered

def test_a_missing_paper_closes_when_the_next_brief_no_longer_misses_it(env):
    cid = _ready_case(env)
    _brief(env, cid)
    missing = _sg(env, cid, kind="missing_document")[0]
    assert missing["status"] == "pending"
    _brief(env, cid, _draft(missing_documents=[]))
    assert _sg(env, cid, kind="missing_document")[0]["status"] == "closed"
    assert _list(env)["items"][0]["missing_documents_pending"] == 0
    # it goes missing again (the paper was deleted): open again, same row
    _brief(env, cid, _draft())
    again = _sg(env, cid, kind="missing_document")
    assert len(again) == 1 and again[0]["status"] == "pending" and again[0]["suggestion_id"] == missing["suggestion_id"]
    assert env.client.get(f"/pyapi/cases/{cid}/suggestions", headers=U1, params={"status": "closed"}).status_code == 200


def test_a_decided_item_is_not_closed(env):
    cid = _ready_case(env)
    _brief(env, cid)
    sid = _sg(env, cid, kind="missing_document")[0]["suggestion_id"]
    env.client.post(f"/pyapi/cases/{cid}/suggestions/{sid}/approve", headers=U1)
    _brief(env, cid, _draft(missing_documents=[]))
    assert _sg(env, cid, kind="missing_document")[0]["status"] == "approved"


# ---------------------------------------------------------------- conflicts

ACK = {"topic": "Date the notice was delivered",
       "source_a": {"statement": "The postal card shows delivery on 14 May 2026.", "cites": [{"doc": "D3", "page": 2}]},
       "source_b": {"statement": "The tracking sheet shows delivery on 20 May 2026.", "cites": [{"doc": "D3", "page": 1}]}}


def _delivered(*conflicts):
    anchors = [{"kind": "memo_date", "date": "2026-04-16", "cites": [{"doc": "D2", "page": 1}]},
               {"kind": "notice_sent_date", "date": "2026-05-10", "cites": [{"doc": "D3", "page": 1}]},
               {"kind": "notice_receipt_date", "date": "2026-05-14", "cites": [{"doc": "D3", "page": 2}]}]
    return _draft(anchors=anchors, contradictions=list(conflicts), missing_documents=[])


def _rows(brief) -> dict:
    return {r["deadline_id"]: r for r in brief["brief"]["deadlines"]}


def _choose(env, cid, choice):
    sid = _sg(env, cid, kind="conflict")[0]["suggestion_id"]
    return env.client.post(f"/pyapi/cases/{cid}/suggestions/{sid}/approve", headers=U1,
                           json={"choice": choice} if choice else None)


def _side_with(env, cid, text) -> str:
    p = _sg(env, cid, kind="conflict")[0]["payload"]
    return "a" if text in p["source_a"]["statement"] else "b"


def test_choosing_a_side_counts_the_deadlines_from_it_and_undo_brings_the_doubt_back(env):
    cid = _ready_case(env)
    b = _brief(env, cid, _delivered(ACK))
    pay = _rows(b)["payment_15_days"]
    assert pay["status"] == "computed_uncertain" and pay["computed_date"] == "2026-05-29"
    r = _choose(env, cid, None)
    assert r.status_code == 422 and r.json()["detail"]["code"] == "choice_required"
    r = _choose(env, cid, _side_with(env, cid, "20 May"))
    assert r.status_code == 200 and r.json()["status"] == "approved"
    b = env.client.get(f"/pyapi/cases/{cid}/brief", headers=U1).json()
    pay, filing = _rows(b)["payment_15_days"], _rows(b)["complaint_1_month"]
    assert (pay["counted_from_date"], pay["computed_date"], pay["status"]) == ("2026-05-20", "2026-06-04", "computed")
    assert pay["flags"] == ["Counted from 20 May 2026, the date you chose. The papers also show 14 May 2026 (D3 p.2)."]
    assert (filing["computed_date"], filing["status"]) == ("2026-07-05", "computed")
    shown = _section(b["brief"], "deadlines")["rows"]
    assert [r["computed_date"] for r in shown] == [r["computed_date"] for r in b["brief"]["deadlines"]]
    assert _section(b["brief"], "facts")["contradictions"][0]["choice"] == r.json()["choice"]
    assert _list(env)["items"][0]["next_deadline"]["date"] == "2026-07-05"
    sid = r.json()["suggestion_id"]
    env.client.post(f"/pyapi/cases/{cid}/suggestions/{sid}/reopen", headers=U1)
    b = env.client.get(f"/pyapi/cases/{cid}/brief", headers=U1).json()
    assert _rows(b)["payment_15_days"]["status"] == "computed_uncertain"
    assert _section(b["brief"], "facts")["contradictions"][0]["choice"] is None


def test_the_choice_holds_in_the_next_brief_however_it_is_worded(env):
    cid = _ready_case(env)
    _brief(env, cid, _delivered(ACK))
    _choose(env, cid, _side_with(env, cid, "20 May"))
    reworded = {"topic": "Delivery of the notice",
                "source_a": {"statement": "Tracking: item delivered 20/05/2026", "cites": [{"doc": "D3", "page": 1}]},
                "source_b": {"statement": "AD card signed on receipt, 14.05.2026", "cites": [{"doc": "D3", "page": 2}]}}
    b = _brief(env, cid, _delivered(reworded))
    assert b["version"] == 2 and len(_sg(env, cid, kind="conflict")) == 1
    assert _rows(b)["payment_15_days"]["counted_from_date"] == "2026-05-20"


def test_keeping_both_leaves_the_deadline_uncertain_but_decided(env):
    cid = _ready_case(env)
    _brief(env, cid, _delivered(ACK))
    assert _choose(env, cid, "both").json()["choice"] == "both"
    b = env.client.get(f"/pyapi/cases/{cid}/brief", headers=U1).json()
    assert _rows(b)["payment_15_days"]["status"] == "computed_uncertain"
    assert _list(env)["items"][0]["conflicts_pending"] == 0


def test_a_choice_is_only_for_conflicts(env):
    cid = _ready_case(env)
    _brief(env, cid)
    step = _sg(env, cid, kind="next_step")[0]["suggestion_id"]
    r = env.client.post(f"/pyapi/cases/{cid}/suggestions/{step}/approve", headers=U1, json={"choice": "a"})
    assert r.status_code == 422 and r.json()["detail"]["code"] == "choice_not_allowed"
    bad = env.client.post(f"/pyapi/cases/{cid}/suggestions/{step}/approve", headers=U1, json={"choice": "c"})
    assert bad.status_code == 422
    sid = _sg(env, cid, kind="conflict")[0]["suggestion_id"]                  # dismissing needs no choice
    assert env.client.post(f"/pyapi/cases/{cid}/suggestions/{sid}/reject", headers=U1).status_code == 200


def test_a_choice_that_gives_no_single_date_never_removes_the_doubt(pb):
    cites = [{"doc_id": "x", "label": "D3", "page": 1}]
    served = {"statement": "The notice was delivered on 14 May 2026.", "cites": [{"doc_id": "x", "label": "D1", "page": 1}]}
    anchors = [_a("notice_receipt_date", "2026-05-14")]
    vague = {"source_a": served, "source_b": {"statement": "Delivered on 20 May 2026 or 22 May 2026.", "cites": cites}}
    never = {"source_a": served, "source_b": {"statement": "The notice was never served.", "cites": cites}}
    row = next(r for r in compute_deadlines(pb, anchors, TODAY, [{**vague, "choice": "b"}])
               if r.deadline_id == "payment_15_days")
    assert row.status == "computed_uncertain" and row.counted_from_date == "2026-05-14"
    # "never served" has no date to count from: the papers' date stays and nothing is invented
    row = next(r for r in compute_deadlines(pb, anchors, TODAY, [{**never, "choice": "b"}])
               if r.deadline_id == "payment_15_days")
    assert row.counted_from_date == "2026-05-14" and not any("you chose" in f for f in row.flags)


def test_a_choice_about_something_else_moves_no_deadline(pb):
    c = {"suggestion_key": "k", "topic": "Loan date",
         "source_a": {"statement": "The loan was given on 1 May 2025.", "cites": [{"doc_id": "x", "label": "D1", "page": 1}]},
         "source_b": {"statement": "The loan was given on 9 May 2025.", "cites": [{"doc_id": "y", "label": "D2", "page": 1}]}}
    brief = {"sections": [{"id": "facts", "content": {"contradictions": [c]}}], "deadlines": [],
             "anchors": [_a("notice_receipt_date", "2026-05-14")]}
    plain = apply_choices(brief, {}, pb, TODAY)
    chosen = apply_choices(brief, {"k": "b"}, pb, TODAY)
    assert plain["deadlines"] == chosen["deadlines"] and chosen["sections"][0]["content"]["contradictions"][0]["choice"] == "b"


def test_conflict_key_ignores_wording_and_order():
    a = {"statement": "Delivered on 14 May 2026", "cites": [{"doc_id": "d1", "label": "D1", "page": 2}]}
    b = {"statement": "Delivered on 20 May 2026", "cites": [{"doc_id": "d2", "label": "D2", "page": 1}]}
    a2 = {"statement": "AD card dated 14/05/2026", "cites": [{"doc_id": "d1", "label": "D4", "page": 3}]}
    assert conflict_key({"source_a": a, "source_b": b}) == conflict_key({"source_a": b, "source_b": a2})
    other = {"statement": "Delivered on 21 May 2026", "cites": b["cites"]}
    assert conflict_key({"source_a": a, "source_b": b}) != conflict_key({"source_a": a, "source_b": other})


# ------------------------------------------------------------- quote check

def test_quotes_are_looked_up_on_the_page():
    ix = PageIndex(_lines(["Cheque Return Memo\nReason :  Funds   Insufficient\nReturn date 03/06/2026",
                           "धनादेश अनादरित झाला आहे.", "and the balance shall be paid"]))
    assert ix.check("reason: funds insufficient", 1) == ("found", 1)
    assert ix.check("Reason: Funds insufficient … Return date 03/06/2026", 1) == ("found", 1)
    assert ix.check("धनादेश अनादरित झाला", 2) == ("found", 2)
    assert ix.check("Funds Insufficient", 2) == ("other_page", 1)
    assert ix.check("Account closed", 1) == ("not_found", None)
    assert ix.check("आहे. and the balance", 2) == ("found", 2)                       # runs over the page break
    assert ix.check("no", 1) == ix.check("", 1) == ix.check(None, 1) == (None, None)
    assert ix.check("funds insufficient", None) == ("found", None)
    assert PageIndex([]).check("anything at all", 1) == (None, None)


def test_a_shortened_page_is_never_called_a_wrong_quote():
    ix = PageIndex([{"page": 1, "text": "start of a very long page [cut]"}])
    assert ix.check("start of a very", 1) == ("found", 1) and ix.check("the far end", 1) == (None, None)


def test_a_quote_that_is_not_on_the_page_is_marked_and_kept():
    draft = _draft(chronology=[
        {"date": "2026-04-16", "event": "Cheque returned with memo.",
         "cites": [{"doc": "D2", "page": 1, "quote": "Reason: Funds Insufficient"}]},
        {"date": "2026-01-10", "event": "Cheque drawn.", "cites": [{"doc": "D1", "page": 1, "quote": "for Rs 9,00,000"}]}])
    out = apply_filter(draft, pack=_pack(THREE_DOCS, THREE_SIDECARS), rules=load_rules(),
                       playbook=load_playbook("cheque_dishonour_ni138"), today=TODAY)
    cites = {e["event"]: e["cites"][0] for e in _section(out, "chronology")["events"]}
    assert cites["Cheque returned with memo."]["quote_check"] == "found"
    assert cites["Cheque drawn."]["quote_check"] == "not_found" and cites["Cheque drawn."]["quote"] == "for Rs 9,00,000"
    assert [c["detail"] for c in out["checks"] if c["rule"] == "quote_not_found"] == ["D1 p.1"]      # no text in checks


def test_words_in_another_order_are_not_called_a_wrong_quote():
    # a table read column by column: every word is there, the sentence is not
    ix = PageIndex([{"page": 1, "text": "Article Number Booked On"}, {"page": 1, "text": "EP000000000IN 12/11/2026"},
                    {"page": 2, "text": "Item delivered"}])
    assert ix.check("Article Number EP000000000IN Booked On 12/11/2026", 1) == (None, None)
    assert ix.check("Article Number EP000000000IN Booked On 13/11/2026", 1) == ("not_found", None)     # wrong date
    assert ix.check("Article Number EP000000000IN refused", 1) == ("not_found", None)                  # added word


# ------------------------------------------------- one paper, many wordings

def _missing(*names, element="dishonoured"):
    return [{"name": n, "element": element, "why_it_matters": "x", "who_can_supply": "client", "priority": "high"}
            for n in names]


def test_a_decision_on_a_missing_paper_survives_a_new_wording(env):
    cid = _ready_case(env)
    _brief(env, cid, _draft(missing_documents=_missing("Bank Return Memo dated 10.01.2026")))
    first = _sg(env, cid, kind="missing_document")[0]
    assert env.client.post(f"/pyapi/cases/{cid}/suggestions/{first['suggestion_id']}/reject", headers=U1).status_code == 200
    _brief(env, cid, _draft(missing_documents=_missing("Original Bank Return Memo (dated 10.01.2026)")))
    rows = _sg(env, cid, kind="missing_document")
    assert [(s["suggestion_id"], s["status"]) for s in rows] == [(first["suggestion_id"], "rejected")]
    assert rows[0]["payload"]["name"] == "Original Bank Return Memo (dated 10.01.2026)"      # the latest wording


def test_two_papers_of_one_sort_stay_two(env):
    cid = _ready_case(env)
    _brief(env, cid, _draft(missing_documents=_missing(
        "Original Cheque No. 000123", "Original Cheque No. 000124",          # told apart by the number
        "Postal receipt for the notice to the firm", "Postal receipt for the notice to the partner")))
    assert len(_sg(env, cid, kind="missing_document")) == 4


def test_paper_sorts_follow_the_paper_not_the_words(pb):
    same = lambda *names: len({pb.paper_sort(n) for n in names}) == 1 and pb.paper_sort(names[0]) is not None
    assert same("Original Cheque (Cheque No. 000123)", "Cheque No. 000123 (original or scanned copy)")
    assert same("Books of account / Ledger / Diary", "Personal ledger, account diary, or bank statements")
    assert same("Original Postal Receipts", "Postal booking receipts for Registered Post A.D. articles")
    assert same("Returned Postal Covers/Envelopes", "Original returned envelopes with endorsements")
    assert pb.paper_sort("Copy of the demand notice for Cheque No. 000123") is None       # not the cheque
    assert pb.paper_sort("Bank's covering letter") is None                                # not a returned cover
    assert pb.paper_sort("Bank statement showing the date of presentation") == "presentation_proof"
