"""Records of the High Court index that are not a usable judgment
(core/judge_record_quality.py). Texts are copied from judgements_v2 records
named in the data-issues note of 4 Dec 2026; the record id is given with each."""

from __future__ import annotations

import pytest

from core import judge_record_quality as q

BOMBAY = "bombay high court"

# -6WyLpoBqVrsXlsY6vkL: a web server's 404 page stored as a Bombay judgment
NOT_FOUND = ("Not Found\n\nThe requested URL /cnrorders/newos_spl/orders/\n"
             "HCBM060000582011_2_2011-08-26.pdf was not found on this\nserver.")
# nNn2LpoBqVrsXlsYMmqb: a Telangana High Court order filed as Bombay (whole text)
TELANGANA = ("HIGH COURT FOR THE STATE OF TELANGANA : HYDERABAD \n\nMAIN CASE No:Crl.P.No.13309 of 2024 \n\n"
             "PROCEEDING SHEET \n\nSL. \nNO. \nDATE ORDER OFFICE \nNOTE \n 27.01.2025 SKS,J \nI.A.No.3 of 2024 \n"
             " List on 29/01/20205. \n\nb/o \nrds")
# 8NTsLpoBqVrsXlsYSR_Z: Andhra Pradesh High Court, filed as Bombay
ANDHRA = ("IN THE HIGH COURT OF JUDICATURE OF ANDHRA PRADESH\nAT HYDERABAD\n(Original Jurisdiction)\n\nPRESENT\n\n"
          "THE HON�BLE SRI JUSTICE V.V.S.RAO\n\nTHURSDAY, THE FIFTEENTH DAY OF OCTOBER, TWO THOUSAND\nAND NINE\n\n"
          "COMPANY APPLICATION No.1575 OF 2009\nIN\nCOMPANY APPLICATION No.226")
# 19jzLpoBqVrsXlsY6S69: the common High Court at Hyderabad, filed as Bombay
HYDERABAD = ("IN THE HIGH COURT OF JUDICATURE AT HYDERABAD \nFOR THE STATE OF TELANGANA AND THE STATE OF \n"
             " ANDHRA PRADESH \n\nWRIT PETITION NO.20464 OF 2017 \n\nBetween: \n\nMeragani Appa Rao � Petitioner \n\n"
             "and \n\nDeputy General Manager-cum- \nAuthorised Officer, IDBI Bank, \nBhimava")
# Nqy5LpoBqVrsXlsYY4Yt: Allahabad High Court, filed as Bombay
ALLAHABAD = ("HIGH COURT OF JUDICATURE AT ALLAHABAD \n\nORDER\nFor detailed reasons, see separate orders passed today "
             "in Writ - C No. \n4216 of 2021, titled as 'M/s Panchsheel Company Sole Proprietor and \nothers vs. "
             "State of U.P. and others'. \nAlla")
# HCBM010262992025_2025-11-25_8: a genuine Bombay judgment (Ramesh Niwas, WP 6822 of 2025)
RAMESH_NIWAS = ("908-wp6822-2025.doc\nMPBalekar\nIN THE HIGH COURT OF JUDICATURE AT BOMBAY\nCIVIL APPELLATE JURISDICTION\n"
                "WRIT PETITION NO.6822 OF 2025\nRamesh Niwas Coop. Housing\nSociety Limited\n... Petitioner\nV/s.\n"
                "Divisional joint Registrar, Coop.\nSocieties, Mumbai & Ors.\n... Respondents\n")
# HCBM010262992025_2025-10-03_5: a genuine but short Bombay order (whole text, 470 characters)
SHORT_ORDER = ("Board Sr.No.:-0\nIN THE HIGH COURT OF JUDICATURE AT BOMBAY\nAPPELLATE SIDE CIVIL JURISDICTION\n"
               "WRIT PETITION NO. 6822 OF 2025\nRamesh Niwas Co Op. Hsg. Soc. Ltd\n....PETITIONER\nV/S\n"
               "Divisional Joint Registrar Co Op. Soc. Mumbai\nAnd Ors\n....RESPONDENT\n \n \nCORAM : \n"
               "HON'BLE SHRI JUSTICE AMIT BORKAR J\n \nDATE : \n3rd October, 2025\n \nP.C. : \n \n"
               "Due to paucity of time, stand over to 10/10/2025. Interim order, if any, to\ncontinue till then.\n \n"
               "( FOR REGISTRAR JUDICIAL - I )\nPage 1/1")
# mqy5LpoBqVrsXlsYOVrZ: a genuine Bombay judgment whose OCR prints "BO M BA Y" and which
# mentions the High Court of Kerala on page 2 (inside the first 3,000 characters)
SPACED_BOMBAY = ("SAT 01-WP-4094-2019.doc\nIN T HE HI G H COU R T OF J U DICAT U RE AT BO M BA Y\n"
                 "CRI M IN A L A P P EL L AT E J U RI S DICT ION\nCRI M IN A L W RI T P ET IT ION N O . 4 094 OF 2 019\n"
                 "Manoj T .C. s/o C. Sathyabhama Varma Petitioner\nVersus\nRenuka Manoj Verma and Anr. Respondents\n"
                 "CORA M : P RA K A S H D. N A IK , J .\n DAT E : 2 5th J U L Y , 2 02 2 .\nP ER COU R T :-\n"
                 "1. The marriage between Petitioner and Respondent No.1\nwas solemnized on 10 th July , 1990 at Chembur, "
                 "Mumbai.\n 1/8\nSAT 01-WP-4094-2019.doc\nstating that Petitioner�s passport has been impounded on the\n"
                 "complaint filed by Respondent No.1 with passport authority . The\nPetitioner filed writ petition before "
                 "High Court of Kerala at\nErnakulam. Vide order dated 20 th December, 2017, the High Court")
# UKazLpoBqVrsXlsYXnbm: a genuine Goa-bench judgment (15,684 characters) that quotes "Access Denied"
GOA_ACCESS_DENIED = ("1 CP-6-2021.DOC \n\n15th April 2024 \n\nJose \n\nIN THE HIGH COURT OF BOMBAY AT GOA \n\n"
                     "CONTEMPT PETITION NO.6 OF 2021 \nIN \nP.I.L. WRIT PETITION NO.14 OF 2018 \n" + "x " * 600 +
                     "unauthenticated as the same is not generated from the Bhumija \nSystem, then the message "
                     "�Access Denied� will be displayed with the \napplicable remark, as mentioned in the circular.")


@pytest.mark.parametrize("text, reason", [
    ("", q.EMPTY_TEXT),                                   # HCBM010000012025_2025-05-02_7: PDF in S3, no text
    ("   \n\n  ", q.EMPTY_TEXT),
    ("Page 1 of 1\n", q.EMPTY_TEXT),                      # under 50 characters
    (NOT_FOUND, q.ERROR_PAGE),
    ("Access Denied", q.EMPTY_TEXT),                      # too short to be anything
    # the S3 error body a private bucket returns (no such record is in the index today)
    ('<?xml version="1.0" encoding="UTF-8"?>\n<Error><Code>AccessDenied</Code><Message>Access Denied</Message>'
     "<RequestId>ABCD1234</RequestId><HostId>xyz</HostId></Error>", q.ERROR_PAGE),
    (TELANGANA, q.OTHER_HIGH_COURT),
    (ANDHRA, q.OTHER_HIGH_COURT),
    (HYDERABAD, q.OTHER_HIGH_COURT),
    (ALLAHABAD, q.OTHER_HIGH_COURT),
])
def test_unusable_bombay_records(text, reason):
    assert q.text_problem(text, BOMBAY) == reason


@pytest.mark.parametrize("text", [RAMESH_NIWAS, SHORT_ORDER, SPACED_BOMBAY, GOA_ACCESS_DENIED])
def test_genuine_bombay_records_are_kept(text):
    assert q.text_problem(text, BOMBAY) is None


def test_other_court_check_runs_only_for_courts_with_known_places():
    # a Telangana text filed under a court whose places are not listed is not judged
    assert q.text_problem(TELANGANA, "gujarat high court") is None
    assert q.text_problem(TELANGANA, "Supreme Court of India") is None
    # court names are matched whatever their case
    assert q.text_problem(TELANGANA, "Bombay High Court") == q.OTHER_HIGH_COURT
    # empty text and error pages are skipped in every court
    assert q.text_problem(NOT_FOUND, "kerala high court") == q.ERROR_PAGE
    assert q.text_problem("", "Supreme Court of India") == q.EMPTY_TEXT


def test_other_court_named_after_the_first_3000_characters_is_ignored():
    text = RAMESH_NIWAS.replace("BOMBAY", "B.") + "y " * 1600 + "the High Court of Kerala held"
    assert q.text_problem(text, BOMBAY) is None


def test_head_and_length_from_the_script_field_give_the_same_answer():
    for text in (NOT_FOUND, TELANGANA, RAMESH_NIWAS, SPACED_BOMBAY, ""):
        assert q.record_problem(text[:q.HEAD_CHARS], len(text.strip()), BOMBAY) == q.text_problem(text, BOMBAY)
    # a long record whose first characters look like an error line is not an error page
    assert q.record_problem("Not Found in the records of the trial court. " * 3, 9000, BOMBAY) is None


def test_head_script_reads_the_layout_text_field():
    s = q.head_script("full_text")["script"]
    assert s["params"] == {"f": "full_text", "n": q.HEAD_CHARS} and "trim().length()" in s["source"]
