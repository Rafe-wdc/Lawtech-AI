"""Judge label and profile storage (core/judge_store.py) on a temporary SQLite file."""

from __future__ import annotations

import pytest

from core import chat_store as cs
from core import judge_store as js
from core.judge_profile_schema import JudgmentLabel, StoredLabel


@pytest.fixture()
def store(tmp_path, monkeypatch):
    monkeypatch.setattr(cs, "chat_store", cs._SqliteChatHistoryStore(str(tmp_path / "db" / "chat.db")))
    return js._Store()


def _label():
    return JudgmentLabel(case_type="tax", proceeding="appeal",
                         filer={"name": "Anil Minda", "kind": "private_individual"},
                         other_side={"name": "CIT", "kind": "state_or_government"},
                         outcome="dismissed", winner="other_side",
                         operative_quote="all these appeals fail", summary="s", confidence="high")


def test_labels_round_trip_and_are_replaced_on_retry(store):
    failed = StoredLabel(index_key="sci_judgments", db_id="42545", status="failed", skip_reason="timeout")
    store.save_labels([failed, StoredLabel(index_key="judgments", db_id="h1", status="skipped",
                                           skip_reason="too short")])
    got = store.get_labels([("sci_judgments", "42545"), ("judgments", "h1"), ("judgments", "nope")])
    assert set(got) == {("sci_judgments", "42545"), ("judgments", "h1")}
    assert got[("sci_judgments", "42545")].status == "failed"

    store.save_labels([StoredLabel(index_key="sci_judgments", db_id="42545", label=_label(), cost_usd=0.005)])
    again = store.get_labels([("sci_judgments", "42545")])[("sci_judgments", "42545")]
    assert again.status == "labelled" and again.label.outcome == "dismissed" and again.cost_usd == 0.005


def test_labels_are_kept_apart_by_version(store):
    store.save_labels([StoredLabel(index_key="sci_judgments", db_id="1", label_version="jl-0", status="skipped")])
    assert store.get_labels([("sci_judgments", "1")]) == {}
    assert store.get_labels([("sci_judgments", "1")], label_version="jl-0")


def test_many_ids_are_read_in_chunks(store, monkeypatch):
    monkeypatch.setattr(js, "_IN_CHUNK", 3)
    store.save_labels([StoredLabel(index_key="judgments", db_id=f"h{i}", status="skipped") for i in range(10)])
    assert len(store.get_labels([("judgments", f"h{i}") for i in range(12)])) == 10


def test_profile_upsert_get_and_list(store):
    assert store.get_profile("sc-kurian-joseph") is None
    store.save_profile("sc-kurian-joseph", {"decided": 1})
    store.save_profile("sc-kurian-joseph", {"decided": 2})
    p = store.get_profile("sc-kurian-joseph")
    assert p["decided"] == 2 and p["built_at"]
    assert [r["judge_id"] for r in store.list_profiles()] == ["sc-kurian-joseph"]
