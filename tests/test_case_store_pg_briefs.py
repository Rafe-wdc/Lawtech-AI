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
                                      decided_role="advocate", note="have it"))
    assert dec["status"] == "rejected" and dec["decided_role"] == "advocate" and dec["decided_at"]
    assert run(store.decide_suggestion(cid, s1["suggestion_id"], "u1", status="bogus", decided_by="u1",
                                       decided_role="advocate", note=None)) is None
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
