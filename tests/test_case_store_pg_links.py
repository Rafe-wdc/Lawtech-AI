"""Client upload links against a real PostgreSQL: one live link per case, the
states, the link's own caps under concurrent uploads, deletion and purge. Same
TEST_POSTGRES_URL / CI rules and throwaway schema as tests/test_case_store_pg.py."""
from __future__ import annotations

import uuid
from concurrent.futures import ThreadPoolExecutor

import pytest

from core.case_store import CaseLimitError
from tests.test_case_store_pg import CI, URL, run, schema_name, store  # noqa: F401  (fixtures)

if not URL and CI:
    pytest.fail("CI=true but TEST_POSTGRES_URL is not set: the Postgres-backed case tests must run in CI",
                pytrace=False)

pytestmark = pytest.mark.skipif(not URL, reason="TEST_POSTGRES_URL not set (local run without Postgres)")


def _case(store, owner="o1") -> str:
    return run(store.create_case(owner, {"title": "t"}))["case_id"]


def _link(store, cid, owner="o1", days=14, max_files=3, max_bytes=1000, token=None):
    return run(store.create_upload_link(cid, owner, token_hash=token or uuid.uuid4().hex, from_name="Adv. R",
                                        days=days, max_files=max_files, max_bytes=max_bytes))


def _doc(store, cid, link_id, size=10, owner="o1"):
    did = str(uuid.uuid4())
    return run(store.create_document(cid, owner, did, {
        "filename": "a.pdf", "ext": "pdf", "declared_mime": "application/pdf", "size_bytes": size,
        "client_sha256": None, "s3_key": f"cases/{cid}/raw/{did}.pdf", "source": "client", "link_id": link_id},
        max_docs=500, max_bytes=10 ** 9))


def _sql(store, text, args=()):
    with store._get_pool().connection() as conn:
        cur = conn.execute(text, args)
        rows = cur.fetchall() if cur.description else []
        conn.commit()
    return rows


def test_a_link_from_creation_to_the_end(store):
    cid = _case(store)
    assert run(store.get_upload_link(cid, "o1")) is None and _link(store, cid, owner="someone else") is None
    made = _link(store, cid, token="h1")
    assert made["state"] == "active" and (made["expires_at"] - made["created_at"]).days == 14
    assert "token_hash" not in made
    got = run(store.resolve_upload_link("h1"))
    assert got["link_id"] == made["link_id"] and got["owner_user_id"] == "o1"
    assert run(store.resolve_upload_link("h2")) is None
    assert run(store.open_upload_link(made["link_id"])) is True and run(store.open_upload_link(made["link_id"])) is False
    run(store.consent_upload_link(made["link_id"], version="v1", lang="mr"))
    got = run(store.resolve_upload_link("h1"))
    assert got["consent_version"] == "v1" and got["consent_at"] and got["first_opened_at"]

    doc = _doc(store, cid, made["link_id"], size=40)
    assert doc["source"] == "client" and doc["link_id"] == made["link_id"]
    _doc(store, cid, None, size=7)                                                  # not through the link
    run(store.finish_complete(cid, doc["doc_id"], "o1", outcome="queued", enqueue_job=True))
    got = run(store.get_upload_link(cid, "o1"))
    assert (got["files_received"], got["bytes_received"], got["files_reserved"]) == (1, 40, 1) and got["last_received_at"]
    assert [d["doc_id"] for d in run(store.list_link_documents(made["link_id"]))] == [doc["doc_id"]]
    run(store.soft_delete_document(cid, doc["doc_id"], "o1", 7))
    assert run(store.get_upload_link(cid, "o1"))["files_received"] == 0
    assert run(store.list_link_documents(made["link_id"])) == []

    assert run(store.close_upload_link(cid, "someone else")) is None
    assert run(store.get_upload_link(cid, "o1"))["state"] == "active"
    assert run(store.close_upload_link(cid, "o1"))["state"] == "off"
    assert run(store.resolve_upload_link("h1"))["state"] == "off"


def test_states_follow_the_clock_and_the_case(store):
    cid = _case(store)
    link = _link(store, cid, token="s1")
    _sql(store, "UPDATE case_upload_links SET expires_at = now() - interval '1 second' WHERE case_id = %s", (cid,))
    assert run(store.resolve_upload_link("s1"))["state"] == "expired"
    with pytest.raises(CaseLimitError, match="link_off"):
        _doc(store, cid, link["link_id"])
    new = _link(store, cid, token="s2")                                              # replaces the expired one
    assert run(store.get_upload_link(cid, "o1"))["link_id"] == new["link_id"]
    run(store.update_case(cid, "o1", {"status": "archived"}))
    assert run(store.resolve_upload_link("s2"))["state"] == "off"
    with pytest.raises(CaseLimitError, match="case_not_active"):
        _link(store, cid)
    run(store.update_case(cid, "o1", {"status": "active"}))
    assert run(store.resolve_upload_link("s2"))["state"] == "active"


def test_two_links_made_at_once_leave_one_alive(store):
    cid = _case(store)
    with ThreadPoolExecutor(6) as pool:
        made = list(pool.map(lambda i: _link(store, cid, token=f"t{i}"), range(6)))
    states = [run(store.resolve_upload_link(f"t{i}"))["state"] for i in range(6)]
    assert len(made) == 6 and sorted(states) == ["active"] + ["off"] * 5


def test_the_links_caps_hold_when_many_files_arrive_at_once(store):
    cid = _case(store)
    link = _link(store, cid, max_files=3, max_bytes=1000)

    def send(size):
        try:
            return _doc(store, cid, link["link_id"], size=size)["status"]
        except CaseLimitError as e:
            return e.code
    with ThreadPoolExecutor(8) as pool:
        out = list(pool.map(send, [10] * 8))
    assert sorted(out) == ["link_file_cap"] * 5 + ["uploading"] * 3
    other = _case(store)
    link = _link(store, other, max_files=50, max_bytes=100)
    cid = other
    with ThreadPoolExecutor(8) as pool:
        out = list(pool.map(send, [40] * 8))
    assert sorted(out) == ["link_bytes_cap"] * 6 + ["uploading"] * 2
    # a link of one case is no key to another
    with pytest.raises(CaseLimitError, match="link_off"):
        _doc(store, _case(store), link["link_id"])


def test_deleting_the_case_ends_the_link_and_the_purge_blanks_the_name(store):
    cid = _case(store)
    _link(store, cid, token="d1")
    run(store.soft_delete_case(cid, "o1", 0))
    assert run(store.resolve_upload_link("d1")) is None and run(store.get_upload_link(cid, "o1")) is None
    store.purge_case_rows_sync(cid)
    rows = _sql(store, "SELECT from_name, revoked_at FROM case_upload_links WHERE case_id = %s", (cid,))
    assert [r["from_name"] for r in rows] == [""] and rows[0]["revoked_at"] is not None
