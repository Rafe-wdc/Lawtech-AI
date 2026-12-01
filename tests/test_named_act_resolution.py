"""A question that names an act is answered from that act's own file.

Lawyer test report, 2026-11-25: "provisions from other States". Measured on
2026-11-30: the Legislation agent picked its act by content score among
files sharing any word with the name, so "Maharashtra Rent Control Act" was
searched in the Gangtok Rent Control Eviction Act, "Delhi Rent Control Act"
in the Goa, Daman and Diu Act, "Kerala Panchayat Raj Act" in the
Uttarakhand one, and "Registration Act" in the Jammu and Kashmir Act of
1977. The relevance judge usually rejected those as wrong_jurisdiction, so
the answer came from web search instead of the act in the index.

Now the act is resolved by name first (core.statute_retrieval.resolve_act,
the resolver drafting uses), in the main path and in the multi-section
search. The resolver itself used to look only at the first 40 file names
that matched, so a principal Act with many amending Acts ("Code of Criminal
Procedure", "Limitation Act") did not resolve.
"""

from __future__ import annotations

import json
from unittest.mock import patch

import pytest

import agents.legislation as leg
import core.statute_retrieval as sr
import tools.shared.elasticsearch_tools as est

ROOT = "drive/MyDrive/LawTech-Data/Central and State Legislations/"
MAHA = ROOT + "STATE/MH/the maharashtra rent control act, 1999 (1).csv"
GANGTOK = ROOT + "CENTRAL/CNT SK/Gangtok Rent Control Eviction Act, 1956.csv"
TPA_JK = ROOT + "STATE/JK/Transfer Of Property Act,1977.csv"
TPA = ROOT + "CENTRAL/Transfer Of Property Act, 1882.csv"


# ---------------------------------------------------------------------------
# resolve_act reads every matching file name, not the first 40 hits
# ---------------------------------------------------------------------------

class _AggES:
    def __init__(self, buckets):
        self.buckets = buckets
        self.bodies = []

    def search(self, index, body, request_timeout=None):
        self.bodies.append(body)
        return {"aggregations": {"files": {"buckets": self.buckets}}, "hits": {"hits": []}}


@pytest.fixture(autouse=True)
def _fresh_resolver_cache():
    sr.resolve_act.cache_clear()
    yield
    sr.resolve_act.cache_clear()


def test_principal_act_behind_many_amending_acts_resolves():
    amendments = [{"key": ROOT + f"STATE/X/Code of Criminal Procedure (State {i} Amendment) Act, 19{50 + i}.csv",
                   "doc_count": 3} for i in range(45)]
    principal = {"key": ROOT + "CENTRAL/Code of Criminal Procedure 1974.csv", "doc_count": 520}
    fake = _AggES(amendments + [principal])
    with patch.object(sr, "_es", return_value=fake):
        r = sr.resolve_act("Code of Criminal Procedure")
    assert r is not None and r.source == principal["key"]
    body = fake.bodies[0]
    assert body["size"] == 0 and body["aggs"]["files"]["terms"]["size"] >= 1000


def test_equally_good_files_come_fullest_first_and_a_wrong_year_is_out():
    fake = _AggES([
        {"key": TPA, "doc_count": 140},
        {"key": TPA_JK, "doc_count": 160},
        {"key": ROOT + "CENTRAL/Transfer of Property (Amendment) Act, 2002.csv", "doc_count": 2},
    ])
    with patch.object(sr, "_es", return_value=fake):
        no_year = sr.resolve_act("Transfer of Property Act")
        sr.resolve_act.cache_clear()
        with_year = sr.resolve_act("Transfer of Property Act, 1882")
    assert [no_year.source, *no_year.alternates] == [TPA_JK, TPA]
    assert with_year.source == TPA and with_year.alternates == []


# ---------------------------------------------------------------------------
# named_act_files
# ---------------------------------------------------------------------------

def test_named_act_files_returns_the_first_name_that_resolves():
    def fake_resolve(name):
        if name == "Bogus Act":
            raise RuntimeError("search down")
        if name == "Transfer of Property Act":
            return sr.ResolvedAct(asked=name, source=TPA_JK, alternates=[TPA])
        return None

    with patch.object(sr, "resolve_act", side_effect=fake_resolve):
        assert est.named_act_files(["Bogus Act", "", "Unknown Act", "Transfer of Property Act"]) == [TPA_JK, TPA]
        assert est.named_act_files(["Unknown Act"]) == []
        assert est.named_act_files(None) == []


# ---------------------------------------------------------------------------
# Main Legislation path
# ---------------------------------------------------------------------------

def _hit(source, score, text="eviction of tenant for arrears of rent"):
    return {"_source": {"source": source, "page_content": text}, "_score": score}


class _LegES:
    """Content searches return `content_hits`; a search filtered to one file
    returns that file's own section."""

    def __init__(self, content_hits):
        self.content_hits = content_hits
        self.file_searches = []

    def search(self, index, body, request_timeout=None):
        text = json.dumps(body)
        if "source.keyword" in text:
            src = next(s for s in (MAHA, GANGTOK, TPA, TPA_JK) if json.dumps(s) in text)
            self.file_searches.append(src)
            return {"hits": {"hits": [_hit(src, 9.0)]}}
        return {"hits": {"hits": self.content_hits}}


QUESTION = "Can the landlord evict a tenant for non-payment of rent under the Maharashtra Rent Control Act?"


def _search(content_hits, files):
    fake = _LegES(content_hits)
    with patch.object(leg, "get_es_client", return_value=fake), \
         patch.object(leg, "named_act_files", return_value=files):
        hits, source = leg._search_legislation(QUESTION, named_acts=["Maharashtra Rent Control Act, 1999"])
    return hits, source, fake


def test_named_act_file_beats_a_higher_scoring_file_from_another_state():
    hits, source, fake = _search([_hit(GANGTOK, 30.0), _hit(GANGTOK, 25.0), _hit(MAHA, 4.0)], [MAHA])
    assert source == MAHA
    assert fake.file_searches == [MAHA]
    assert hits and hits[0]["_source"]["source"] == MAHA


def test_named_act_file_is_used_even_when_the_content_search_missed_it():
    hits, source, _ = _search([_hit(GANGTOK, 30.0)], [MAHA])
    assert source == MAHA and hits


def test_among_equally_named_files_the_content_search_decides():
    # No year in the question: the J&K Act of 1977 and the central Act of
    # 1882 both match "Transfer of Property Act"; the resolver lists the
    # fuller one first, the content search prefers the central one.
    _, source, _ = _search([_hit(TPA, 12.0), _hit(TPA_JK, 3.0)], [TPA_JK, TPA])
    assert source == TPA


def test_unresolved_name_keeps_the_old_ranking():
    _, source, _ = _search([_hit(GANGTOK, 30.0)], [])
    assert source == GANGTOK


# ---------------------------------------------------------------------------
# Multi-section search
# ---------------------------------------------------------------------------

def test_multi_section_tries_the_intent_extractors_names_before_the_parsers():
    seen: list[list[str]] = []
    bodies: list[dict] = []

    def fake_files(names):
        seen.append(list(names))
        return [MAHA]

    def fake_search(index, body):
        bodies.append(body)
        return {"hits": {"hits": []}, "aggregations": {"by_source": {"buckets": []}}}

    with patch.object(est, "named_act_files", side_effect=fake_files), \
         patch.object(est, "_es_search", side_effect=fake_search), \
         patch.object(est, "get_es_client", return_value=object()):
        res = est._search_legislation_multi_section(
            "What do Sections 15 and 16 of the Maharashtra Rent Control Act provide?",
            ["15", "16"], "maharashtra rent control act provide?",
            ["Maharashtra Rent Control Act, 1999"])
    assert len(seen) == 1 and seen[0][0] == "Maharashtra Rent Control Act, 1999"
    assert seen[0][1].startswith("maharashtra rent control act provide")
    assert res["source"] == MAHA
    per_section = [b for b in bodies if b.get("size") == 5]
    assert per_section and all(
        b["query"]["bool"]["filter"] == [{"term": {"source.keyword": MAHA}}] for b in per_section)
    assert not any("aggs" in b for b in bodies)   # name-based discovery was not needed
