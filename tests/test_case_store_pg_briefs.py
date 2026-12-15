"""Slice 4 SQL against a real Postgres: brief versions, one in flight per
case, finish/fail, suggestion carry-over (E2), decisions, status summary,
purge blanking. Same fixture rules as tests/test_case_store_pg.py."""
from __future__ import annotations

import asyncio
import os
import uuid

import pytest

URL = os.getenv("TEST_POSTGRES_URL", "").strip()
if os.getenv("CI", "").lower() in ("1", "true", "yes") and not URL:
    pytest.fail("CI=true but TEST_POSTGRES_URL is not set: the Postgres-backed case tests must run in CI",
                pytrace=False)
pytestmark = pytest.mark.skipif(not URL, reason="TEST_POSTGRES_URL not set (local run without Postgres)")


@pytest.fixture(scope="module")
def store():
    import psycopg
    from core.case_store import CaseStore
    schema = f"case_brief_test_{uuid.uuid4().hex[:10]}"
    with psycopg.connect(URL, autocommit=True) as conn:
        conn.execute(f'CREATE SCHEMA "{schema}"')
    s = CaseStore(URL, schema=schema, min_size=1, max_size=4)
    try:
        yield s
    finally:
        s.close()
        with psycopg.connect(URL, autocommit=True) as conn:
            conn.execute(f'DROP SCHEMA "{schema}" CASCADE')


def run(coro):
    return asyncio.run(coro)


def _ready_doc(store, cid, owner="u1"):
    did = str(uuid.uuid4())
    run(store.create_document(cid, owner, did, {"filename": "x.pdf", "ext": "pdf", "size_bytes": 10,
                                                 "s3_key": f"cases/{cid}/raw/{did}.pdf"}, 10, 10 ** 9))
    run(store.finish_complete(cid, did, owner, outcome="queued", enqueue_job=False))
    assert store.mark_processing_sync(did, cid)
    store.finish_document_sync(did, cid, status="ready", sha256="a" * 64, page_count=1, chars_total=10,
                               extractor="pymupdf", text_key=f"cases/{cid}/extracted/{did}/text.jsonl",
                               meta_key=f"cases/{cid}/extracted/{did}/meta.json")
    return did


def test_schema_v4_tables_exist(store):
    from core.case_store import SCHEMA_VERSION
    assert store.schema_version() == SCHEMA_VERSION >= 4


def test_request_brief_versions_and_one_in_flight(store):
    from core.case_store import CaseLimitError
    c = run(store.create_case("u1", {"title": "T", "matter_type": "cheque_dishonour_ni138"}))
    cid = c["case_id"]
    with pytest.raises(CaseLimitError) as ei:
        run(store.request_brief(cid, "u1", max_attempts=3))
    assert ei.value.code == "no_ready_documents"
    _ready_doc(store, cid)
    b1 = run(store.request_brief(cid, "u1", max_attempts=3))
    assert b1["version"] == 1 and b1["status"] == "queued" and b1["inputs"]["ready"] == 1
    assert store.brief_for_job_sync(b1["job_id"]) == b1["brief_id"]
    with pytest.raises(CaseLimitError) as ei:
        run(store.request_brief(cid, "u1", max_attempts=3))
    assert ei.value.code == "brief_in_progress"
    assert run(store.request_brief(cid, "u2", max_attempts=3)) is None          # not the owner
    job = store.claim_job_sync("w1", 60, types=("brief",))
    assert job and job["type"] == "brief" and job["doc_id"] is None and job["case_id"] == cid
    assert store.mark_brief_running_sync(b1["brief_id"], cid, job["job_id"])
    inputs = store.brief_inputs_sync(cid, b1["brief_id"])
    assert inputs["case"]["case_id"] == cid and len(inputs["documents"]) == 1
    assert store.finish_brief_sync(b1["brief_id"], cid, status="ready", brief={"sections": []},
                                   checks=[{"rule": "x"}],
                                   meta={"playbook_id": "cheque_dishonour_ni138",
                                         "model_requested": "gemini-3.8-flash",
                                         "model_version": "gemini-3.8-flash", "usd": 0.01})
    assert store.finish_job_sync(job["job_id"], "w1", "done")
    got = run(store.get_brief(cid, "u1"))
    assert got["status"] == "ready" and got["brief"] == {"sections": []} and got["checks"] == [{"rule": "x"}]
    assert got["model_version"] == "gemini-3.8-flash" and got["playbook_id"] == "cheque_dishonour_ni138"
    assert not store.finish_brief_sync(b1["brief_id"], cid, status="failed")        # already final
    b2 = run(store.request_brief(cid, "u1", max_attempts=3))
    assert b2["version"] == 2
    lst = run(store.list_briefs(cid, "u1", limit=10))
    assert [b["version"] for b in lst] == [2, 1] and all(b["brief"] is None for b in lst)
    assert run(store.get_brief(cid, "u1", brief_id=b1["brief_id"]))["version"] == 1
    assert run(store.get_brief(cid, "u2")) is None
    st = run(store.case_status(cid, "u1"))
    assert st["brief"]["version"] == 2 and st["brief"]["status"] == "queued"


def test_suggestions_carry_decisions_across_briefs_and_purge_blanks_them(store):
    from core.case_store import CaseLimitError
    c = run(store.create_case("u1", {"title": "T", "matter_type": "cheque_dishonour_ni138"}))
    cid = c["case_id"]
    _ready_doc(store, cid)
    b1 = run(store.request_brief(cid, "u1", max_attempts=3))
    sg = [{"kind": "missing_document", "key": "k1", "payload": {"name": "Postal receipt"}},
          {"kind": "next_step", "key": "k2", "payload": {"action": "File complaint"},
           "involves_filing_or_deadline": True}]
    assert store.upsert_suggestions_sync(cid, b1["brief_id"], sg) == 2
    items = run(store.list_suggestions(cid, "u1"))
    assert [i["key"] for i in items] == ["k1", "k2"] and items[1]["involves_filing_or_deadline"] is True
    s1 = items[0]
    assert run(store.get_suggestion(cid, s1["suggestion_id"], "u2")) is None
    dec = run(store.decide_suggestion(cid, s1["suggestion_id"], "u1", status="rejected", decided_by="u1",
                                      note="have it"))
    assert dec["status"] == "rejected" and dec["decided_role"] is None and dec["decided_at"]
    assert run(store.decide_suggestion(cid, s1["suggestion_id"], "u1", status="bogus", decided_by="u1",
                                       note=None)) is None
    store.finish_brief_sync(b1["brief_id"], cid, status="failed", error_code="model_error", error_detail="x")
    with pytest.raises(CaseLimitError) as ei:                                   # the job is still queued
        run(store.request_brief(cid, "u1", max_attempts=3))
    assert ei.value.code == "brief_in_progress"
    while True:                                   # other tests' brief jobs may be older in the queue
        job = store.claim_job_sync("w1", 60, types=("brief",))
        assert job is not None
        assert store.finish_job_sync(job["job_id"], "w1", "failed", error_code="model_error")
        if job["case_id"] == cid:
            break
    b2 = run(store.request_brief(cid, "u1", max_attempts=3))
    more = sg + [{"kind": "client_question", "key": "k3", "payload": {"question": "When?"}}]
    assert store.upsert_suggestions_sync(cid, b2["brief_id"], more) == 1
    items = {i["key"]: i for i in run(store.list_suggestions(cid, "u1"))}
    assert items["k1"]["status"] == "rejected" and items["k1"]["brief_id"] == b2["brief_id"]
    assert items["k1"]["decision_note"] == "have it" and items["k3"]["status"] == "pending"
    assert [i["key"] for i in run(store.list_suggestions(cid, "u1", status="pending"))] == ["k2", "k3"]
    assert [i["key"] for i in run(store.list_suggestions(cid, "u1", kind="next_step"))] == ["k2"]
    assert run(store.case_status(cid, "u1"))["suggestions_pending"] == 2
    # purge after soft delete blanks brief + suggestion text
    store.finish_brief_sync(b2["brief_id"], cid, status="ready", brief={"sections": [1]}, meta={})
    run(store.soft_delete_case(cid, "u1", purge_after_days=0))
    rows = store.purge_case_rows_sync(cid, 0)
    assert rows["briefs"] == 2 and rows["suggestions"] == 3
    with store._get_pool().connection() as conn:
        b = conn.execute("SELECT brief, checks, purged_at FROM case_briefs WHERE brief_id = %s",
                         (b2["brief_id"],)).fetchone()
        s = conn.execute("SELECT payload, decision_note FROM case_suggestions WHERE case_id = %s",
                         (cid,)).fetchall()
    assert b["brief"] is None and b["checks"] == [] and b["purged_at"]
    assert all(r["payload"] == {} and r["decision_note"] is None for r in s)


# ---- 15 Dec 2026: list screen, undo, closing, conflicts (schema v5)

def _finish_brief(store, cid, owner, brief, meta=None, suggestions=()):
    b = run(store.request_brief(cid, owner, max_attempts=3))
    while True:
        job = store.claim_job_sync("w1", 60, types=("brief",))
        assert job is not None and store.finish_job_sync(job["job_id"], "w1", "done")
        if job["case_id"] == cid:
            break
    assert store.finish_brief_sync(b["brief_id"], cid, status="ready", brief=brief, meta=meta or {})
    store.upsert_suggestions_sync(cid, b["brief_id"], list(suggestions))
    return b["brief_id"]


def _deadline(day, still_open=True):
    return {"deadline_id": "complaint_1_month", "rule": "File the complaint within 1 month", "computed_date": day,
            "status": "computed", "still_open": still_open}


def test_list_tabs_search_and_next_deadline_in_sql(store):
    from datetime import date
    today, owner = date(2026, 6, 1), "lister"

    def mk(title, **kw):
        return run(store.create_case(owner, {"title": title, **kw}))["case_id"]
    soon, later, plain, old = mk("Soon v. X", opposite_party="Zenith Realty"), mk("Later v. Y", cnr="MHPU010012342026"), \
        mk("50%_off v. Z", matter_type="matrimonial"), mk("Old")
    run(store.update_case(old, owner, {"status": "archived"}))
    missing = [{"kind": "missing_document", "key": "m", "payload": {}}, {"kind": "next_step", "key": "n", "payload": {}}]
    _ready_doc(store, soon, owner)
    _ready_doc(store, later, owner)
    _finish_brief(store, soon, owner, {"deadlines": [_deadline("2026-06-10"), _deadline("2026-06-02", False)]})
    _finish_brief(store, later, owner, {"deadlines": [_deadline("2026-09-10")]}, suggestions=missing[1:])

    def ids(**kw):
        items, total, _ = run(store.list_cases(owner, today=today, **kw))
        assert total == len(items)
        return {i["case_id"] for i in items}
    assert ids() == {soon, later, plain, old} and ids(view="archived") == {old}
    assert ids(view="active") == {soon, later, plain} and ids(view="brief_ready") == {soon, later}
    assert ids(view="needs_attention") == {soon} and ids(view="processing") == set()
    items, _, counts = run(store.list_cases(owner, today=today, q="zenith"))
    assert counts == {"active": 1, "archived": 0, "needs_attention": 1, "processing": 0, "brief_ready": 1}
    assert items[0]["next_deadline"] == {"deadline_id": "complaint_1_month", "rule": "File the complaint within 1 month",
                                         "date": "2026-06-10", "uncertain": False, "days_left": 9}
    assert items[0]["brief"]["version"] == 1 and items[0]["opposite_party"] == "Zenith Realty"
    assert ids(q="50%_off") == {plain} and ids(q="%") == {plain} and ids(q="_") == {plain}
    assert ids(q="mhpu 0100-1234") == {later} and ids(matter_type="matrimonial") == {plain}
    # a later brief in progress keeps the ready one's deadline; a missing paper raises attention
    run(store.request_brief(later, owner, max_attempts=3))
    row = next(i for i in run(store.list_cases(owner, today=today))[0] if i["case_id"] == later)
    assert row["brief"]["status"] == "queued" and row["next_deadline"]["date"] == "2026-09-10"
    assert row["suggestions_pending"] == 1 and row["needs_attention"] is False and ids(view="processing") == {later}
    page, total, _ = run(store.list_cases(owner, limit=1, offset=1, today=today))
    assert total == 4 and len(page) == 1


def test_undo_closing_and_conflict_choice_in_sql(store):
    c = run(store.create_case("u1", {"title": "T", "matter_type": "cheque_dishonour_ni138"}))
    cid = c["case_id"]
    _ready_doc(store, cid)
    card = {"statement": "Delivered on 14 May 2026", "cites": [{"doc_id": "a", "label": "D1", "page": 2}]}
    sheet = {"statement": "Delivered on 20 May 2026", "cites": [{"doc_id": "b", "label": "D2", "page": 1}]}
    conflict = {"suggestion_key": "c1", "topic": "Delivery", "source_a": card, "source_b": sheet, "choice": None}
    brief = {"sections": [{"id": "facts", "content": {"contradictions": [conflict]}},
                          {"id": "deadlines", "content": {"rows": []}}], "deadlines": [],
             "anchors": [{"kind": "notice_receipt_date", "date": "2026-05-14", "certainty": "document", "basis": "",
                          "cites": card["cites"]}]}
    meta = {"playbook_id": "cheque_dishonour_ni138", "matter_type": "cheque_dishonour_ni138", "today": "2026-06-01"}
    sg = [{"kind": "conflict", "key": "c1", "payload": {"topic": "Delivery"}},
          {"kind": "missing_document", "key": "m1", "payload": {"name": "AD card"}}]
    _finish_brief(store, cid, "u1", brief, meta, sg)
    by_key = {s["key"]: s for s in run(store.list_suggestions(cid, "u1"))}
    sid = by_key["c1"]["suggestion_id"]

    def pay():
        rows = run(store.get_brief(cid, "u1"))["brief"]["deadlines"]
        return next(r for r in rows if r["deadline_id"] == "payment_15_days")
    out = run(store.decide_suggestion(cid, sid, "u1", status="approved", decided_by="u1", choice="b"))
    assert out["choice"] == "b" and store.conflict_choices_sync(cid) == {"c1": "b"}
    assert pay()["counted_from_date"] == "2026-05-20" and pay()["status"] == "computed"
    row = next(i for i in run(store.list_cases("u1"))[0] if i["case_id"] == cid)
    assert row["next_deadline"]["date"] == "2026-07-05" and row["conflicts_pending"] == 0
    out = run(store.decide_suggestion(cid, sid, "u1", status="pending", decided_by=None))
    assert out["status"] == "pending" and out["choice"] is None and out["decided_at"] is None
    assert pay()["counted_from_date"] == "2026-05-14" and store.conflict_choices_sync(cid) == {}
    # a choice never lands on anything that is not a conflict
    m = by_key["m1"]["suggestion_id"]
    assert run(store.decide_suggestion(cid, m, "u1", status="approved", decided_by="u1", choice="a"))["choice"] is None
    run(store.decide_suggestion(cid, m, "u1", status="pending", decided_by=None))
    # the next brief raises neither: both close; the one after raises the paper again
    _finish_brief(store, cid, "u1", brief, meta)
    assert {s["status"] for s in run(store.list_suggestions(cid, "u1"))} == {"closed"}
    _finish_brief(store, cid, "u1", brief, meta, sg[1:])
    assert {s["key"]: s["status"] for s in run(store.list_suggestions(cid, "u1"))} == {"c1": "closed", "m1": "pending"}
    # purge leaves no text in the new columns either
    run(store.update_case(cid, "u1", {"opposite_party": "Someone"}))
    run(store.soft_delete_case(cid, "u1", purge_after_days=0))
    store.purge_case_rows_sync(cid, 0)
    with store._get_pool().connection() as conn:
        left = conn.execute("SELECT opposite_party FROM cases WHERE case_id = %s", (cid,)).fetchone()
        dls = conn.execute("SELECT open_deadline FROM case_briefs WHERE case_id = %s", (cid,)).fetchall()
    assert left["opposite_party"] == "" and all(r["open_deadline"] is None for r in dls)
