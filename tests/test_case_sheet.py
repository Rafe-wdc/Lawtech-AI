"""Case sheet + chained follow-ups (2026-12-07).

Prod test on one thread: questions about facts given earlier in the chat
failed ("What was the cheque number again?" -> "not contained in the
available record", 4/4), and some follow-ups reached the agents with no
context at all. These tests pin the pieces of the fix that need no model:

- core.case_sheet: facts only from the user's words (value checked against
  the text), corrections kept as history, conflicts kept for the agent to
  ask about, judgments in cited order with names checked against the answer,
  matters kept apart, the block every answering agent gets;
- agents.memory: the rewriter's TYPE / MATTER / QUERY output, the anchor
  check accepting an Act's short form, the context-preserving fallback that
  replaces a bare follow-up, and the memory node wiring;
- agents.orchestrator: a `recall` follow-up goes to the Conversation agent;
- core.chat_store: the sheet is stored, only moves forward, and comes back
  with the history.
"""
from __future__ import annotations

import asyncio
import json

import pytest
from langchain.messages import AIMessage, HumanMessage

import core.case_sheet as cs
from core.case_sheet import (FactUpdate, JudgmentRef, SheetDelta, apply_delta, conversation_context_block,
                             empty_sheet, facts_line, format_sheet, parse_sheet)

TURN1 = ("My client Prakash Kulkarni, aged 52, lent Rs 8,50,000 to Vinod Shinde on 12 March 2024 at Kolhapur. "
         "Vinod gave him cheque no. 456789 dated 10 June 2025, drawn on Bank of Maharashtra, Rajarampuri branch. "
         "Vinod received the notice on 30 June 2025.")
ANSWER1 = ("You can file a complaint under Section 138 of the Negotiable Instruments Act, 1881. See **Dashrath Rupsingh "
           "Rathod v. State of Maharashtra**, (2014) 9 SCC 129, and Bridgestone India Pvt. Ltd. v. Inderpal Singh.")


def _delta(**kw):
    base = {"matter": "NEW", "new_matter_label": "Cheque dishonour - Prakash Kulkarni v. Vinod Shinde"}
    base.update(kw)
    return SheetDelta(**base)


def _turn1_sheet():
    sheet = empty_sheet()
    apply_delta(sheet, _delta(facts=[
        FactUpdate(matter="NEW", label="cheque number", value="456789", source="user"),
        FactUpdate(matter="NEW", label="loan amount", value="Rs 8,50,000", source="user"),
        FactUpdate(matter="NEW", label="date notice received by accused", value="30 June 2025", source="user"),
        FactUpdate(matter="NEW", label="bank and branch", value="Bank of Maharashtra, Rajarampuri branch", source="user"),
    ], judgments=[
        JudgmentRef(name="Dashrath Rupsingh Rathod v. State of Maharashtra", citation="(2014) 9 SCC 129"),
        JudgmentRef(name="Bridgestone India Pvt. Ltd. v. Inderpal Singh"),
    ], sections=["Section 138 of the Negotiable Instruments Act, 1881"]),
        turn=1, user_text=TURN1, answer=ANSWER1)
    return sheet


# ------------------------------------------------------------- applying a turn
def test_user_facts_are_kept_only_when_written_in_the_users_words():
    sheet = empty_sheet()
    stats = apply_delta(sheet, _delta(facts=[
        FactUpdate(matter="NEW", label="cheque number", value="456789", source="user"),
        # invented by the model: not in the user's message
        FactUpdate(matter="NEW", label="accused's address", value="Shivaji Nagar, Kolhapur", source="user"),
        # reformatted: the user wrote "12 March 2024"
        FactUpdate(matter="NEW", label="loan date", value="2024-03-12", source="user"),
    ]), turn=1, user_text=TURN1, answer=ANSWER1)
    labels = [f["label"] for f in sheet["matters"][0]["facts"]]
    assert labels == ["cheque number"]
    assert stats["facts_dropped"] == 2


def test_document_facts_are_checked_against_the_document_text():
    sheet = empty_sheet()
    apply_delta(sheet, _delta(facts=[
        FactUpdate(matter="NEW", label="FIR number", value="412/2026", source="document"),
        FactUpdate(matter="NEW", label="police station", value="Shivajinagar", source="document"),
    ]), turn=1, user_text="Here is the FIR. What can we do?", answer="...",
        file_text="FIR No. 412/2026, P.S. Shivajinagar, Pune")
    facts = sheet["matters"][0]["facts"]
    assert {f["label"] for f in facts} == {"FIR number", "police station"}
    assert all(f["source"] == "document" for f in facts)


def test_a_correction_replaces_the_value_and_keeps_the_old_one_as_history():
    sheet = _turn1_sheet()
    apply_delta(sheet, SheetDelta(matter="M1", facts=[
        FactUpdate(matter="M1", label="date notice received by accused", value="2 July 2025", source="user",
                   change="correction"),
    ]), turn=11, user_text="Correction: Vinod actually received the notice on 2 July 2025, not 30 June.",
        answer="Noted.")
    f = next(f for f in sheet["matters"][0]["facts"] if f["label"].startswith("date notice"))
    assert f["value"] == "2 July 2025" and f["turn"] == 11
    assert f["history"] == [{"value": "30 June 2025", "turn": 1, "replaced_turn": 11}]
    text = format_sheet(sheet)
    assert "2 July 2025" in text and "CORRECTED at turn 11" in text and "do not use it" in text
    assert "30 June 2025" not in facts_line(sheet)


def test_a_different_value_without_a_correction_is_a_conflict_not_an_overwrite():
    sheet = _turn1_sheet()
    stats = apply_delta(sheet, SheetDelta(matter="M1", facts=[
        FactUpdate(matter="M1", label="cheque number", value="456798", source="user", change="conflict"),
    ]), turn=4, user_text="The cheque 456798 bounced.", answer="...")
    f = next(f for f in sheet["matters"][0]["facts"] if f["label"] == "cheque number")
    assert f["value"] == "456789"
    assert f["conflict"] == {"value": "456798", "turn": 4}
    assert stats["conflicts"] == 1
    assert "CONFLICT" in format_sheet(sheet) and "ask the user" in format_sheet(sheet)


def test_judgments_keep_the_order_cited_and_must_be_written_in_the_answer():
    sheet = empty_sheet()
    stats = apply_delta(sheet, _delta(matter="NONE", judgments=[
        JudgmentRef(name="Dashrath Rupsingh Rathod v. State of Maharashtra", citation="(2014) 9 SCC 129"),
        JudgmentRef(name="Arnesh Kumar v. State of Bihar"),            # not in this answer
        JudgmentRef(name="Bridgestone India Pvt. Ltd. v. Inderpal Singh", citation="(2016) 2 SCC 75"),
    ]), turn=3, user_text="Give me judgments on territorial jurisdiction", answer=ANSWER1)
    g = sheet["matters"][0]
    assert g["id"] == cs.GENERAL_ID
    assert [(j["name"].split()[0], j["rank"]) for j in g["judgments"]] == [("Dashrath", 1), ("Bridgestone", 2)]
    # a citation not written in the answer is not stored
    assert g["judgments"][1]["citation"] == ""
    assert stats["judgments_dropped"] == 1
    assert "no. 1: Dashrath Rupsingh Rathod" in format_sheet(sheet)


def test_a_new_matter_is_kept_apart_and_becomes_current():
    sheet = _turn1_sheet()
    apply_delta(sheet, SheetDelta(matter="NEW", new_matter_label="Eviction - Farida Khan", facts=[
        FactUpdate(matter="NEW", label="monthly rent", value="Rs 45,000", source="user"),
    ]), turn=5, user_text="Different matter: Farida Khan's tenant pays Rs 45,000 a month.", answer="...")
    assert [m["id"] for m in sheet["matters"]] == ["M1", "M2"]
    assert sheet["active"] == "M2"
    only_m2 = format_sheet(sheet, only_matter="M2")
    assert "Rs 45,000" in only_m2 and "456789" not in only_m2
    assert "Matter M1 (a different matter" in only_m2


def test_unreadable_or_missing_sheet_is_empty():
    assert parse_sheet("") == empty_sheet()
    assert parse_sheet("{not json") == empty_sheet()
    assert parse_sheet(json.dumps({"x": 1})) == empty_sheet()
    assert format_sheet(parse_sheet("")) == ""


# ------------------------------------------------------- block for the agents
def test_block_is_empty_on_a_first_turn_and_for_an_unrelated_question():
    sheet = _turn1_sheet()
    assert conversation_context_block({}) == ""
    assert conversation_context_block({"case_sheet": None}) == ""
    assert conversation_context_block({"case_sheet": sheet, "followup_kind": "new_matter"}) == ""
    block = conversation_context_block({"case_sheet": sheet, "followup_kind": "legal"})
    assert block.startswith("## THIS CONVERSATION")
    assert "456789" in block and "do not say they are missing from the record" in block
    assert "Never add a fact" in block


def test_block_respects_its_budget():
    sheet = _turn1_sheet()
    for i in range(80):
        sheet["matters"][0]["sections"].append({"text": f"Section {i} of Some Very Long Act Name, 1900", "turn": 2})
    block = conversation_context_block({"case_sheet": sheet, "followup_kind": "legal"})
    assert len(block) <= cs.BLOCK_CHARS + len(cs.CONVERSATION_BLOCK_HEADER) + 40


# ------------------------------------------------------------ the update task
class _FakeStore:
    def __init__(self, raw="", turn=0, turns=None):
        self.raw, self.turn, self.turns, self.saved = raw, turn, turns or {}, []

    async def load_case_sheet(self, thread_id):
        return self.raw, self.turn

    async def save_case_sheet(self, thread_id, sheet_json, turn):
        if turn <= self.turn:
            return False
        self.raw, self.turn = sheet_json, turn
        self.saved.append(turn)
        return True

    async def load_single_turn(self, thread_id, n):
        return self.turns.get(n)


def test_update_applies_and_saves(monkeypatch):
    store = _FakeStore()
    monkeypatch.setattr(cs, "_extract_delta_sync", lambda *a: (_delta(facts=[
        FactUpdate(matter="NEW", label="cheque number", value="456789", source="user")]),
        {"input_tokens": 900, "output_tokens": 80, "model": "gemini-3.8-flash"}))
    assert asyncio.run(cs.update_case_sheet("t1", 1, TURN1, ANSWER1, store=store)) is True
    assert json.loads(store.raw)["matters"][0]["facts"][0]["value"] == "456789"
    assert store.saved == [1]


def test_update_skips_a_turn_already_folded_in_and_never_raises(monkeypatch):
    store = _FakeStore(raw=json.dumps(_turn1_sheet()), turn=3)
    calls = []
    monkeypatch.setattr(cs, "_extract_delta_sync", lambda *a: calls.append(a) or (_delta(), {}))
    assert asyncio.run(cs.update_case_sheet("t1", 3, "x", "y", store=store)) is False
    assert calls == []

    def _boom(*a):
        raise RuntimeError("model down")
    monkeypatch.setattr(cs, "_extract_delta_sync", _boom)
    assert asyncio.run(cs.update_case_sheet("t1", 4, "x", "y", store=store)) is False
    assert store.turn == 3


def test_update_catches_up_a_missed_turn_without_the_earlier_draft(monkeypatch):
    stored_q = "Add a paragraph on delay\n\n---\n\nPRIOR DRAFT (the text ...):\n\nCheque no. 999999 ..."
    store = _FakeStore(turns={2: {"user_query": stored_q, "ai_response": "A draft."}})
    seen = []

    def _fake(sheet, n, user_text, answer, file_text):
        seen.append((n, user_text))
        return _delta(matter="NONE"), {}
    monkeypatch.setattr(cs, "_extract_delta_sync", _fake)
    asyncio.run(cs.update_case_sheet("t1", 3, "What next?", "Answer.", store=store))
    assert [n for n, _ in seen] == [1, 2, 3] or [n for n, _ in seen] == [2, 3]
    assert all("PRIOR DRAFT" not in u for _, u in seen)


def test_file_text_for_sheet():
    fc = {"extracted_texts": [{"name": "fir.pdf", "text": "FIR No. 412/2026"}, {"name": "x.pdf", "text": " "}]}
    assert cs.file_text_for_sheet(fc) == "[fir.pdf]\nFIR No. 412/2026"
    assert cs.file_text_for_sheet(None) == ""


def test_switch(monkeypatch):
    monkeypatch.setenv("CASE_SHEET", "off")
    assert cs.sheet_updates_enabled() is False
    monkeypatch.setenv("CASE_SHEET", "on")
    assert cs.sheet_updates_enabled() is True


# ------------------------------------------------------------------ rewriter
from agents import memory as mem  # noqa: E402


@pytest.mark.parametrize("raw,expected", [
    ("TYPE: recall\nMATTER: M1\nQUERY: What was the cheque number in the Prakash Kulkarni matter?",
     ("What was the cheque number in the Prakash Kulkarni matter?", "recall", "M1")),
    ("**TYPE:** legal\n**MATTER:** NONE\n**QUERY:** Limitation for a Section 138 complaint\nover two lines",
     ("Limitation for a Section 138 complaint\nover two lines", "legal", "")),
    ("Limitation for a Section 138 complaint", ("Limitation for a Section 138 complaint", "", "")),
    ("TYPE: something_else\nQUERY: x", ("x", "", "")),
])
def test_rewriter_output_is_parsed(raw, expected):
    assert mem._parse_rewrite_output(raw) == expected


def test_act_short_form_counts_as_supported_when_the_history_spells_it_out():
    history = "Assistant: A complaint lies under Section 138 of the Negotiable Instruments Act, 1881."
    rewrite = "Is the Section 138 NI Act complaint still within limitation?"
    assert mem._rewrite_anchors_supported("Is the complaint still within time?", rewrite, history)
    # a section that appears nowhere is still rejected
    assert not mem._rewrite_anchors_supported(
        "Is the complaint still within time?", "Is the Section 142 NI Act complaint in time?", history)


def test_case_sheet_counts_as_provenance():
    sheet_text = format_sheet(_turn1_sheet())
    assert not mem._rewrite_anchors_supported("q", "Section 138 NI Act", "User: hi")
    assert mem._rewrite_anchors_supported("q", "Section 138 NI Act", "User: hi\n" + sheet_text)


def _history():
    return [HumanMessage(content=TURN1 + " What are our options?"), AIMessage(content=ANSWER1),
            HumanMessage(content="Draft the complaint\n\n---\n\nPRIOR DRAFT (the text ...):\n\nIN THE COURT ..."),
            AIMessage(content="IN THE COURT OF ...")]


def test_fallback_query_carries_the_previous_question_and_the_facts():
    out = mem._context_fallback_query("Is the complaint still within time?", _history(), _turn1_sheet())
    assert out.startswith("Is the complaint still within time?")
    assert "Previous question: Draft the complaint" in out
    assert "PRIOR DRAFT" not in out
    assert "cheque number: 456789" in out and "30 June 2025" in out


def test_fallback_without_any_context_returns_the_query():
    assert mem._context_fallback_query("Can it be compounded?", [], None) == "Can it be compounded?"


def test_fallback_does_not_nest_an_earlier_fallback():
    hist = [HumanMessage(content="Which court?\n\n(This is a follow-up in an ongoing conversation.\nPrevious question: x)"),
            AIMessage(content="...")]
    out = mem._context_fallback_query("Can it be compounded?", hist, None)
    assert out.count("This is a follow-up") == 1 and "Previous question: Which court?" in out


def test_rewrite_query_wrapper_still_returns_text(monkeypatch):
    monkeypatch.setattr(mem, "_rewrite_followup",
                        lambda *a, **k: mem.RewriteResult("rewritten text", "legal", "M1", "rewritten"))
    assert mem._rewrite_query("q", _history()) == "rewritten text"


# --------------------------------------------------------------- memory node
def _run_memory(monkeypatch, rewrite_result, sheet=None, query="Is the complaint still within time?"):
    from core.chat_store import ChatHistoryResult

    async def _load(thread_id):
        return ChatHistoryResult(chat_history=_history(), total_turns=2,
                                 case_sheet_json=json.dumps(sheet) if sheet else "", case_sheet_turn=2)

    async def _no_files(thread_id):
        return None
    monkeypatch.setattr(mem, "_load_chat_history", _load)
    monkeypatch.setattr(mem, "_restore_file_context", _no_files)
    monkeypatch.setattr(mem, "_rewrite_followup", lambda *a, **k: rewrite_result)
    state = {"original_query": query, "thread_id": "t-1", "user_language": "en", "messages": []}
    return asyncio.run(mem.memory_node(state))


def test_memory_node_never_sends_a_discarded_rewrite_on_bare(monkeypatch):
    q = "Is the complaint still within time?"
    out = _run_memory(monkeypatch, mem.RewriteResult(q, "legal", "M1", "discarded"), sheet=_turn1_sheet())
    assert out["query"] != q and out["query"].startswith(q)
    assert "456789" in out["query"]
    assert out["followup_kind"] == "legal" and out["followup_matter"] == "M1"
    assert out["case_sheet"]["matters"][0]["id"] == "M1"


def test_memory_node_keeps_a_good_rewrite_and_the_recall_label(monkeypatch):
    out = _run_memory(monkeypatch, mem.RewriteResult("What was the cheque number in the Kulkarni matter?",
                                                     "recall", "M1", "rewritten"), sheet=_turn1_sheet())
    assert out["query"] == "What was the cheque number in the Kulkarni matter?"
    assert out["followup_kind"] == "recall"


def test_memory_node_resets_sheet_fields_without_a_sheet(monkeypatch):
    out = _run_memory(monkeypatch, mem.RewriteResult("x y z", "legal", "", "rewritten"))
    assert out["case_sheet"] is None
    assert "followup_kind" in out and "followup_matter" in out


# ---------------------------------------------------------------- planner
import agents.orchestrator as orch  # noqa: E402


def _plan(monkeypatch, kind, plan=("Legislation", ["Legislation"])):
    monkeypatch.setenv("DYNAMIC_ORCHESTRATOR", "0")
    monkeypatch.setattr(orch, "_classify_and_plan", lambda *a, **k: plan)
    monkeypatch.setattr(orch, "_extract_user_intent", lambda q, *a, **k: (q, orch.default_intent()))
    monkeypatch.setattr(orch, "_rewrite_queries_for_agents", lambda q, agents, case_focus="": {a: q for a in agents})
    q = "What was the cheque number in the Prakash Kulkarni matter?"
    state = {"query": q, "original_query": "What was the cheque number again?", "user_language": "en",
             "chat_history": [], "messages": [], "followup_kind": kind, "case_sheet": _turn1_sheet()}
    return asyncio.run(orch.orchestrator_plan_node(state))


def test_recall_goes_to_the_conversation_agent(monkeypatch):
    out = _plan(monkeypatch, "recall", plan=("Document", ["Document"]))
    assert out["task"] == "Conversation" and out["tasks_planned"] == ["Conversation"]


@pytest.mark.parametrize("kind", ["legal", "judgment", "", "new_matter"])
def test_other_follow_ups_keep_the_classifiers_plan(monkeypatch, kind):
    out = _plan(monkeypatch, kind)
    assert out["tasks_planned"] == ["Legislation"]


def test_conversation_agent_is_wired_into_the_graph():
    from core.graph import AGENT_NODE_MAP, build_graph
    assert AGENT_NODE_MAP["Conversation"] == "conversation"
    assert "conversation" in build_graph().nodes


# ------------------------------------------------------------------- storage
def test_sqlite_store_keeps_the_sheet_and_only_moves_forward(tmp_path):
    from core.chat_store import _SqliteChatHistoryStore
    store = _SqliteChatHistoryStore(str(tmp_path / "chat.db"))
    asyncio.run(store.save_turn("th", "q1", "a1"))
    assert asyncio.run(store.load_case_sheet("th")) == ("", 0)
    assert asyncio.run(store.save_case_sheet("th", '{"v": 2}', 2)) is True
    assert asyncio.run(store.save_case_sheet("th", '{"v": 1}', 1)) is False    # older update finishing late
    assert asyncio.run(store.load_case_sheet("th")) == ('{"v": 2}', 2)
    h = asyncio.run(store.load_history("th"))
    assert h.case_sheet_json == '{"v": 2}' and h.case_sheet_turn == 2


# --- Conversation agent: what the recall answer is given --------------------

def test_conversation_turns_show_every_user_message_but_only_recent_answers():
    from agents.conversation import ANSWER_TURNS, _format_turns
    turns = [{"turn_number": n, "user_query": f"question {n}", "ai_response": f"answer {n}"}
             for n in range(1, ANSWER_TURNS + 6)]
    text = _format_turns(turns)
    assert all(f"User: question {n}\n" in text for n in range(1, ANSWER_TURNS + 6))   # turn 1 facts kept
    assert "answer 1\n" not in text and "answer 1 " not in text and text.count("[earlier answer not shown]") == 5
    assert f"Assistant: answer {ANSWER_TURNS + 5}" in text


def test_conversation_turns_strip_the_prior_draft_and_the_fallback_note():
    from agents.conversation import _format_turns
    text = _format_turns([
        {"turn_number": 1, "user_query": "Make it shorter\n\n---\n\nIN THE COURT OF ...", "ai_response": "ok"},
        {"turn_number": 2, "user_query": "Still in time?\n\n(This is a follow-up in an ongoing conversation.\n"
                                         "Previous question: x)", "ai_response": "yes"},
    ])
    assert "IN THE COURT" not in text and "This is a follow-up" not in text
    assert "User: Make it shorter\n" in text and "User: Still in time?\n" in text


# --- new drafts get every fact the user gave ---------------------------------

def test_draft_note_lists_only_the_facts_the_request_left_out():
    sheet = _turn1_sheet()
    note, n = cs.draft_facts_note(sheet, "Draft the Section 138 complaint for cheque no. 456789 for Rs 8,50,000.", "M1")
    assert n == 2 and note.startswith(cs.DRAFT_FACTS_HEADER)
    assert "30 June 2025" in note and "Rajarampuri" in note and "456789" not in note
    assert cs.draft_facts_note(sheet, note + " 456789 Rs 8,50,000", "M1") == ("", 0)   # nothing missing


def test_draft_note_skips_conflicts_other_matters_and_unnamed_matters():
    sheet = _turn1_sheet()
    sheet["matters"][0]["facts"][2]["conflict"] = {"value": "2 July 2025", "turn": 3}
    note, _ = cs.draft_facts_note(sheet, "Draft the complaint.", "M1")
    assert "30 June 2025" not in note and "2 July 2025" not in note           # the user must say which
    assert cs.draft_facts_note(sheet, "Draft the complaint.", "") == ("", 0)
    assert cs.draft_facts_note(sheet, "Draft the complaint.", "M7") == ("", 0)


def test_memory_node_puts_dropped_facts_back_into_a_new_draft_request(monkeypatch):
    rq = "Draft the Section 138 complaint for Prakash Kulkarni against Vinod Shinde."
    out = _run_memory(monkeypatch, mem.RewriteResult(rq, "draft", "M1", "rewritten"),
                      sheet=_turn1_sheet(), query="Draft the complaint.")
    assert out["query"].startswith(rq) and "456789" in out["query"] and "30 June 2025" in out["query"]


@pytest.mark.parametrize("kind,matter", [("draft", ""), ("legal", "M1"), ("draft_edit", "M1")])
def test_memory_node_leaves_other_requests_alone(monkeypatch, kind, matter):
    rq = "Draft the Section 138 complaint for Prakash Kulkarni against Vinod Shinde."
    out = _run_memory(monkeypatch, mem.RewriteResult(rq, kind, matter, "rewritten"),
                      sheet=_turn1_sheet(), query="Draft the complaint.")
    assert out["query"] == rq


# --- the next turn sees the previous turn's facts ------------------------------

def test_wait_for_pending_update_returns_at_once_when_nothing_runs():
    assert asyncio.run(cs.wait_for_pending_update("no-such-thread", timeout_s=0.01)) is True


def test_wait_for_pending_update_waits_for_a_running_update_and_gives_up_after_the_limit():
    async def scenario(hold_s, timeout_s):
        lock = cs._locks.setdefault("th-wait", asyncio.Lock())
        await lock.acquire()
        asyncio.get_running_loop().call_later(hold_s, lock.release)
        try:
            return await cs.wait_for_pending_update("th-wait", timeout_s=timeout_s)
        finally:
            cs._locks.pop("th-wait", None)
    assert asyncio.run(scenario(0.05, 2.0)) is True        # finished in time
    assert asyncio.run(scenario(0.5, 0.05)) is False       # still running: go on with the older sheet


def test_every_save_point_queues_the_sheet_update(monkeypatch):
    import core.chat_runner as cr
    calls = []

    async def fake_update(thread_id, turn, user_text, answer, file_text=""):
        calls.append((thread_id, turn, user_text, answer))
    monkeypatch.setattr(cs, "update_case_sheet", fake_update)

    class _I:
        thread_id, query, file_context = "th-q", "Correction: received on 2 July 2025, not 30 June.", None

    async def run():
        cr._queue_case_sheet_update(_I, 0, "answer")      # turn not saved: nothing
        cr._queue_case_sheet_update(_I, 11, "")           # nothing to read: nothing
        cr._queue_case_sheet_update(_I, 11, "the edited draft")
        await asyncio.sleep(0)
    asyncio.run(run())
    assert calls == [("th-q", 11, _I.query, "the edited draft")]
    src = open(cr.__file__, encoding="utf-8").read()
    assert src.count("_queue_case_sheet_update(i, ") == 3    # normal, partial edit, cache hit


def test_recall_agent_gets_the_resolved_reference():
    from agents.conversation import _question_text
    q = _question_text("What did the first judgment you cited say about arrest?",
                       "What did Satender Kumar Antil v. CBI say about arrest?")
    assert q.startswith("What did the first judgment") and "Satender Kumar Antil" in q
    assert _question_text("What was the cheque number?", "What was the cheque number?") == "What was the cheque number?"


def test_recall_prompt_takes_exactly_the_values_the_agent_fills_in():
    from langchain_core.prompts import ChatPromptTemplate
    from agents.conversation import CONVERSATION_PROMPT
    assert set(ChatPromptTemplate.from_template(CONVERSATION_PROMPT).input_variables) == {
        "today", "case_sheet", "history", "question"}


def test_a_legal_follow_up_classified_non_legal_goes_to_scenario(monkeypatch):
    out = _plan(monkeypatch, "legal", plan=("Non_legal", ["Non_legal"]))
    assert out["task"] == "Scenario" and out["tasks_planned"] == ["Scenario"]


@pytest.mark.parametrize("kind", ["new_matter", ""])
def test_an_unrelated_or_first_question_can_still_be_non_legal(monkeypatch, kind):
    out = _plan(monkeypatch, kind, plan=("Non_legal", ["Non_legal"]))
    assert out["tasks_planned"] == ["Non_legal"]
