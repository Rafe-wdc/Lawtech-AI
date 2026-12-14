"""Conversation agent — answers questions about the conversation itself.

"What was the cheque number again?", "What did I say the loan amount was?",
"Summarise the matter for my client", "What is the accused's address?" are
answered from what was said in this thread: the case sheet (core/case_sheet.py)
and the recorded turns. No legal search runs.

Why (prod test 2026-12-07): these questions were routed to the Document agent
(with no file attached) or to Legislation, which answer from what they
retrieve, and came back "not contained in the available record" 4 times out
of 4 although the facts were in turn 1. The memory node's rewriter now labels
them `recall`; the planner sends them here.

Uses Gemini Flash. Never invents: a fact the conversation does not contain is
reported as not given, and the user is asked for it.
"""

from __future__ import annotations

import asyncio
from datetime import date

from langchain_core.prompts import ChatPromptTemplate

from config.prompts import INJECTION_GUARD_PREAMBLE, wrap_untrusted
from core.case_sheet import format_sheet
from core.clients import get_gemini_flash_full
from core.language import localize_prompt
from core.logger import get_logger, log_time, short_err
from core.progress import progress
from core.state import AgentResult, LegalAgentState

log = get_logger("Conversation")

# Every user message is shown (the user's own words are what a recall question
# asks about, and turn 1 usually holds the facts); answers only for the last
# ANSWER_TURNS turns. The case sheet alone missed details (eval 2026-12-07:
# "deposited in his own account at Kolhapur", turn 1 of 22, was reported as
# not given).
HISTORY_TURNS = 60
ANSWER_TURNS = 12
ANSWER_CHARS = 3_000
QUESTION_CHARS = 1_500

CONVERSATION_PROMPT = INJECTION_GUARD_PREAMBLE + """You are Lawttorney, an AI legal assistant for Indian law. The user is asking about THIS conversation: a fact they gave earlier, something you said earlier, or a summary of the matter so far. Answer from the conversation record below - the case sheet and the recorded turns. Do not research the law.

Rules:
1. Give the value exactly as it appears in the record (same digits, names, dates and spelling). Say where it came from when useful ("you mentioned on turn 1 that ...").
2. When a fact was corrected, give the CURRENT value. Mention the correction if the user may be relying on the old value.
3. If a fact is marked CONFLICT, give both values and ask the user which is right.
4. If the record does not contain what the user asks for, say plainly that it has not been given in this conversation and ask the user to provide it. Never guess or fill it in.
5. A summary of the matter uses only facts from the record and what earlier answers said; it adds no new legal analysis, judgments or sections that the record does not contain.
6. Only the user's own messages and the case sheet hold the user's facts. A detail that appears only in something you wrote - a draft's cause title, an address line, a placeholder, an assumption in an earlier answer - is not a fact the user gave: do not present it as one. If the user asks for such a fact, say it has not been given.
7. Simple arithmetic on values in the record is allowed (rent due since a month, days since a date), using today's date given below. Show the working, and use only values from the record.
8. Speak to the user as their assistant. The user is usually the advocate and the people in the matter are their clients or the other side: refer to them by name or role, never write as one of them ("I, ...").
9. Keep it short and direct: answer the question asked, in the user's language.

TODAY'S DATE: {today}

CASE SHEET (facts kept for the whole conversation; may be empty):
{case_sheet}

RECORDED TURNS (oldest first; every user message is shown, answers only for the latest turns and shortened when long):
{history}

USER'S QUESTION:
{question}"""


def _format_turns(raw_turns: list[dict]) -> str:
    """Oldest first. Every user message; the assistant's answer only for the
    last ANSWER_TURNS turns (older ones are marked as not shown)."""
    lines = []
    first_answer = max(0, len(raw_turns) - ANSWER_TURNS)
    for i, t in enumerate(raw_turns):
        # A stored draft edit carries the prior draft after "---"; a context
        # fallback carries the follow-up note (agents/memory.py). Neither is
        # the user's own words.
        q = (t.get("user_query") or "").split("\n\n---\n\n")[0].split("\n\n(This is a follow-up")[0]
        q = q[:QUESTION_CHARS]
        if i < first_answer:
            a = "[earlier answer not shown]"
        else:
            a = t.get("ai_response") or ""
            if len(a) > ANSWER_CHARS:
                a = a[:ANSWER_CHARS] + " [...]"
        lines.append(f"--- Turn {t.get('turn_number')} ---\nUser: {q}\nAssistant: {a}")
    return "\n\n".join(lines)


def _question_text(original: str, resolved: str) -> str:
    """The user's words, plus the rewriter's resolved version when it differs
    ("the first judgment you cited" -> the judgment's name). Without it the
    agent re-resolved the reference itself and picked the first judgment of
    the whole conversation instead of the last answer's (eval after3, B t8)."""
    original, resolved = (original or "").strip(), (resolved or "").strip()
    if not resolved or resolved == original:
        return original or resolved
    return f"{original}\n\n(The same question with its references resolved: {resolved})"


async def conversation_node(state: LegalAgentState) -> dict:
    question = _question_text(state.get("original_query") or "", state.get("query") or "")
    thread_id = state.get("thread_id") or ""
    user_language = state.get("user_language", "en")
    sheet_text = format_sheet(state.get("case_sheet")) or "(empty)"
    log.info("Agent started", query=question[:80], has_sheet=sheet_text != "(empty)")
    progress("conversation", "Looking back through this conversation...", step="recall")

    history = ""
    if thread_id:
        try:
            from core.chat_store import chat_store
            res = await chat_store.load_history(thread_id, max_recent_turns=HISTORY_TURNS)
            history = _format_turns(res.raw_turns)
        except Exception as e:
            log.warning("History load failed; answering from the case sheet only", error=short_err(e))

    try:
        llm = get_gemini_flash_full(temperature=0.1, max_output_tokens=4096)
        prompt = ChatPromptTemplate.from_template(
            localize_prompt(CONVERSATION_PROMPT, user_language, state.get("user_intent")))
        with log_time(log, "Conversation answer"):
            response = await asyncio.wait_for(
                (prompt | llm).ainvoke({
                    "today": date.today().strftime("%d %B %Y"),
                    "case_sheet": wrap_untrusted(sheet_text),
                    "history": wrap_untrusted(history or "(none)"),
                    "question": wrap_untrusted(question),
                }),
                timeout=45,
            )
        content = response.text if hasattr(response, "text") else str(response)
        from core.token_tracker import record as _record_tokens
        tokens = _record_tokens("Conversation", "answer", response)
        log.info("Agent completed", response_len=len(content))
        result = AgentResult(agent_name="Conversation", content=content, sources=[], tokens_consumed=tokens)
    except Exception as e:
        from core.metrics import record_agent_error
        record_agent_error("Conversation", e)
        log.error("Conversation agent failed", error=short_err(e), exc_info=True)
        result = AgentResult(agent_name="Conversation", content="", sources=[], tokens_consumed=0,
                             error=f"conversation_failed: {short_err(e)}")
    return {"agent_results": {"Conversation": result}}
