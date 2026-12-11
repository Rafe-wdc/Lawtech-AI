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
    assert any("full_text" in str(b) for b in es.bodies)   # the text check ran and found nothing
    assert "fuzziness" in str(es.bodies[-1])                # then the spelling-variant check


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
    # calls: title, petitioner words, petitioner infix (glued initials), title infix, judgment text
    es = _ES([], _BHASKARAN_HITS, [], [], ["DASHRATH RUPSINGH RATHOD VS STATE OF MAHARASHTRA"])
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


# --- request words around the title (prod 2026-11-17) ----------------------
# "Give me the PDF of State of Maharashtra v. Sitaram Popat Vetal" answered
# "No matching Supreme Court case found" for a judgment the index holds: the
# petitioner was read as "PDF of State of Maharashtra".

@pytest.mark.parametrize("q", [
    "State of Maharashtra v. Sitaram Popat Vetal, (2004) 7 SCC 521",
    "Give me the PDF of State of Maharashtra v. Sitaram Popat Vetal, (2004) 7 SCC 521",
    "pdf of State of Maharashtra v. Sitaram Popat Vetal",
    "share the judgment copy of State of Maharashtra v. Sitaram Popat Vetal",
    "full text of State of Maharashtra vs Sitaram Popat Vetal",
    "download State of Maharashtra v. Sitaram Popat Vetal",
    "I need the pdf of State of Maharashtra v. Sitaram Popat Vetal",
    "Can you send me State of Maharashtra v. Sitaram Popat Vetal judgment",
    "kindly provide State of Maharashtra v. Sitaram Popat Vetal",
    "is State of Maharashtra v. Sitaram Popat Vetal available",
    "what was held in State of Maharashtra v. Sitaram Popat Vetal",
    "State of Maharashtra v. Sitaram Popat Vetal full text",
    "State of Maharashtra v. Sitaram Popat Vetal pdf link",
])
def test_request_words_are_not_part_of_the_party_name(q):
    assert sj._case_name_lookup(q) == ("State of Maharashtra", "Sitaram Popat Vetal")
    # the State petitioner is recognised, so the gate keys on the private party
    assert sj._gate_parties(*sj._case_name_lookup(q)) == (["sitaram", "popat", "vetal"],
                                                           "State of Maharashtra", "maharashtra")


@pytest.mark.parametrize("q,pet,resp", [
    ("Give me the PDF of Arnesh Kumar v. State of Bihar", "Arnesh Kumar", "State of Bihar"),
    ("judgment copy of Laxman B. Kamble vs MHADA and ors.", "Laxman B. Kamble", "MHADA and ors"),
    ("Arnesh Kumar v. State of Bihar pdf", "Arnesh Kumar", "State of Bihar"),
])
def test_request_words_with_private_petitioners(q, pet, resp):
    assert sj._case_name_lookup(q) == (pet, resp)


def test_gate_rank_orders_verdicts():
    assert sj._GATE_RANK[True] > sj._GATE_RANK[None] > sj._GATE_RANK["cited"] > sj._GATE_RANK[False]


def _run_node_until_research(monkeypatch, state, verdicts):
    """Run the node with the gate scripted per (petitioner, respondent); stop
    at the LLM build. Returns (result, gate calls)."""
    import asyncio
    calls = []

    def gate(pet, resp):
        calls.append((pet, resp))
        return verdicts.get((pet, resp), (False, []))

    class _Stop(Exception):
        pass

    def stop(**kw):
        raise _Stop("research started")

    monkeypatch.setattr(sj, "_party_in_sci_index", gate)
    monkeypatch.setattr(sj, "_sc_judgment_in_judgements_index", lambda *a: None)
    monkeypatch.setattr(sj, "get_gemini_flash_full", stop)
    monkeypatch.setattr(sj, "progress", lambda *a, **k: None)
    monkeypatch.setattr("core.metrics.record_agent_error", lambda *a, **k: None, raising=False)
    out = asyncio.run(sj.sci_judgment_node(state))
    return out["agent_results"]["SCI_Judgment"], calls


def test_rewritten_query_rescues_a_title_the_users_sentence_garbled(monkeypatch):
    # Hinglish "bhejo" (send) is not a known request word: the user's sentence
    # reads the petitioner as "Bhejo State of Maharashtra"; the orchestrator's
    # rewrite names the case cleanly and the index holds it -> research runs.
    state = {"original_query": "Bhejo State of Maharashtra v. Sitaram Popat Vetal",
             "agent_queries": {"SCI_Judgment": "State of Maharashtra v. Sitaram Popat Vetal judgment"}}
    result, calls = _run_node_until_research(monkeypatch, state, {
        ("State of Maharashtra", "Sitaram Popat Vetal"): (True, []),
    })
    assert calls == [("Bhejo State of Maharashtra", "Sitaram Popat Vetal"),
                     ("State of Maharashtra", "Sitaram Popat Vetal")]
    assert "No Supreme Court judgment titled" not in (result.content or "")


def test_absent_title_still_short_circuits_after_both_readings(monkeypatch):
    state = {"original_query": "Bhejo Korshi Virpar Shah vs State of Maharashtra",
             "agent_queries": {"SCI_Judgment": "Korshi Virpar Shah vs State of Maharashtra judgment"}}
    result, calls = _run_node_until_research(monkeypatch, state, {})
    assert len(calls) == 2
    assert "No Supreme Court judgment titled" in result.content and result.tokens_consumed == 0


def test_present_title_needs_no_second_reading(monkeypatch):
    state = {"original_query": "Give me the PDF of State of Maharashtra v. Sitaram Popat Vetal",
             "agent_queries": {"SCI_Judgment": "Sitaram Popat Vetal v. State judgment"}}
    _result, calls = _run_node_until_research(monkeypatch, state, {
        ("State of Maharashtra", "Sitaram Popat Vetal"): (True, []),
    })
    assert calls == [("State of Maharashtra", "Sitaram Popat Vetal")]


# --- titles written in full vs the index's abbreviations (2026-11-17) --------
# 3,000 titles spelt by another source: 22% of those the index holds were
# gated because one petitioner word was abbreviated in `parties`.

@pytest.mark.parametrize("name,tokens", [
    ("New India Assurance Company Limited", ["new", "assurance"]),          # NEW INDIA ASSURANCE CO. LTD.
    ("Messrs Maharashtra State Seeds Corporation Limited", ["maharashtra", "seeds"]),  # M/S. ... CORPN. LTD.
    ("Shrimati Dayawati", ["dayawati"]),                                     # SMT. DAYAWATI
    ("Maniben Wife Of Danabhai Tulshibai Maheria", ["maniben", "danabhai", "tulshibai", "maheria"]),  # W/O
    ("Indian Hume Pipe Company Limited", ["indian", "hume", "pipe"]),
])
def test_generic_words_the_index_abbreviates_are_not_matched(name, tokens):
    assert sj._significant_party_tokens(name) == tokens


@pytest.mark.parametrize("q,pet,resp", [
    ("Sri Marthanda Varma (Deceased) through LRS. and Others v. State of Kerala and Others",
     "Sri Marthanda Varma", "State of Kerala and Others"),
    ("I need the pdf of Suresh Chandra(deceased) Thr. Lrs v. Parasram", "Suresh Chandra", "Parasram"),
    ("Raja Ram Kumar Bhargava (Dead) By Lrs. v. Union of India", "Raja Ram Kumar Bhargava", "Union of India"),
    ("Kantilal And Others Et Cetera v. Shantilal And Others Et Cetera", "Kantilal", "Shantilal And Others Et Cetera"),
    ("Prithi Nath Singh and Others v. Suraj Ahir and Others", "Prithi Nath Singh", "Suraj Ahir and Others"),
    ("Mandakini Diwan And Another v. The High Court Of Chhattisgarh And Others",
     "Mandakini Diwan", "The High Court Of Chhattisgarh"),
    ("State (nct Of Delhi) v. Ahmed Jaan Criminal Appeal No. 1262 of 2008", "State (nct Of Delhi)", "Ahmed Jaan"),
])
def test_party_furniture_is_not_part_of_the_name(q, pet, resp):
    got_pet, got_resp = sj._case_name_lookup(q)
    assert got_pet == pet and got_resp.startswith(resp)


def test_high_court_respondent_is_a_public_party_keyed_on_its_state():
    assert sj._gate_parties("Mandakini Diwan", "The High Court Of Chhattisgarh And Others") == (
        ["mandakini", "diwan"], "The High Court Of Chhattisgarh And Others", "chhattisgarh")
    assert sj._other_party_is_government("MANDAKINI DIWAN VS THE HIGH COURT OF CHHATTISGARH",
                                         ["mandakini", "diwan"]) is True


@pytest.mark.parametrize("parties,pet,key,govt,expected", [
    ("NEW INDIA ASSURANCE CO. LTD. VS C. PADMA", ["new", "assurance"], "padma", False, True),
    ("GOVERNING COUNCIL OF KIDWAI M.INSTT. VS DR. PANDURANG GODWAL", ["kidwai"], "pandurang", False, True),
    ("SUNIL KUMAR VS STATE OF BIHAR", ["ram", "kumar"], "bihar", True, False),   # cites, is not, Ram Kumar
    ("DASHRATH RUPSINGH RATHOD VS STATE OF MAHARASHTRA", ["bhaskaran"], "sankaran", False, False),
    ("R.S.SHARMA VS UNION OF INDIA", ["sharma"], None, True, True),
    ("R.S.SHARMA VS AJAY KUMAR", ["sharma"], None, True, False),
    ("ANIL KUMAR VITTHAL SHETE AND ORS. VS STATE OF MAHARASHTRA", ["anil", "kumar", "vitihal", "shete"], "maharashtra", True, True),
])
def test_parties_match_title(parties, pet, key, govt, expected):
    assert sj._parties_match_title(parties, pet, key, govt) is expected


def test_text_hit_that_is_the_judgment_itself_counts_as_present(monkeypatch):
    # parties word-match fails (glued "C.PADMA"), but the judgment's own text
    # carries the title and its record names the same sides.
    es = _ES([], [], [], [], ["NEW INDIA ASSURANCE CO.LTD. VS C.PADMA"])
    monkeypatch.setattr("core.clients.get_es_client", lambda: es)
    assert sj._party_in_sci_index("New India Assurance Company Limited", "C. Padma and Another") == (True, [])
    assert "full_text" in str(es.bodies[-1])


def test_cause_title_with_names_far_apart_counts_as_present(monkeypatch):
    # slop 4 finds nothing; the cause title (slop 15) is the judgment itself
    es = _ES([], [], [], [], [], ["NEW INDIA ASSURANCE CO.LTD. VS C.PADMA"])
    monkeypatch.setattr("core.clients.get_es_client", lambda: es)
    assert sj._party_in_sci_index("New India Assurance Company Limited", "C. Padma") == (True, [])
    assert es.bodies[-1]["query"]["match_phrase"]["full_text"]["slop"] == 15


@pytest.mark.parametrize("a,b,expected", [
    ("pralhad", "prahlad", True), ("agarwal", "agrawal", True), ("suarana", "surana", True),
    ("messhram", "meshram", True), ("sarabjit", "sarbjit", True), ("cooper", "copper", True),
    ("sharma", "verma", False), ("kumar", "kumari", True), ("ram", "raj", False),
    ("bhaskaran", "bhaskar", False), ("singh", "sing", False),
])
def test_near_spelling(a, b, expected):
    assert sj._near(a, b) is expected


def test_spelling_variant_of_the_title_counts_as_present(monkeypatch):
    # every exact check misses; the fuzzy parties match is verified word by word
    # stage 1, stage 2, glued, glued+key, text (slop 4), cause title (slop 15),
    # petitioner-only text, then the fuzzy parties match
    es = _ES([], [], [], [], [], [], [], ["KEDAR NATH MOTANI AND OTHERS VS PRAHLAD RAI AND OTHERS"])
    monkeypatch.setattr("core.clients.get_es_client", lambda: es)
    assert sj._party_in_sci_index("Kedar Nath Motani", "Pralhad Rai and others") == (True, [])
    assert "fuzziness" in str(es.bodies[-1])


def test_fuzzy_hit_naming_a_different_person_is_rejected(monkeypatch):
    es = _ES([], [], [], [], [], [], [], ["KEDAR NATH MOTANI VS SURAJ RAI"])
    monkeypatch.setattr("core.clients.get_es_client", lambda: es)
    assert sj._party_in_sci_index("Kedar Nath Motani", "Pralhad Rai and others")[0] is False


@pytest.mark.parametrize("q,pet,resp", [
    ("Rattan Lal And Others Etcetera v. State Of Haryana And Others", "Rattan Lal", "State Of Haryana"),
    ("Padmasinghji Bajirao Patil And Others Et Cetara Et Cetara v. State Of Maharashtra",
     "Padmasinghji Bajirao Patil", "State Of Maharashtra"),
    ("Consolidated Coffee Limited And Other Parties v. Coffee Board", "Consolidated Coffee", "Coffee Board"),
    ("Panipat Woollen And General Mills Company Limited And Another v. Union Of India",
     "Panipat Woollen And General Mills", "Union Of India"),
    ("Messrs Michigan Rubber (india) Pvt. Ltd. v. The State Of Karnataka", "Messrs Michigan Rubber (india)",
     "The State Of Karnataka"),
    ("State of Tamil Nadu v. Ravi alias Nehru", "State of Tamil Nadu", "Ravi"),
    ("Suresh Kumar Through General Power Of Attorney v. Anil Kakaria And Others", "Suresh Kumar", "Anil Kakaria"),
    ("State Of Orissa v. Messrs Dinabandhu Sahu And Sons Civil Appeal No. 12 of 1970",
     "State Of Orissa", "Messrs Dinabandhu Sahu And Sons"),
])
def test_more_party_furniture(q, pet, resp):
    got_pet, got_resp = sj._case_name_lookup(q)
    assert got_pet == pet and got_resp.startswith(resp)


def test_state_bank_is_not_the_state():
    # keyed on the bank, not swapped onto "Krishnappa v. <any State>"
    assert sj._gate_parties("State Bank Of Mysore", "M.C. Krishnappa") == (
        ["bank", "mysore"], "M.C. Krishnappa", "krishnappa")
    assert sj._other_party_is_government("M.C. KRISHNAPPA VS STATE BANK OF MYSORE", ["krishnappa"]) is False
    assert sj._other_party_is_government("M.C. KRISHNAPPA VS STATE OF KARNATAKA", ["krishnappa"]) is True
    assert sj._GOVT_PARTY_RE.match("State of Kerala") and sj._GOVT_PARTY_RE.match("The State")
    assert sj._GOVT_PARTY_RE.match("State (NCT of Delhi)") and not sj._GOVT_PARTY_RE.match("State Transport Corporation")


def test_proceeding_words_before_the_title_keep_the_title():
    assert sj._case_name_lookup("civil appeals decided in Arnesh Kumar v. State of Bihar") == (
        "Arnesh Kumar", "State of Bihar")


def test_a_citing_judgment_is_still_cited_only(monkeypatch):
    es = _ES([], [], [], [], ["SUNIL KUMAR VS STATE OF BIHAR"])
    monkeypatch.setattr("core.clients.get_es_client", lambda: es)
    assert sj._party_in_sci_index("Ram Kumar", "State of Bihar") == ("cited", [])


def test_no_forced_topic_search_when_the_judgment_text_was_supplied():
    import inspect
    src = inspect.getsource(sj.sci_judgment_node)
    assert "if not tools_used and not _in_hc_index and not timed_out:" in src


# --- question words, lead-in words and neutral citations (2026-12-08) --------
# Prod answered "No Supreme Court judgment titled 'Which bench decided Himanshu
# Chordia vs State of Rajasthan' was found" for 2026 INSC 778, which the index
# holds; the user had even given the citation.

@pytest.mark.parametrize("q", [
    "Which bench decided Himanshu Chordia v. State of Rajasthan (2026 INSC 778)?",
    "Who decided Himanshu Chordia vs State of Rajasthan",
    "When was Himanshu Chordia v. State of Rajasthan decided?",
    "What did the court hold Himanshu Chordia v State of Rajasthan",
    "Which judges heard Himanshu Chordia vs State of Rajasthan",
    "Summarise Himanshu Chordia v State of Rajasthan",
    "Ratio of Himanshu Chordia v State of Rajasthan 2026",
    "Facts and held of Himanshu Chordia vs State of Rajasthan",
    "Is Himanshu Chordia v. State of Rajasthan still good law?",
])
def test_question_words_are_not_part_of_the_party_name(q):
    pet, resp = sj._case_name_lookup(q)
    assert pet == "Himanshu Chordia" and resp.startswith("State of Rajasthan")


@pytest.mark.parametrize("pet,readings", [
    ("Key points Himanshu Chordia", ["Himanshu Chordia"]),
    ("Hindi mein Himanshu Chordia", ["Himanshu Chordia"]),
    ("Himanshu Chordia", []),
    ("Zorawar Ramesh Kumar", []),             # all capitalised: no boundary, never cut to "Ramesh Kumar"
    ("key points himanshu chordia", []),      # all small letters: no boundary
    ("State of Rajasthan", []),               # "of" sits inside names
    ("Abdul bin Hassan", []),
    ("Ram s/o Shyam Lal", []),
])
def test_lead_in_readings_only_where_capitals_show_the_name(pet, readings):
    assert sj._lead_in_readings(pet) == readings


def test_title_found_without_the_lead_in_words(monkeypatch):
    calls = []

    def gate(pet, resp):
        calls.append(pet)
        return (True, []) if pet == "Himanshu Chordia" else (False, [])
    monkeypatch.setattr(sj, "_party_in_sci_index", gate)
    out = sj._recheck_absent_title(("Key points Himanshu Chordia", "State of Rajasthan"), False, [],
                                   "Key points Himanshu Chordia v. State of Rajasthan")
    assert out == (("Himanshu Chordia", "State of Rajasthan"), True, [])
    assert calls == ["Himanshu Chordia"]


def test_absent_title_stays_absent_after_the_recheck(monkeypatch):
    monkeypatch.setattr(sj, "_party_in_sci_index", lambda pet, resp: (False, ["X VS Y"]))
    es = _ES()
    monkeypatch.setattr("core.clients.get_es_client", lambda: es)
    lookup = ("Key points Korshi Virpar Shah", "State of Maharashtra")
    assert sj._recheck_absent_title(lookup, False, ["A VS B"], "Key points Korshi Virpar Shah v. State") == (
        lookup, False, ["A VS B"])
    assert es.bodies == []                     # no citation in the question: no citation search


def test_lead_in_reading_never_turns_a_verdict_into_fail_open(monkeypatch):
    # An ES error on the shorter reading (None) must not replace "not found".
    monkeypatch.setattr(sj, "_party_in_sci_index", lambda pet, resp: (None, []))
    lookup = ("Key points Korshi Shah", "State of Maharashtra")
    assert sj._recheck_absent_title(lookup, False, [], "Key points Korshi Shah v. State")[1] is False


def test_neutral_citation_finds_the_judgment(monkeypatch):
    es = _ES(["HIMANSHU CHORDIA VS STATE OF RAJASTHAN"])
    monkeypatch.setattr("core.clients.get_es_client", lambda: es)
    q = "Which bench decided Himanshu Chordai v. State of Rajasthan (2026 INSC 778)?"   # name misspelt
    assert sj._judgment_by_neutral_citation(q, "Himanshu Chordai", "State of Rajasthan") is True
    clauses = es.bodies[0]["query"]["span_first"]["match"]["span_near"]["clauses"]
    assert [c["span_term"]["full_text"] for c in clauses] == ["2026", "insc", "778"]


def test_neutral_citation_of_a_different_case_does_not_count(monkeypatch):
    es = _ES(["JANARDAN DAS VS DURGA PRASAD AGRAWALLA"])
    monkeypatch.setattr("core.clients.get_es_client", lambda: es)
    assert sj._judgment_by_neutral_citation("Ravi Kumar v. State of Bihar 2026 INSC 778",
                                            "Ravi Kumar", "State of Bihar") is False


def test_neutral_citation_with_the_petitioner_spelt_past_recognition(monkeypatch):
    es = _ES(["RAJWINDER KAUR VS SUBIT KUMAR DAS"])
    monkeypatch.setattr("core.clients.get_es_client", lambda: es)
    assert sj._judgment_by_neutral_citation("Rjwdarnie v. Subit Kumar Das (2025 INSC 1235)",
                                            "Rjwdarnie", "Subit Kumar Das") is True


def test_neutral_citation_lookup_errors_are_not_a_finding(monkeypatch):
    class _Boom:
        def search(self, **kw):
            raise RuntimeError("down")
    monkeypatch.setattr("core.clients.get_es_client", lambda: _Boom())
    assert sj._judgment_by_neutral_citation("X v. State 2026 INSC 1", "Xavier Lobo", "State") is False


def test_node_answers_from_the_citation_instead_of_not_found(monkeypatch):
    monkeypatch.setattr(sj, "_judgment_by_neutral_citation", lambda q, p, r: "2026 INSC 778" in q)
    state = {"original_query": "Key points Himanshu Chordai v. State of Rajasthan (2026 INSC 778)"}
    result, calls = _run_node_until_research(monkeypatch, state, {})
    assert calls == [("Key points Himanshu Chordai", "State of Rajasthan"), ("Himanshu Chordai", "State of Rajasthan")]
    assert "No Supreme Court judgment titled" not in (result.content or "")


def test_question_mark_is_not_part_of_the_name():
    assert sj._case_name_lookup("Which bench decided Korshi Virpar Shah v. State of Maharashtra?") == (
        "Korshi Virpar Shah", "State of Maharashtra")
    assert sj._respondent_key(sj._case_name_lookup("Who decided Arnesh Kumar v. State of Bihar?")[1]) == "bihar"


# --- parties the index writes as acronyms or with glued initials (2026-12-08) -
# 23 of 2,873 random judgments the index holds still got "not found" / "cited
# only" when asked by their own names: "U O I", "C.B.I", "D.T.C.", "D D A",
# "D.STEPHEN JOSEPH".

@pytest.mark.parametrize("side,letters", [
    ("D.T.C.", "dtc"), ("D.T.C. .", "dtc"), ("D D A", "dda"), ("M.C.D. and Ors", "mcd"), ("DTC", "dtc"),
    ("the U.O.I.", "uoi"), ("Union of India", None), ("Ram", None), ("Delhi Transport Corporation", None),
])
def test_acronym_letters(side, letters):
    assert sj._acronym(side) == letters


@pytest.mark.parametrize("name", ["U O I", "U.O.I.", "UOI", "C.B.I", "CBI", "C. B. I."])
def test_government_acronyms_in_every_spelling(name):
    assert sj._GOVT_PARTY_RE.match(name)


@pytest.mark.parametrize("name", ["C B Ibrahim", "U O Isaac", "Ubaid Khan"])
def test_names_that_start_like_an_acronym_are_not_government(name):
    assert not sj._GOVT_PARTY_RE.match(name)


def test_cbi_typed_by_the_user_matches_c_b_i_in_the_index(monkeypatch):
    es = _ES([], ["SUSHIL SURI VS C.B.I"])
    monkeypatch.setattr("core.clients.get_es_client", lambda: es)
    assert sj._party_in_sci_index("Sushil Suri", "CBI") == (True, [])


def test_acronym_respondent_matches_the_index_spelling(monkeypatch):
    es = _ES([], ["M.P. MATHUR VS D.T.C. ."])
    monkeypatch.setattr("core.clients.get_es_client", lambda: es)
    assert sj._party_in_sci_index("M.P. Mathur", "DTC") == (True, [])


def test_a_different_acronym_is_not_the_same_party(monkeypatch):
    es = _ES([], ["M.P. MATHUR VS D.D.A."])
    monkeypatch.setattr("core.clients.get_es_client", lambda: es)
    assert sj._party_in_sci_index("M.P. Mathur", "DTC")[0] is not True


def test_glued_initials_found_when_the_word_search_finds_namesakes(monkeypatch):
    # word search: another Stephen Joseph; infix search: the record itself
    es = _ES(["STEPHEN JOSEPH VS RAM KUMAR"], ["D.STEPHEN JOSEPH VS UNION OF INDIA"])
    monkeypatch.setattr("core.clients.get_es_client", lambda: es)
    assert sj._party_in_sci_index("D.Stephen Joseph", "Union of India") == (True, [])


def test_glued_search_needs_the_users_initials(monkeypatch):
    es = _ES(["STEPHEN JOSEPH VS RAM KUMAR"], ["A.STEPHEN JOSEPH VS UNION OF INDIA"])
    monkeypatch.setattr("core.clients.get_es_client", lambda: es)
    assert sj._party_in_sci_index("D. Stephen Joseph", "Union of India")[0] is not True


def test_no_extra_infix_search_for_a_name_without_initials(monkeypatch):
    # "Swapnil v. Siddharth Kapoor" (absent) passed when any "SWAPNIL ..." record
    # turned up in a second, looser search.
    es = _ES([], ["SWAPNIL VS STATE OF MAHARASHTRA"])
    monkeypatch.setattr("core.clients.get_es_client", lambda: es)
    assert sj._party_in_sci_index("Swapnil", "Siddharth Kapoor")[0] is not True
    # the only infix search is the pre-existing one on the whole title (two words)
    infix = [b for b in es.bodies if "wildcard" in str(b)]
    assert all(len(b["query"]["bool"]["filter"]) == 2 for b in infix)


@pytest.mark.parametrize("pet,resp,key_side", [
    ("SBI", "L. Kanniah", "SBI"), ("HUDA", "R.S. Banga", "HUDA"), ("A.P.S.R.T.C", "B.S. David Paul", "A.P.S.R.T.C"),
])
def test_acronym_petitioner_is_matched_by_the_named_party(pet, resp, key_side):
    tokens, side, _key = sj._gate_parties(pet, resp)
    assert side == key_side and tokens == sj._significant_party_tokens(resp)


def test_acronym_petitioner_found(monkeypatch):
    es = _ES([], ["H.U.D.A. VS R.S. BANGA"])
    monkeypatch.setattr("core.clients.get_es_client", lambda: es)
    assert sj._party_in_sci_index("HUDA", "R.S. Banga") == (True, [])


def test_initials_on_a_common_surname_against_the_government(monkeypatch):
    es = _ES(["SHYAM SHARMA VS RAM LAL"], ["UNION OF INDIA VS M.C.SHARMA"])
    monkeypatch.setattr("core.clients.get_es_client", lambda: es)
    assert sj._party_in_sci_index("Union of India", "M.C. Sharma") == (True, [])
    should = es.bodies[1]["query"]["bool"]["should"]
    assert should[0]["constant_score"]["filter"]["match"]["parties"]["query"] == "M.C. Sharma"
    assert should[1]["constant_score"]["filter"]["match"]["parties"]["query"] == "m c sharma"
    assert should[2]["constant_score"]["filter"]["bool"]["filter"][0]["wildcard"]["parties"]["value"] == "m*c*shar*"
    assert should[0]["constant_score"]["boost"] > should[3]["constant_score"]["boost"]   # exact spellings first


def test_initials_and_an_acronym_respondent(monkeypatch):
    es = _ES([], ["MAHAVIR JAIN VS STATE OF M.P."], ["R L JAIN (D) BY LRS. VS D D A"])
    monkeypatch.setattr("core.clients.get_es_client", lambda: es)
    assert sj._party_in_sci_index("R L Jain", "DDA") == (True, [])


def test_acronym_with_a_company_suffix():
    assert sj._acronym("C.M.C. Ltd") == "cmc" and sj._acronym("I.S.D.S. Private Limited") == "isds"


def test_acronym_title_never_turns_into_not_found(monkeypatch):
    # "C.M.C. Ltd v. Unit Trust of India": the word search on "Unit Trust" brings
    # hundreds of other cases; an unconfirmed acronym title stays open (research).
    es = _ES([], ["UNIT TRUST OF INDIA VS RAM LAL"] * 3, [], ["UNIT TRUST OF INDIA VS SHYAM LAL"])
    monkeypatch.setattr("core.clients.get_es_client", lambda: es)
    assert sj._party_in_sci_index("C.M.C. Ltd", "Unit Trust of India") == (None, [])


def test_acronym_title_does_not_pass_on_the_other_partys_words_alone(monkeypatch):
    # "L.I.C v. Raj Devi" (absent): "KUNTI DEVI VS SOM RAJ" carries Raj and Devi
    # on different sides; with nothing but "L.I.C" to check on the other side,
    # that is not the title (2026-12-08 sweep).
    es = _ES(["KUNTI DEVI VS SOM RAJ .", "CENTRAL GOVT. OF INDIA VS RAJ DEVI ALIAS RAJ KUMARI AND ANR."])
    monkeypatch.setattr("core.clients.get_es_client", lambda: es)
    assert sj._party_in_sci_index("L.I.C", "Raj Devi alias Raj Kumari and Anr") == (None, [])
    es = _ES(["L.I.C. VS RAJ DEVI"])
    monkeypatch.setattr("core.clients.get_es_client", lambda: es)
    assert sj._party_in_sci_index("L.I.C", "Raj Devi") == (True, [])
