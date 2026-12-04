"""Judge profile builder (core/judge_profile_builder.py): text preparation,
the bench check, label checks, the label run and the counts.

The AI is a fake that returns canned labels; the search engine is a fake
that pages like OpenSearch and answers ids queries. Text snippets are real
ones from the supreme_court_judgement and judgements indexes.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from core import judge_profile_builder as b
from core.judge_profile_schema import JudgmentLabel, StoredLabel
from core.judge_registry import parse_registry

REG = parse_registry({"judges": [
    {"judge_id": "sc-kurian-joseph", "name": "Kurian Joseph", "courts": ["Supreme Court of India"],
     "status": "retired", "verified": True, "aliases": ["Kurian"],
     "sources": [{"index": "sci_judgments", "bench_phrases": ["KURIAN JOSEPH"]}]},
    {"judge_id": "hc-s-muralidhar", "name": "S. Muralidhar", "courts": ["High Court of Orissa"],
     "status": "retired", "verified": True, "aliases": ["Dr. S. Muralidhar"],
     "sources": [{"index": "judgments", "bench_values": ["Dr. S. Muralidhar"],
                  "court_names": ["odisa high court"]}]},
    {"judge_id": "sc-jb-pardiwala", "name": "J.B. Pardiwala", "courts": ["High Court of Gujarat"],
     "status": "sitting", "verified": True, "aliases": [],
     "sources": [{"index": "judgments", "bench_values": ["J.B. Pardiwala"],
                  "court_names": ["gujarat high court"]}]},
]})
KURIAN, MURALIDHAR, PARDIWALA = (REG.get("sc-kurian-joseph"), REG.get("hc-s-muralidhar"),
                                  REG.get("sc-jb-pardiwala"))

FILLER = ("The learned counsel for the appellant submitted that the High Court erred in law and in fact "
          "while appreciating the evidence on record and the findings of the courts below. ") * 12


def _label(**kw) -> JudgmentLabel:
    d = dict(case_type="property_civil", proceeding="appeal",
             filer={"name": "Sharadamma", "kind": "private_individual"},
             other_side={"name": "Mohammed Pyrejan", "kind": "private_individual"},
             outcome="allowed", winner="filer", operative_quote="The appeal is allowed.",
             summary="s", confidence="high")
    d.update(kw)
    return JudgmentLabel(**d)


def _j(db_id="1", index_key="sci_judgments", text=FILLER + "The appeal is allowed. No order as to costs.",
       date="2015-09-23", is_author=None):
    return SimpleNamespace(index_key=index_key, db_id=db_id, date=date, court="Supreme Court of India",
                           title=f"A{db_id} VS B{db_id}", case_no="C.A. 1", bench=("KURIAN JOSEPH",),
                           pdf_url=None, source="", text=text, is_author=is_author)


# ---------------------------------------------------------------------------
# Text
# ---------------------------------------------------------------------------

def test_prepare_text_keeps_short_texts_whole_and_cuts_long_ones():
    assert b.prepare_text("Heard.\n\n\n\nDismissed.") == "Heard.\n\nDismissed."
    long = "A" * 20000 + "MIDDLE" + "Z" * 20000
    out = b.prepare_text(long, head=100, tail=100)
    assert out.startswith("A" * 100) and out.endswith("Z" * 100)
    assert "middle of the judgment omitted" in out and "MIDDLE" not in out


def test_appendix_of_exhibits_is_dropped():
    body = FILLER + "I order this writ petition. Sd/- DEVAN RAMACHANDRAN JUDGE"
    text = body + "\nAPPENDIX OF WP(C) 1829/2022 PETITIONER'S EXHIBITS Exhibit P1 TRUE COPY OF ..."
    assert b.drop_appendix(text) == body
    # a word 'appendix' early in the judgment, or one not followed by exhibits, stays
    early = "See the APPENDIX to the Rules. Exhibit P1 is the deed. " + FILLER
    assert b.drop_appendix(early) == early
    assert b.drop_appendix(FILLER + " APPENDIX: the schedule of land") == FILLER + " APPENDIX: the schedule of land"


def test_shifted_font_text_is_unreadable_but_indic_text_is_not():
    shifted = (":3 &  %()25( 7+(+21 %/(-867,&('5 056 ,6+$+ 1RQHKDVDSSHDUHGRQEHKDOIRIWKHSHWLWLRQHU "
               "7KLVPDWWHULVGLVPLVVHGIRUQRQHSURVHFXWLRQ ,QWHULPRUGHUSDVVHGHDUOLHUVWDQGVYDFDWHG ") * 8
    assert not b.is_readable(shifted)
    assert b.is_readable(FILLER)
    assert b.is_readable("याचिका स्वीकार की जाती है और आदेश निरस्त किया जाता है। " * 10)
    assert not b.is_readable("12 34 56")


# ---------------------------------------------------------------------------
# Did the judge sit?
# ---------------------------------------------------------------------------

def test_bench_line_names_the_judge():
    gujarat = ("IN THE HIGH COURT OF GUJARAT AT AHMEDABAD ... CORAM: HONOURABLE MR.JUSTICE J.B.PARDIWALA "
               "Date : 03/10/2013 ORAL ORDER " + FILLER + " (J.B.PARDIWALA, J.)")
    assert b.sat_on_bench(gujarat, PARDIWALA)


def test_judge_only_mentioned_in_the_history_did_not_sit():
    # real case: the judgment is by Anant S. Dave, J.; Pardiwala sat on an earlier interim order
    text = ("C/SCA/8614/2012 CAV JUDGEMNT ... CORAM: HONOURABLE MR.JUSTICE ANANT S. DAVE Date : 03/10/2013 "
            + FILLER + " A Division Bench of this Court [Coram: Hon'ble the Chief Justice Mr. Bhaskar "
            "Bhattacharya and Hon'ble Mr. Justice J.M. Pardiwala] issued notice. " + FILLER +
            " (ANANT S.DAVE, J.) (swamy)")
    assert not b.sat_on_bench(text, PARDIWALA)


def test_tripled_bombay_heading_and_quoted_coram_in_the_body():
    oka = REG.get("sc-jb-pardiwala").__class__(
        judge_id="sc-abhay-s-oka", name="Abhay S. Oka", courts=("High Court of Bombay",), status="retired",
        verified=True, aliases=(), sources=())
    bombay = ("INININ THE HIGH COURT OF JUDICATURE AT BOMBAY ... Shri P.N.Karlekar for the Respondent.\n"
              " CORAMCORAMCORAM : ABHAY S. OKA, J. : ABHAY S. OKA, J. : ABHAY S. OKA, J.\n DATEDDATEDDATED : "
              "20th JANUARY, 2006.\n 1. Heard Shri Borkar. The matter was listed before the Registrar. "
              + FILLER + " Judge.Judge.Judge.")
    assert b.sat_on_bench(bombay, oka)
    # real Gujarat orders by Sonia Gokani, J. that quote a Pardiwala ruling early in the text
    gokani = ("R/SCR.A/2654/2019 ORDER ... CORAM: HONOURABLE MS JUSTICE SONIA GOKANI Date : 29/03/2019 ORAL "
              "ORDER 1. This Court (Coram: J.B. Pardiwala, J.) in the case of ANILKUMAR RAMLAL held that the "
              "vehicle be released. " + FILLER + " (MS.SONIA GOKANI, J) SUYASH")
    assert not b.sat_on_bench(gokani, PARDIWALA)


def test_chief_justice_header_without_name_counts_by_signature():
    text = ("ORISSA HIGH COURT : CUTTACK W.P.(C) No.1 of 2022 CORAM: THE CHIEF JUSTICE AND JUSTICE R.K. "
            "PATTANAIK " + FILLER + " (Dr. S. Muralidhar) Chief Justice")
    assert b.sat_on_bench(text, MURALIDHAR)
    # Orissa division bench headed by the unnamed Chief Justice, as printed
    text = ("IN THE HIGH COURT OF ORISSA AT CUTTACK CORAM: THE CHIEF JUSTICE JUSTICE K.R. MOHAPATRA Order No. "
            "ORDER 04.06.2021 " + FILLER + " ( Dr. S. Muralidhar ) Chief Justice (K.R. Mohapatra) Judge S.K. Parida")
    assert b.sat_on_bench(text, MURALIDHAR)
    # no CORAM line at all: the first "before" is prose, so the signature decides
    text = ("IN THE HIGH COURT OF ORISSA AT CUTTACK W.P.(C) No.3688 of 2021 " + FILLER +
            " The tender was cancelled before the stage of opening of financial bids. " + FILLER +
            " ( Dr. S. Muralidhar ) Chief Justice (Biswanath Rath) Judge")
    assert b.sat_on_bench(text, MURALIDHAR)


def test_kerala_pdf_ending_with_a_page_of_another_judgment_does_not_count():
    # real case: a bail order by Harun-ul-Rashid, J. alone; the PDF ends with the first page of a
    # different judgment headed "KURIAN JOSEPH & HAURN-UL-RASHID, JJ."
    text = ("IN THE HIGH COURT OF KERALA AT ERNAKULAM PRESENT : THE HONOURABLE MR. JUSTICE HARUN-UL-RASHID "
            "MONDAY, THE 19TH MAY 2008 / 29TH VAISAKHA 1930 Bail ApplNo. 3237 of 2008() " + FILLER +
            " The application is allowed as above. (HARUN-UL-RASHID, JUDGE) es/ Bail Application no. 3237 of "
            "2008 3 KURIAN JOSEPH & HAURN-UL-RASHID, JJ. L.A.A. NO JUDGMENT 8TH APRIL, 2008")
    assert not b.sat_on_bench(text, KURIAN)


def test_bench_line_naming_others_beats_a_name_near_the_end():
    # real case: an order of A.J. Desai, J. that cites a Pardiwala ruling just before the signature
    text = ("C/SCA/1122/2013 JUDGMENT IN THE HIGH COURT OF GUJARAT CORAM: HONOURABLE MR.JUSTICE A.J.DESAI "
            "Date : 12/02/2014 ORAL JUDGMENT " + FILLER + " as held by this Court (J.B. Pardiwala, J.) in "
            "Special Civil Application No. 1 of 2012. Rule is made absolute. (A.J.DESAI, J.) pnnair")
    assert not b.sat_on_bench(text, PARDIWALA)


def test_division_bench_line_cut_by_a_page_header_counts_by_signature():
    # real Gujarat layouts: the second judge's name falls after a page header
    cut_by_header = ("CR.A/650/2007 1/25 JUDGMENT IN THE HIGH COURT OF GUJARAT AT AHMEDABAD CORAM: HONOURABLE THE "
                     "ACTING CHIEF JUSTICE MR.BHASKAR BHATTACHARYA and CR.A/650/2007 2/25 JUDGMENT HONOURABLE "
                     "MR.JUSTICE J.B.PARDIWALA Date : 21/03/2014 " + FILLER +
                     " Fine, if paid, be refunded. [BHASKAR BHATTACHARYA, ACTING C.J.] mathew [J.B.PARDIWALA. J.]")
    assert b.sat_on_bench(cut_by_header, PARDIWALA)
    # same layout without the signature: the judge's name is nowhere, so no
    assert not b.sat_on_bench(cut_by_header.replace("[J.B.PARDIWALA. J.]", ""), PARDIWALA)


# ---------------------------------------------------------------------------
# Label checks
# ---------------------------------------------------------------------------

def test_quote_found_exactly_or_with_faithful_gaps():
    t = ("8. Resultantly, we are of the opinion that the High Court has gravely erred in law. Thus, its "
         "judgment and order being unsustainable, are hereby set aside. We remit the appeal to the High "
         "Court for deciding the same afresh. The appeal is allowed. No order as to costs.")
    assert b.quote_in_text("The appeal is allowed.", t)
    assert b.quote_in_text("Thus, its judgment and order being unsustainable, are hereby set aside... "
                           "The appeal is allowed. No order as to costs.", t)
    # real Kerala case: a page header sits inside the sentence and the model left it out
    kerala = ("Resultantly, this writ petition is ordered, directing the respondent to complete proceedings "
              "in S.M.No.863 of 2021, after following due procedure and WP(C) NO. 22198 OF 2021 3 after "
              "affording necessary opportunity of being heard to the petitioner as also any other "
              "interested person - as expeditiously as is possible, but not later than eighteen months")
    assert b.quote_in_text("Resultantly, this writ petition is ordered, directing the respondent to complete "
                           "proceedings in S.M.No.863 of 2021, after following due procedure and after "
                           "affording necessary opportunity of being heard to the petitioner as also any "
                           "other interested person - as expeditiously as is possible", kerala)


def test_paraphrase_or_invented_quote_is_not_found():
    t = "The appeal fails and is accordingly dismissed. The conviction is confirmed."
    assert not b.quote_in_text("The Supreme Court allowed the appeal and acquitted the accused.", t)
    assert not b.quote_in_text("Allowed.", t)
    assert not b.quote_in_text("", t)


def test_check_label_counts_only_consistent_grounded_decisions():
    t = "The appeal is allowed. No costs."
    assert b.check_label(_label(), t).countable
    bad = b.check_label(_label(outcome="dismissed", winner="filer", operative_quote="The appeal is allowed."), t)
    assert not bad.consistent and not bad.countable and "does not fit" in bad.problems[0]
    assert not b.check_label(_label(outcome="withdrawn", winner="neither"), t).countable
    assert not b.check_label(_label(confidence="low"), t).countable
    lost = b.check_label(_label(operative_quote="The petition stands dismissed as withdrawn."), t)
    assert not lost.quote_found and not lost.countable


# ---------------------------------------------------------------------------
# Labelling one judgment
# ---------------------------------------------------------------------------

class _FakeLLM:
    """with_structured_output(...).ainvoke(prompt) -> {'raw', 'parsed'}; `answers` is a list of
    labels, None (unparsed) or exceptions, used in turn."""

    def __init__(self, answers):
        self.answers = list(answers)
        self.prompts = []

    def with_structured_output(self, model, include_raw=False):
        assert model is JudgmentLabel and include_raw
        return self

    async def ainvoke(self, prompt):
        self.prompts.append(prompt)
        a = self.answers.pop(0)
        if isinstance(a, Exception):
            raise a
        raw = SimpleNamespace(usage_metadata={"input_tokens": 4000, "output_tokens": 400, "total_tokens": 4400},
                              response_metadata={"model_name": "gemini-3.8-flash"})
        return {"raw": raw, "parsed": a, "parsing_error": None if a else "bad json"}


def test_label_one_stores_label_check_and_cost():
    llm = _FakeLLM([_label()])
    r = asyncio.run(b.label_one(_j(), llm))
    assert r.status == "labelled" and r.check.countable and r.model == "gemini-3.8-flash"
    assert r.cost_usd == pytest.approx((4000 * 0.75 + 400 * 3.75) / 1e6)
    assert "Kurian" not in llm.prompts[0] and "A1 VS B1" in llm.prompts[0]


def test_label_one_skips_short_and_unreadable_texts_without_a_call():
    llm = _FakeLLM([])
    assert asyncio.run(b.label_one(_j(text="List after two weeks."), llm)).skip_reason == "too short"
    junk = ":3 &  %()25( 7+(+21 %/(-867,&('5 056 ,6+$+ 1RQHKDVDSSHDUHGRQEH " * 30
    assert asyncio.run(b.label_one(_j(text=junk), llm)).skip_reason == "unreadable text"
    assert llm.prompts == []


def test_label_one_retries_once_then_fails_softly():
    ok = asyncio.run(b.label_one(_j(), _FakeLLM([TimeoutError("slow"), _label()])))
    assert ok.status == "labelled"
    bad = asyncio.run(b.label_one(_j(), _FakeLLM([None, None])))
    assert bad.status == "failed" and "unparsed" in bad.skip_reason and bad.cost_usd > 0


# ---------------------------------------------------------------------------
# The run
# ---------------------------------------------------------------------------

class _MemStore:
    def __init__(self, rows=()):
        self.rows = {(r.index_key, r.db_id): r for r in rows}
        self.saves = 0

    async def aget_labels(self, keys, label_version=None):
        return {k: self.rows[k] for k in keys if k in self.rows}

    async def asave_labels(self, labels):
        for r in labels:
            self.rows[(r.index_key, r.db_id)] = r
            self.saves += 1
        return len(labels)


def test_run_labels_only_what_is_missing_or_failed():
    done = StoredLabel(index_key="sci_judgments", db_id="1", label=_label())
    failed = StoredLabel(index_key="sci_judgments", db_id="2", status="failed")
    store = _MemStore([done, failed])
    llm = _FakeLLM([_label(), _label()])
    labels, st = asyncio.run(b.label_judgments([_j("1"), _j("2"), _j("3")], llm=llm, store=store))
    assert st.already_labelled == 1 and st.labelled == 2 and len(llm.prompts) == 2
    assert set(labels) == {("sci_judgments", "1"), ("sci_judgments", "2"), ("sci_judgments", "3")}
    assert store.saves == 2 and labels[("sci_judgments", "2")].status == "labelled"


def test_run_stops_starting_calls_at_the_cost_cap():
    llm = _FakeLLM([_label()] * 5)
    _, st = asyncio.run(b.label_judgments([_j(str(i)) for i in range(5)], llm=llm, store=_MemStore(),
                                          concurrency=1, max_cost_usd=0.008))
    assert st.labelled == 2 and st.not_run == 3          # each call costs $0.0045


# ---------------------------------------------------------------------------
# Counts
# ---------------------------------------------------------------------------

def _stored(db_id, index_key="sci_judgments", date="2016-01-01", **kw):
    lab = _label(**kw)
    return StoredLabel(index_key=index_key, db_id=db_id, date=date, title=f"T{db_id}", label=lab,
                       check=b.check_label(lab, "The appeal is allowed. The appeal is dismissed."))


def test_aggregate_counts_decided_cases_by_type_and_filer():
    js = [_j(str(i), is_author=(i == 1)) for i in range(1, 7)]
    labels = {
        ("sci_judgments", "1"): _stored("1"),
        ("sci_judgments", "2"): _stored("2", outcome="dismissed", winner="other_side",
                                        operative_quote="The appeal is dismissed.",
                                        filer={"name": "State", "kind": "state_or_government"}),
        ("sci_judgments", "3"): _stored("3", outcome="withdrawn", winner="neither"),
        ("sci_judgments", "4"): _stored("4", outcome="dismissed", winner="filer",
                                        operative_quote="The appeal is dismissed."),
        ("sci_judgments", "5"): StoredLabel(index_key="sci_judgments", db_id="5", status="skipped",
                                            skip_reason="too short"),
    }
    sel = b.Selection(judgments=js, found=10)
    p = b.aggregate(KURIAN, sel, labels)
    t = p["case_types"]["property_civil"]
    assert (t["labelled"], t["decided"], t["filer"], t["other_side"]) == (4, 2, 1, 1)
    assert t["by_filer_kind"]["state_or_government"] == {"decided": 1, "filer": 0, "other_side": 1, "partly": 0}
    assert p["decided"] == 2 and p["decided_and_wrote"] == 1
    assert p["labels"] == {"labelled": 4, "skipped": 1, "not labelled": 1}
    assert p["skipped"] == {"too short": 1}
    assert [r["db_id"] for r in p["needs_review"]] == ["4"]
    assert p["judgments_found"] == 10 and p["years"] == [2016, 2016]


def test_high_court_date_comes_from_the_text():
    hc = StoredLabel(index_key="judgments", db_id="h", date="1945-07-07",
                     label=_label(judgment_date_in_text="2022-06-23"))
    assert b.decided_on(hc) == "2022-06-23"
    assert b.decided_on(hc.model_copy(update={"label": _label()})) is None      # 1945 is not plausible
    sc = StoredLabel(index_key="sci_judgments", db_id="s", date="2016-01-22",
                     label=_label(judgment_date_in_text="2016-01-21"))
    assert b.decided_on(sc) == "2016-01-22"


# ---------------------------------------------------------------------------
# Selection
# ---------------------------------------------------------------------------

class _FakeES:
    """Pages a judge's hits with search_after, and answers ids queries with text."""

    def __init__(self, docs):
        self.docs = sorted(docs, key=lambda d: d["_id"])

    def search(self, index, body, request_timeout=None):
        q = body["query"]
        if "ids" in q:
            want = set(q["ids"]["values"])
            return {"hits": {"hits": [{"_id": d["_id"], "_source": d["_source"]}
                                      for d in self.docs if d["_id"] in want]}}
        docs = [d for d in self.docs if "search_after" not in body or d["_id"] > body["search_after"][0]]
        hits = [{"_id": d["_id"], "sort": [d["_id"]],
                 "_source": {k: v for k, v in d["_source"].items() if k in body["_source"]}}
                for d in docs[: body["size"]]]
        return {"hits": {"hits": hits}}


def _hc(i, text):
    return {"_id": f"h{i:03d}", "_source": {
        "petitioner_names": [f"P{i}"], "respondent_names": ["STATE"], "case_number": f"WP {i}",
        "judgment_date": "2022-01-01", "bench_judge_names": ["J.B. Pardiwala"],
        "court_name": "gujarat high court", "source": f"g/{i}.pdf", "page_content": text}}


def test_selection_sets_aside_judgments_that_only_mention_the_judge():
    sat = "CORAM: HONOURABLE MR.JUSTICE J.B.PARDIWALA " + FILLER + " (J.B.PARDIWALA, J.)"
    mentioned = "CORAM: HONOURABLE MR.JUSTICE ANANT S. DAVE " + FILLER + " (Coram: J.B. Pardiwala, J.) held " + FILLER
    es = _FakeES([_hc(1, sat), _hc(2, mentioned), _hc(3, "Issue notice.")])
    sel = b.select_judgments(PARDIWALA, es=es)
    assert sel.found == 3
    assert [j.db_id for j in sel.not_on_bench] == ["h002"]
    assert sorted(j.db_id for j in sel.judgments) == ["h001", "h003"]      # short ones are skipped later
    assert next(j for j in sel.judgments if j.db_id == "h001").text == sat


def test_sample_is_reproducible():
    es = _FakeES([_hc(i, "CORAM: J.B.PARDIWALA " + FILLER) for i in range(30)])
    a = [j.db_id for j in b.select_judgments(PARDIWALA, sample=5, seed=3, es=es).judgments]
    again = [j.db_id for j in b.select_judgments(PARDIWALA, sample=5, seed=3, es=es).judgments]
    other = [j.db_id for j in b.select_judgments(PARDIWALA, sample=5, seed=4, es=es).judgments]
    assert a == again and len(a) == 5 and a != other
