"""High Court Judgment agent: the PDF link of the judgment reaches the answer.

Dev 2026-11-19: "Give me the PDF of Krishnarao Namdeorao Dadhe v. Devising
Kisansingh Khutpale Bombay High Court" found the judgment and answered "No
external or downloadable PDF link is present in the court record context
provided" — the model saw the judgment text only; the link went to the sources
panel. For "Nilesh Rameshwarprasad Sharma v. State of Gujarat" the same remark
("... does not contain an external or direct PDF link") tripped the apology
guard and the correct answer was replaced by a web search.
"""
import os

os.environ.setdefault("EMBEDDING_SERVICE_URL", "http://127.0.0.1:9")

from types import SimpleNamespace

import agents.judgment as jm
from core.retrieval_relevance import head_tail_apology_detected
from core.state import SourceMetadata

BOMBAY = "https://lawttorney.s3.ap-south-1.amazonaws.com/bombay%20high%20court/fc78.pdf"
GUJARAT = "https://lawttorney.s3.ap-south-1.amazonaws.com/gujarat%20high%20court/4fcc.pdf"


def _src(title, link, court="bombay high court"):
    return SourceMetadata(source_type="judgment", title=title, doc_link=link, court_name=court,
                          agent_name="Judgment")


DADHE = _src("Krishnarao Namdeorao Dadhe vs Devising Kisansingh Khutpale", BOMBAY)
SHARMA = _src("NILESH RAMESHWARPRASAD SHARMA vs STATE OF GUJARAT", GUJARAT, "gujarat high court")


def test_generation_context_carries_title_court_and_pdf_link():
    docs = jm._docs_for_generation(["IN THE HIGH COURT OF JUDICATURE AT BOMBAY ...", "R/CR.A/155/2015 ..."],
                                   [DADHE, _src("A vs B", None, "odisa high court")])
    assert "### Judgment 1: Krishnarao Namdeorao Dadhe vs Devising Kisansingh Khutpale" in docs
    assert "Court: Bombay High Court" in docs and f"PDF: {BOMBAY}" in docs
    assert "Court: Odisha High Court" in docs and "PDF: not on file" in docs
    assert docs.index("PDF: not on file") < docs.index("R/CR.A/155/2015")


def test_prompt_tells_the_model_to_list_the_header_links():
    from config.prompts import JUDGMENT_SYSTEM_PROMPT
    assert "**PDF Links:**" in JUDGMENT_SYSTEM_PROMPT
    assert "PDF: not on file" in JUDGMENT_SYSTEM_PROMPT
    assert "Do not write that a PDF or link is missing" in JUDGMENT_SYSTEM_PROMPT


def test_pdf_link_is_added_when_the_model_leaves_it_out():
    answer = ("In *Krishnarao Namdeorao Dadhe v. Devising Kisansingh Khutpale* (Writ Petition No. 3416 of "
              "2012) the Bombay High Court dismissed the writ petition.\n\n### As per the Court\n- Remand upheld.")
    out = jm._ensure_pdf_links(answer, [DADHE])
    assert out.startswith(answer)
    assert out.endswith(f"**PDF Links:**\n- [Krishnarao Namdeorao Dadhe vs Devising Kisansingh Khutpale — Judgment PDF]({BOMBAY})")


def test_existing_link_is_not_repeated():
    answer = f"Dadhe v. Khutpale ...\n\n**PDF Links:**\n- [Dadhe Judgment PDF]({BOMBAY})"
    assert jm._ensure_pdf_links(answer, [DADHE]) == answer


def test_missing_link_joins_the_existing_block():
    answer = (f"Krishnarao Namdeorao Dadhe ... and Nilesh Rameshwarprasad Sharma v. State of Gujarat ...\n\n"
              f"**PDF Links:**\n- [Dadhe Judgment PDF]({BOMBAY})\n\n### Related questions\n- What next?")
    out = jm._ensure_pdf_links(answer, [DADHE, SHARMA])
    assert out.count("**PDF Links:**") == 1
    block = out.split("**PDF Links:**")[1].split("### Related questions")[0]
    assert BOMBAY in block and GUJARAT in block
    assert out.endswith("### Related questions\n- What next?")


def test_only_discussed_judgments_get_links_in_a_multi_judgment_answer():
    other = _src("Ramesh Kumar vs Suresh Chand", "https://lawttorney.s3.ap-south-1.amazonaws.com/x/other.pdf")
    answer = "In Krishnarao Namdeorao Dadhe v. Devising Kisansingh Khutpale the court held ..."
    out = jm._ensure_pdf_links(answer, [DADHE, other])
    assert BOMBAY in out and "other.pdf" not in out


def test_no_link_no_change():
    assert jm._ensure_pdf_links("Answer about the case.", [_src("A vs B", None)]) == "Answer about the case."


def test_a_remark_about_the_pdf_is_not_an_apology():
    answer = ("The provided judgment record from the High Court of Gujarat does not contain an external or "
              "direct PDF link for *Nilesh Rameshwarprasad Sharma v. State of Gujarat*. Consequently, the PDF "
              "link cannot be provided from the verified source record.\n\nI think this information will help "
              "you more to understand the case:\n\n### Key Legal Issues\n- Whether the appeals survived after "
              "the order dated 26.11.2018 in Criminal Misc. Application No. 21219 of 2018.\n"
              "### Detailed Narrative\n- The appellant's advocate submitted that the appeals did not survive; "
              "the Gujarat High Court permitted withdrawal and disposed of the appeals.")
    assert head_tail_apology_detected(answer)                       # what tripped before
    assert not head_tail_apology_detected(jm._without_pdf_remarks(answer))


def test_a_real_miss_is_still_an_apology():
    miss = ("The provided judgments do not contain any case titled Ramesh v. Suresh. I am sorry, no relevant "
            "judgment was found in the retrieved records for the query.")
    assert head_tail_apology_detected(jm._without_pdf_remarks(miss))


def test_list_shaped_content_is_read_as_text():
    resp = SimpleNamespace(content=[{"type": "text", "text": "In Dadhe v. Khutpale the court "}, {"type": "text", "text": "held ..."}])
    assert jm._response_text(resp) == "In Dadhe v. Khutpale the court held ..."
    assert jm._response_text(SimpleNamespace(content="plain")) == "plain"
