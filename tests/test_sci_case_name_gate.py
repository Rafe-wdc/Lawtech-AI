"""Supreme Court agent: a case-name lookup whose parties are not in the index
returns "not found" without the ReAct research loop (cost audit 2026-10-08).
Pure tests; ES is mocked.
"""
from __future__ import annotations

import pytest

import agents.sci_judgment as sj


@pytest.mark.parametrize("q,pet,resp", [
    ("Laxman B. Kamble vs MHADA and ors.", "Laxman B. Kamble", "MHADA and ors"),
    ("Korshi Virpar Dadhlia Shah vs State of Maharashtra and ors.", "Korshi Virpar Dadhlia Shah", "State of Maharashtra and ors"),
    ("Arnesh Kumar versus State of Bihar 2014", "Arnesh Kumar", "State of Bihar"),
    ("arnesh kumar v. state of bihar", "arnesh kumar", "state of bihar"),
])
def test_case_name_queries_are_recognised(q, pet, resp):
    assert sj._case_name_lookup(q) == (pet, resp)


@pytest.mark.parametrize("q", [
    "Supreme Court judgments on anticipatory bail under Section 438 CrPC",
    "What did the court hold in cases on dowry death vs cruelty distinction and how do I argue it?",
    "Draft a bail application for my client vs the State with case laws\nFacts: ...",
    "",
])
def test_topic_and_long_queries_are_not_lookups(q):
    assert sj._case_name_lookup(q) is None


def test_significant_tokens_drop_initials_honorifics_and_state_words():
    assert sj._significant_party_tokens("Laxman B. Kamble") == ["laxman", "kamble"]
    assert sj._significant_party_tokens("State of Maharashtra and ors.") == ["maharashtra"]
    assert sj._significant_party_tokens("M/s. Shah & Co. Pvt. Ltd.") == ["shah"]
    assert sj._significant_party_tokens("Union of India") == []


class _ES:
    """Scripted index: a list of hit lists, one per search call."""
    def __init__(self, *responses):
        self.responses, self.bodies = list(responses), []

    def search(self, index=None, body=None, **kw):
        self.bodies.append(body)
        hits = self.responses.pop(0) if self.responses else []
        rows = [{"_source": {"parties": p, "case_no": "Crl.A. 1/2019", "judgment_date": "2019-01-01"}} for p in hits]
        return {"hits": {"total": {"value": len(rows)}, "hits": rows[:body.get("size", 1)]}}


def test_respondent_contributes_at_most_one_token():
    assert sj._respondent_key("State of Kerala basic structure") == "kerala"
    assert sj._respondent_key("State NCT of Delhi anticipatory bail") == "delhi"
    assert sj._respondent_key("Union of India privacy") is None
    assert sj._respondent_key("CBI bail guidelines") is None
    assert sj._respondent_key("Sri Mohan presumption under Section 139") == "mohan"
    assert sj._respondent_key("Shah Bano Begum") == "shah"


def test_full_title_present_in_one_query(monkeypatch):
    es = _ES(["ARNESH KUMAR VS STATE OF BIHAR"])
    monkeypatch.setattr("core.clients.get_es_client", lambda: es)
    assert sj._party_in_sci_index("Arnesh Kumar", "State of Bihar") == (True, [])
    assert es.bodies[0]["query"]["match"]["parties"] == {"query": "arnesh kumar bihar", "operator": "and"}


def test_variant_spelling_of_a_government_respondent_still_counts_as_present(monkeypatch):
    # query says "Government of Uttar Pradesh", index says "GOVT.OF U.P."
    es = _ES([], ["LALITA KUMARI VS GOVT.OF U.P.& ORS."])
    monkeypatch.setattr("core.clients.get_es_client", lambda: es)
    assert sj._party_in_sci_index("Lalita Kumari", "Government of Uttar Pradesh FIR registration") == (True, [])


def test_same_petitioner_against_a_private_party_is_not_the_case(monkeypatch):
    es = _ES([], ["MAHENDRASINH MADARSANG VAGHELA VS RAJIV MAHESHKUMAR MEHTA"])
    monkeypatch.setattr("core.clients.get_es_client", lambda: es)
    present, related = sj._party_in_sci_index("Rajiv Mehta", "State of Gujarat")
    assert present is False and related == ["MAHENDRASINH MADARSANG VAGHELA VS RAJIV MAHESHKUMAR MEHTA (Crl.A. 1/2019, 2019-01-01)"]


def test_name_cited_in_judgment_text_is_not_gated(monkeypatch):
    # not a party in the index, but later judgments cite the case: research runs
    # ("cited"), and the node tells the user the judgment itself is absent.
    # "Union of India" contributes no respondent token, so the title query is
    # skipped: call 1 is the petitioner query, call 2 the glued-name check,
    # call 3 the full-text check.
    es = _ES([], [], ["(full-text hit)"])
    monkeypatch.setattr("core.clients.get_es_client", lambda: es)
    assert sj._party_in_sci_index("Shreya Singhal", "Union of India Section 66A") == ("cited", [])
    assert len(es.bodies) == 3 and "full_text" in str(es.bodies[-1])


def test_unknown_petitioner_is_absent(monkeypatch):
    es = _ES([], [], [])
    monkeypatch.setattr("core.clients.get_es_client", lambda: es)
    assert sj._party_in_sci_index("Korshi Virpar Dadhlia Shah", "State of Maharashtra and ors") == (False, [])
    assert "full_text" in str(es.bodies[-1])      # the text check ran and found nothing


def test_gate_falls_back_to_respondent_when_petitioner_is_the_state(monkeypatch):
    es = _ES(["STATE OF MAHARASHTRA VS TULSHIRAM BHANUDAS KAMBLE"])
    monkeypatch.setattr("core.clients.get_es_client", lambda: es)
    assert sj._party_in_sci_index("State of Maharashtra", "Tulshiram Bhanudas Kamble")[0] is True
    assert es.bodies[0]["query"]["match"]["parties"]["query"] == "tulshiram bhanudas kamble maharashtra"


def test_gate_fails_open_on_es_error_or_no_tokens(monkeypatch):
    class _Boom:
        def search(self, **kw):
            raise RuntimeError("down")
    monkeypatch.setattr("core.clients.get_es_client", lambda: _Boom())
    assert sj._party_in_sci_index("Arnesh Kumar", "State of Bihar") == (None, [])
    assert sj._party_in_sci_index("Union of India", "State of Bihar") == (None, [])


def test_not_found_result_shape():
    r = sj._not_found_result("Laxman B. Kamble", "MHADA and ors", related=["LAXMAN KAMBLE VS STATE (2010-01-01)"])
    assert r.agent_name == "SCI_Judgment" and r.sources == [] and r.tokens_consumed == 0
    assert "not found" in r.content.lower() or "was found" in r.content
    assert "Laxman B. Kamble vs MHADA and ors" in r.content and "LAXMAN KAMBLE VS STATE" in r.content


def test_node_short_circuits_before_building_the_react_agent():
    import inspect
    src = inspect.getsource(sj.sci_judgment_node)
    assert src.index("_case_name_lookup(query)") < src.index("create_react_agent(")
    assert "None if user_context else (" in src     # document-context queries never gated



@pytest.mark.parametrize("q,pet,resp", [
    ("Supreme Court judgment in Rajiv Mehta vs State of Gujarat 2021", "Rajiv Mehta", "State of Gujarat"),
    ("Supreme Court judgment in Arnesh Kumar vs State of Bihar on arrest guidelines", "Arnesh Kumar", "State of Bihar"),
    ("Rajiv Mehta v State of Gujarat 2021 Supreme Court judgment", "Rajiv Mehta", "State of Gujarat"),
    ("Arnesh Kumar v. State of Bihar Supreme Court judgment arrest guidelines Section 41A CrPC", "Arnesh Kumar", "State of Bihar"),
    ("judgment of Laxman B. Kamble vs MHADA and ors.", "Laxman B. Kamble", "MHADA and ors"),
    ("give me the citation for Vishaka vs State of Rajasthan", "Vishaka", "State of Rajasthan"),
    ("State of Maharashtra vs Tulshiram Bhanudas Kamble", "State of Maharashtra", "Tulshiram Bhanudas Kamble"),
])
def test_embedded_case_names_are_found(q, pet, resp):
    assert sj._case_name_lookup(q) == (pet, resp)


@pytest.mark.parametrize("q", [
    "dowry death vs cruelty: what is the distinction?",
    "Section 420 IPC vs Section 318 BNS in a table",
    "anticipatory bail vs regular bail difference",
    "Supreme Court judgments on anticipatory bail under Section 438 CrPC",
    "",
])
def test_topic_and_statute_comparisons_are_not_case_names(q):
    assert sj._case_name_lookup(q) is None


def test_node_tries_the_original_query_first():
    import inspect
    src = inspect.getsource(sj.sci_judgment_node)
    assert '_case_name_lookup(state.get("original_query") or "") or _case_name_lookup(query)' in src


# --- K. Bhaskaran v. Sankaran Vaidhyan Balan (user report 2026-10-19) -------
# The title is not in the index; nine cases share "Bhaskaran" and tie on score.
_BHASKARAN_HITS = [
    "P. BHASKARAN VS UNION OF INDIA .",
    "STATE OF KERALA VS K.E. BHASKARAN .",
    "PARAMESWARAN GOVINDAN VS KRISHNAN BHASKARAN AND ORS.",
    "VANIYANKANDY BHASKARAN VS MOOLIYIL PADINHJAREKANDY SHEELA",
]


@pytest.mark.parametrize("order", [_BHASKARAN_HITS, list(reversed(_BHASKARAN_HITS))])
def test_surname_shared_with_a_different_private_party_is_not_the_case(monkeypatch, order):
    # Before: whichever private-vs-private hit came first passed the gate as a
    # "variant spelling", so the agent summarised the absent judgment from
    # memory under other cases' PDFs. The verdict must not depend on hit order.
    es = _ES([], order, [])
    monkeypatch.setattr("core.clients.get_es_client", lambda: es)
    present, related = sj._party_in_sci_index("K. Bhaskaran", "Sankaran Vaidhyan Balan")
    assert present is False and len(related) == 3


def test_absent_title_cited_by_later_judgments_is_researched_as_cited(monkeypatch):
    es = _ES([], _BHASKARAN_HITS, [], ["DASHRATH RUPSINGH RATHOD VS STATE OF MAHARASHTRA"])
    monkeypatch.setattr("core.clients.get_es_client", lambda: es)
    assert sj._party_in_sci_index("K. Bhaskaran", "Sankaran Vaidhyan Balan") == ("cited", [])
    # the text check looks for the whole title, not the bare surname
    assert es.bodies[-1]["query"]["match_phrase"]["full_text"]["query"] == "bhaskaran sankaran"


def test_private_respondent_spelt_differently_still_counts_as_present(monkeypatch):
    es = _ES([], ["K. BHASKARAN VS SANKARAN VAIDYAN BALAN"])
    monkeypatch.setattr("core.clients.get_es_client", lambda: es)
    assert sj._party_in_sci_index("K. Bhaskaran", "Sankaran Vaidhyan Balan") == (True, [])


def test_cited_only_answer_says_the_judgment_is_absent():
    note = sj._cited_only_notice("K. Bhaskaran", "Sankaran Vaidhyan Balan")
    assert "K. Bhaskaran vs Sankaran Vaidhyan Balan" in note and "not in the Lawttorney" in note
    directive = sj._cited_only_directive("K. Bhaskaran", "Sankaran Vaidhyan Balan")
    assert "do not present any PDF as its judgment" in directive
    import inspect
    src = inspect.getsource(sj.sci_judgment_node)
    assert '{"messages": [("user", react_query)]}' in src   # handed to the agent (streamed since the timeout salvage)
    assert "answer = _cited_only_notice(*_cited_only) + answer" in src
    # the directive stays out of the fallback topic search
    assert 'search_by_topic.invoke, {"query": query}' in src


def test_party_name_glued_to_initials_is_found(monkeypatch):
    # the index holds "C.C.ALAVI HAJI": "c.c.alavi" is one word, so the word
    # match finds nothing and the judgment must not be reported as absent.
    es = _ES([], [], ["C.C.ALAVI HAJI VS PALAPETTY MUHAMMED"])
    monkeypatch.setattr("core.clients.get_es_client", lambda: es)
    assert sj._party_in_sci_index("C.C. Alavi Haji", "Palapetty Muhammed") == (True, [])
    assert "*alavi*" in str(es.bodies[-1])


def test_glued_name_check_needs_the_name_to_start_a_word(monkeypatch):
    # "shrey" occurs inside "ASHREY"; that is not Shreya Singhal's judgment.
    es = _ES([], ["RAM ASHREY SINGH VS RAM BUX SINGH ."], [])
    monkeypatch.setattr("core.clients.get_es_client", lambda: es)
    assert sj._party_in_sci_index("Shreya Singhal", "Union of India") == (False, [])


# --- SC judgments filed in the general `judgements` index (2026-10-21) -----
# K. Bhaskaran, Shreya Singhal and Indra Sawhney are absent from the SCI index
# but present in `judgements` (court_name "supreme court"); the gate said
# "not in the database" while the Judgment agent returned the PDF.

class _HcES:
    def __init__(self, hits=None, boom=False):
        self.hits, self.boom, self.bodies = hits or [], boom, []

    def search(self, index=None, body=None, **kw):
        if self.boom:
            raise RuntimeError("down")
        self.bodies.append((index, body))
        return {"hits": {"hits": [{"_source": h} for h in self.hits]}}


class _Link:
    def __init__(self):
        self.calls = []

    def invoke(self, args):
        self.calls.append(args)
        return "https://lawttorney.s3.ap-south-1.amazonaws.com/supreme/K.%20BHASKARAN.pdf"


def test_sc_judgment_found_in_judgements_index(monkeypatch):
    # judgements_v2 (the default): `source` is one exact value there, so the
    # lookup searches the party names, and the PDF link comes with the entry.
    pdf = ("https://lawttorney.s3.ap-south-1.amazonaws.com/supreme%20court/"
           "K.%20BHASKARAN%20vs.%20SANKARAN%20VAIDHYAN%20BALAN%20AND%20ANR..pdf")
    es = _HcES([{"source": "K. BHASKARAN vs. SANKARAN VAIDHYAN BALAN AND ANR..pdf",
                 "petitioner_names": ["K. BHASKARAN"],
                 "respondent_names": ["SANKARAN VAIDHYAN BALAN AND ANR."],
                 "full_text": "K. BHASKARAN v. SANKARAN VAIDHYAN BALAN ... Appeal partly allowed.",
                 "pdf_links": [{"label": "PDF (S3)", "url": pdf}],
                 "s3_bucket": "lawttorney",
                 "s3_key": "supreme court/K. BHASKARAN vs. SANKARAN VAIDHYAN BALAN AND ANR..pdf"}])
    monkeypatch.setattr("core.clients.get_es_client", lambda: es)
    monkeypatch.setattr("core.judgment_index._reader_can_open", lambda url: True)
    found = sj._sc_judgment_in_judgements_index("K. Bhaskaran", "Sankaran Vaidhyan Balan")
    assert found["title"] == "K. BHASKARAN vs. SANKARAN VAIDHYAN BALAN AND ANR."
    assert found["pdf"] == pdf and "Appeal partly allowed" in found["text"]
    index, body = es.bodies[0]
    assert index == "judgements_v2"
    assert body["query"]["bool"]["filter"] == [{"match_phrase": {"court_name": "supreme court"}}]
    must = body["query"]["bool"]["must"]
    assert must[0]["match"]["petitioner_names"] == {"query": "bhaskaran", "operator": "and"}
    assert must[1]["match"]["respondent_names"]["query"] == "sankaran"


def test_sc_judgment_found_in_the_old_judgements_index(monkeypatch):
    # JUDGMENTS_INDEX=judgements: the file name is searched and the link built.
    import core.judgment_index as jx
    monkeypatch.setattr(jx, "LEGACY", True)
    monkeypatch.setattr(jx, "TEXT_FIELD", "page_content")
    es = _HcES([{"source": "K. BHASKARAN vs. SANKARAN VAIDHYAN BALAN AND ANR..pdf",
                 "page_content": "K. BHASKARAN v. SANKARAN VAIDHYAN BALAN ... Appeal partly allowed."}])
    link = _Link()
    monkeypatch.setattr("core.clients.get_es_client", lambda: es)
    monkeypatch.setattr("tools.shared.storage_tools.generate_s3_link", link)
    monkeypatch.setattr("core.judgment_index._reader_can_open", lambda url: True)
    found = sj._sc_judgment_in_judgements_index("K. Bhaskaran", "Sankaran Vaidhyan Balan")
    assert found["title"] == "K. BHASKARAN vs. SANKARAN VAIDHYAN BALAN AND ANR."
    assert found["pdf"].endswith(".pdf") and "Appeal partly allowed" in found["text"]
    _, body = es.bodies[0]
    assert body["query"]["bool"]["must"][0]["match"]["source"] == {"query": "bhaskaran sankaran", "operator": "and"}
    assert link.calls[0]["court"] == "supreme"


def test_sc_judgment_lookup_misses_and_errors_return_none(monkeypatch):
    monkeypatch.setattr("core.clients.get_es_client", lambda: _HcES([]))
    assert sj._sc_judgment_in_judgements_index("Korshi Shah", "State of Maharashtra") is None
    monkeypatch.setattr("core.clients.get_es_client", lambda: _HcES(boom=True))
    assert sj._sc_judgment_in_judgements_index("Korshi Shah", "State of Maharashtra") is None
    assert sj._sc_judgment_in_judgements_index("Union of India", "State of Bihar") is None


def test_hc_index_directive_grounds_the_answer_on_the_judgment_text():
    d = sj._hc_index_directive({"title": "K. BHASKARAN vs. SANKARAN VAIDHYAN BALAN AND ANR.",
                                "text": "JUDGMENT TEXT HERE", "pdf": "https://x/y.pdf"})
    assert "ONLY on this text" in d and "https://x/y.pdf" in d and d.endswith("JUDGMENT TEXT HERE")


def test_node_checks_judgements_index_before_answering_not_found():
    import inspect
    src = inspect.getsource(sj.sci_judgment_node)
    assert src.index("_sc_judgment_in_judgements_index") < src.index("_not_found_result(")
    assert src.index("_sc_judgment_in_judgements_index") < src.index("_cited_only = _lookup")
    assert "react_query = query + _hc_index_directive(_in_hc_index)" in src
    assert "sources.insert(0, SourceMetadata(" in src


def test_no_forced_topic_search_when_the_judgment_text_was_supplied():
    import inspect
    src = inspect.getsource(sj.sci_judgment_node)
    assert "if not tools_used and not _in_hc_index and not timed_out:" in src
