"""The judgment_facts table (core/judgment_facts_store.py).

Runs on SQLite always, and on Postgres too when TEST_POSTGRES_URL points at a
scratch database (the table is dropped before and after).
"""

from __future__ import annotations

import os
import sqlite3

import pytest

from core import judgment_facts_store as st
from core.judgment_facts import FactRow, FieldValue

PG_URL = os.getenv("TEST_POSTGRES_URL", "")


@pytest.fixture(params=["sqlite", "postgres"])
def store(request, tmp_path):
    if request.param == "sqlite":
        s = st.JudgmentFactsStore(sqlite_path=str(tmp_path / "facts" / "judgment_facts.db"))
        yield s
        return
    if not PG_URL:
        pytest.skip("TEST_POSTGRES_URL not set")
    import psycopg
    with psycopg.connect(PG_URL, autocommit=True) as c:
        c.execute(f"DROP TABLE IF EXISTS {st.TABLE}")
    s = st.JudgmentFactsStore(postgres_url=PG_URL)
    yield s
    s.close()
    with psycopg.connect(PG_URL, autocommit=True) as c:
        c.execute(f"DROP TABLE IF EXISTS {st.TABLE}")


def _row(record_id="HCBM010262992025_2025-11-25_8", opinion_no=1, version="jf-0", **fields) -> FactRow:
    base = {
        "court": FieldValue("bombay high court"),
        "coram": FieldValue(["AMIT BORKAR"], "CORAM : AMIT BORKAR, J.", "head", True),
        "bench_size": FieldValue(1),
        "decision_date": FieldValue("2025-11-25", "DATED : NOVEMBER 25, 2025", "head", True),
        "posture": FieldValue("writ", "has approached this Court to challenge the order", "1", True),
        "outcome": FieldValue("allowed", "Mumbai is set aside.", "16", True),
        "statutes": FieldValue(["MCS Act 154B-1"], "section 154B-1", "5", True),
        "is_substantive": FieldValue(True),
        "filed_by": FieldValue(None, "The writ petition is allowed with costs.", None, False),   # quote not found
    }
    base.update(fields)
    return FactRow(index_key="judgments", record_id=record_id, opinion_no=opinion_no, extractor_version=version,
                   fields=base, decision_date_source="header", decision_date_flags=["index_date_differs"])


def test_round_trip_keeps_every_value_quote_paragraph_and_flag(store):
    assert store.upsert([_row()]) == 1
    [got] = store.get("judgments", "HCBM010262992025_2025-11-25_8", "jf-0")
    want = _row()
    assert got.key == want.key and got.extractor_version == "jf-0"
    for name, fv in want.fields.items():
        assert got.get(name) == fv, name
    assert (got.decision_date_source, got.decision_date_flags) == ("header", ["index_date_differs"])
    assert got.get("relief_sought") == FieldValue()          # never set


def test_one_row_per_opinion_per_extractor_version(store):
    store.upsert([_row(), _row(opinion_no=2, opinion_type=FieldValue("dissent", "I differ", "1#2", True)),
                  _row(version="jf-1")])
    assert [r.opinion_no for r in store.get("judgments", "HCBM010262992025_2025-11-25_8", "jf-0")] == [1, 2]
    assert len(store.rows("jf-1")) == 1 and len(store.rows("jf-0")) == 2


def test_upsert_replaces_the_same_key(store):
    store.upsert([_row()])
    store.upsert([_row(outcome=FieldValue("dismissed", "The petition is dismissed.", "16", True))])
    [got] = store.rows("jf-0")
    assert got.get("outcome").value == "dismissed"


def test_rows_for_chosen_records(store):
    store.upsert([_row(record_id=f"r{i}") for i in range(5)])
    got = store.rows("jf-0", records=[("judgments", "r1"), ("judgments", "r3"), ("sci_judgments", "r1")])
    assert sorted(r.record_id for r in got) == ["r1", "r3"]


def test_a_value_not_allowed_is_refused_before_anything_is_written(store):
    with pytest.raises(ValueError):
        store.upsert([_row(record_id="ok"), _row(record_id="bad", outcome=FieldValue("granted", "q", "1", True))])
    assert store.rows("jf-0") == []


def test_values_are_plain_columns_for_sql_counts(tmp_path):
    path = str(tmp_path / "f.db")
    s = st.JudgmentFactsStore(sqlite_path=path)
    s.upsert([_row(record_id="a"), _row(record_id="b", outcome=FieldValue("dismissed", "q", "16", True))])
    with sqlite3.connect(path) as c:
        counts = dict(c.execute(f"SELECT outcome, COUNT(*) FROM {st.TABLE} WHERE extractor_version = 'jf-0' "
                                f"AND posture = 'writ' GROUP BY outcome").fetchall())
        year, substantive, found = c.execute(f"SELECT decision_year, is_substantive, filed_by_quote_found "
                                             f"FROM {st.TABLE} WHERE record_id = 'a'").fetchone()
    assert counts == {"allowed": 1, "dismissed": 1}
    assert (year, substantive, found) == (2025, 1, 0)


def test_delete_version(store):
    store.upsert([_row(), _row(version="jf-1")])
    assert store.delete_version("jf-0") == 1
    assert store.rows("jf-0") == [] and len(store.rows("jf-1")) == 1


def _model_row(model, outcome="allowed", record_id="HCBM010262992025_2025-11-25_8"):
    r = _row(record_id=record_id, version="jf-1", outcome=FieldValue(outcome, "Mumbai is set aside.", "16", True))
    r.model_version = model
    return r


def test_model_version_is_saved_and_read_back(store):
    store.upsert([_model_row("gemini-3.5-flash-lite")])
    [got] = store.rows("jf-1")
    assert got.model_version == "gemini-3.5-flash-lite"


def test_two_models_of_one_version_sit_side_by_side(store):
    # The 3.5 Flash-Lite vs 3.8 Flash comparison: same record, same extractor
    # version, different answers. Neither overwrites the other.
    store.upsert([_model_row("gemini-3.5-flash-lite", "allowed"), _model_row("gemini-3.8-flash", "dismissed")])
    [lite] = store.rows("jf-1", model_version="gemini-3.5-flash-lite")
    [flash] = store.rows("jf-1", model_version="gemini-3.8-flash")
    assert (lite.get("outcome").value, flash.get("outcome").value) == ("allowed", "dismissed")
    [got] = store.get("judgments", "HCBM010262992025_2025-11-25_8", "jf-1", model_version="gemini-3.8-flash")
    assert got.model_version == "gemini-3.8-flash"
    recs = [("judgments", "HCBM010262992025_2025-11-25_8")]
    assert len(store.rows("jf-1", records=recs, model_version="gemini-3.8-flash")) == 1


def test_reading_a_version_with_two_models_without_choosing_one_is_an_error(store):
    store.upsert([_model_row("gemini-3.5-flash-lite"), _model_row("gemini-3.8-flash")])
    with pytest.raises(ValueError, match="more than one model"):
        store.rows("jf-1")
    with pytest.raises(ValueError, match="more than one model"):
        store.rows("jf-1", records=[("judgments", "HCBM010262992025_2025-11-25_8")])
    with pytest.raises(ValueError, match="more than one model"):
        store.get("judgments", "HCBM010262992025_2025-11-25_8", "jf-1")


def test_delete_one_model_of_a_version(store):
    store.upsert([_model_row("gemini-3.5-flash-lite"), _model_row("gemini-3.8-flash")])
    assert store.delete_version("jf-1", model_version="gemini-3.8-flash") == 1
    [left] = store.rows("jf-1")
    assert left.model_version == "gemini-3.5-flash-lite"


def test_make_facts_store_picks_the_backend(monkeypatch, tmp_path):
    from core import settings as S
    monkeypatch.setattr(S, "POSTGRES_URL", "")
    monkeypatch.setattr(S, "JUDGMENT_FACTS_DB_PATH", str(tmp_path / "x.db"))
    s = st.make_facts_store()
    assert not s.pg and s._sqlite_path.endswith("x.db")
    monkeypatch.setattr(S, "POSTGRES_URL", "postgresql://u:p@localhost:1/db")
    assert st.make_facts_store().pg


def test_the_store_does_not_touch_the_chat_store():
    import inspect
    src = inspect.getsource(st)
    assert "chat_store" not in src.replace("uses nothing of the chat store", "")
