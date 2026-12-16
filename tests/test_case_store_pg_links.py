"""Client upload links against a real PostgreSQL: one live link per case, the
states, the link's own caps under concurrent uploads, the limits on emailing
one, deletion and purge. Same
TEST_POSTGRES_URL / CI rules and throwaway schema as tests/test_case_store_pg.py."""
from __future__ import annotations

import uuid
from concurrent.futures import ThreadPoolExecutor

import pytest

from core import case_store
from core.case_store import CaseLimitError
from tests.test_case_store_pg import CI, URL, run, schema_name, store  # noqa: F401  (fixtures)

if not URL and CI:
    pytest.fail("CI=true but TEST_POSTGRES_URL is not set: the Postgres-backed case tests must run in CI",
                pytrace=False)

pytestmark = pytest.mark.skipif(not URL, reason="TEST_POSTGRES_URL not set (local run without Postgres)")


def _case(store, owner="o1") -> str:
    return run(store.create_case(owner, {"title": "t"}))["case_id"]


def _link(store, cid, owner="o1", days=14, max_files=3, max_bytes=1000, token=None, send_to=""):
    return run(store.create_upload_link(cid, owner, token_hash=token or uuid.uuid4().hex, from_name="Adv. R",
                                        days=days, max_files=max_files, max_bytes=max_bytes, send_to=send_to))


def _email_link(store, cid, to="a@x.com", **kw):
    try:
        return _link(store, cid, send_to=to, **kw)
    except CaseLimitError as e:
        return e.code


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


def test_consent_stays_with_the_case_but_not_with_another_address(store, monkeypatch):
    monkeypatch.setattr(case_store, "LINK_EMAIL_GAP_SEC", 0)                         # no one-minute guard here
    cid = _case(store, "consent-owner")

    def link(to=""):
        return _link(store, cid, "consent-owner", token=uuid.uuid4().hex, send_to=to)

    first = link("a@x.com")
    assert first["consent_at"] is None
    run(store.consent_upload_link(first["link_id"], version="v1", lang="en"))
    when = run(store.get_upload_link(cid, "consent-owner"))["consent_at"]
    for to in ("a@x.com", "", "a@x.com"):                                            # sent again, copied, sent again
        got = link(to)
        assert (got["consent_at"], got["consent_version"]) == (when, "v1"), to
    assert link("b@x.com")["consent_at"] is None                                     # maybe someone else: asked
    run(store.consent_upload_link(run(store.get_upload_link(cid, "consent-owner"))["link_id"], version="v2", lang="mr"))
    assert link("b@x.com")["consent_version"] == "v2" and link("a@x.com")["consent_version"] == "v1"     # each their own
    langs = _sql(store, "SELECT DISTINCT consent_lang FROM case_upload_links WHERE case_id = %s AND consent_version = 'v2'",
                 (cid,))
    assert [r["consent_lang"] for r in langs] == ["mr"]
    other = _case(store, "consent-owner")                                            # another case starts fresh
    assert _link(store, other, "consent-owner")["consent_at"] is None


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


def test_what_became_of_the_email_is_kept_on_the_link(store):
    cid = _case(store)
    link = _link(store, cid)
    assert (link["sent_to"], link["sent_at"], link["send_error"]) == ("", None, None)                  # copied, not emailed
    link = _email_link(store, cid)
    assert (link["sent_to"], link["sent_at"]) == ("a@x.com", None)
    bad = run(store.mark_link_sent(link["link_id"], error="address_refused"))
    assert bad["sent_at"] is None and bad["send_error"] == "address_refused" and bad["state"] == "active"
    good = run(store.mark_link_sent(_email_link(store, cid)["link_id"]))                              # no wait after a failure
    assert good["sent_at"] and good["send_error"] is None
    assert run(store.get_upload_link(cid, "o1")) == good


def test_a_double_click_sends_one_email(store):
    cid = _case(store)
    with ThreadPoolExecutor(6) as pool:
        out = list(pool.map(lambda i: _email_link(store, cid, token=f"c{i}"), range(6)))
    assert out.count("just_sent") == 5
    assert run(store.get_upload_link(cid, "o1"))["state"] == "active"                                 # the refused five ended nothing
    assert _email_link(store, cid, to="b@x.com")["sent_to"] == "b@x.com"                              # a typo put right
    _sql(store, "UPDATE case_upload_links SET created_at = now() - interval '61 seconds' WHERE case_id = %s", (cid,))
    assert _email_link(store, cid, to="b@x.com")["sent_to"] == "b@x.com"


def test_emails_are_limited_per_case_and_per_lawyer_for_a_day(store, monkeypatch):
    monkeypatch.setattr(case_store, "LINK_EMAILS_PER_CASE", 2)
    monkeypatch.setattr(case_store, "LINK_EMAILS_PER_OWNER", 3)
    me = {"owner": "busy"}                                                   # the store is shared by this file's tests
    a, b, c = (_case(store, "busy") for _ in range(3))
    for to in ("1@x.com", "2@x.com"):
        run(store.mark_link_sent(_email_link(store, a, to=to, **me)["link_id"], error="mail_service_error"))   # failed ones count
    assert _email_link(store, a, to="3@x.com", **me) == "email_limit"
    assert run(store.get_upload_link(a, "busy"))["sent_to"] == "2@x.com"
    assert _link(store, a, **me)["state"] == "active"                         # a copied link is not an email
    assert isinstance(_email_link(store, b, **me), dict) and _email_link(store, c, **me) == "email_limit"
    assert isinstance(_email_link(store, _case(store, "calm"), owner="calm"), dict)           # nobody else is held up
    _sql(store, "UPDATE case_upload_links SET created_at = now() - interval '25 hours' WHERE owner_user_id = 'busy'")
    assert isinstance(_email_link(store, a, to="3@x.com", **me), dict)


def test_a_version_6_database_gains_the_fields_and_keeps_its_rows():
    import psycopg
    from core.case_store import MIGRATIONS, CaseStore
    name = f"case_v6_{uuid.uuid4().hex[:8]}"
    cid = uuid.uuid4()
    with psycopg.connect(URL, autocommit=True) as conn:
        conn.execute(f'CREATE SCHEMA "{name}"')
        conn.execute(f'SET search_path TO "{name}"')
        conn.execute("CREATE TABLE case_schema_version (version INTEGER PRIMARY KEY, applied_at TIMESTAMPTZ DEFAULT now())")
        for version, statements in MIGRATIONS[:6]:
            for st in statements:
                conn.execute(st)
            conn.execute("INSERT INTO case_schema_version (version) VALUES (%s)", (version,))
        conn.execute("INSERT INTO cases (case_id, owner_user_id, title, client_name) VALUES (%s, 'o1', 'old', 'Sharma')", (cid,))
        conn.execute("""INSERT INTO case_upload_links (link_id, case_id, owner_user_id, token_hash, max_files, max_bytes, expires_at)
                        VALUES (%s, %s, 'o1', 'h', 3, 1000, now() + interval '1 day')""", (uuid.uuid4(), cid))
    s = CaseStore(URL, schema=name)
    try:
        case = run(s.get_case(str(cid), "o1"))
        assert (case["title"], case["client_name"], case["client_email"], case["client_phone"]) == ("old", "Sharma", "", "")
        link = run(s.resolve_upload_link("h"))
        assert link["state"] == "active" and (link["sent_to"], link["sent_at"], link["send_error"]) == ("", None, None)
        case = run(s.update_case(str(cid), "o1", {"client_email": "a@x.com", "client_phone": "+919876543210"}))
        assert (case["client_email"], case["client_phone"]) == ("a@x.com", "+919876543210")
        assert run(s.list_cases("o1", 10, 0))[0][0]["client_email"] == "a@x.com"
    finally:
        s.close()
        with psycopg.connect(URL, autocommit=True) as conn:
            conn.execute(f'DROP SCHEMA "{name}" CASCADE')


def test_deleting_the_case_ends_the_link_and_the_purge_blanks_the_name(store):
    cid = run(store.create_case("o1", {"title": "t", "client_email": "a@x.com", "client_phone": "+919876543210"}))["case_id"]
    _link(store, cid, token="d1", send_to="a@x.com")
    run(store.soft_delete_case(cid, "o1", 0))
    assert run(store.resolve_upload_link("d1")) is None and run(store.get_upload_link(cid, "o1")) is None
    store.purge_case_rows_sync(cid)
    rows = _sql(store, "SELECT from_name, sent_to, revoked_at FROM case_upload_links WHERE case_id = %s", (cid,))
    assert [(r["from_name"], r["sent_to"]) for r in rows] == [("", "")] and rows[0]["revoked_at"] is not None
    (case,) = _sql(store, "SELECT client_email, client_phone FROM cases WHERE case_id = %s", (cid,))
    assert (case["client_email"], case["client_phone"]) == ("", "")
