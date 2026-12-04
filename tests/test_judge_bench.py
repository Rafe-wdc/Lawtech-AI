"""Did the judge sit? The bench line of a High Court judgment, and the
signature only when the bench line can't settle it (core/judge_bench.py).
The texts are shortened from real judgments in our index."""

from __future__ import annotations

from core import judge_bench as b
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


def test_bench_line_ends_at_the_date_or_the_first_paragraph():
    assert b.bench_line("x CORAM: HONOURABLE MR.JUSTICE J.B.PARDIWALA Date : 03/10/2013 ORAL ORDER") \
        .strip() == "HONOURABLE MR.JUSTICE J.B.PARDIWALA"
    assert b.bench_line("no bench line here") == ""
