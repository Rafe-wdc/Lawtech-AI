"""Agent #3 — Memory Agent

Manages conversation state across turns:
- Expands legal abbreviations
- Loads chat history from local SQLite store
- Rewrites follow-up queries into standalone queries

Uses: Gemini 2.5 Flash Lite for query rewriting.
"""

from __future__ import annotations

import asyncio
import os
import re
from typing import Union

from langchain.messages import HumanMessage, AIMessage
from langchain_core.prompts import ChatPromptTemplate

from core.state import LegalAgentState, FileContextData
from core.clients import get_gemini_flash
from core.chat_store import chat_store, ChatHistoryResult
from core.language import detect_language, requested_language
from core.logger import get_logger, log_time, short_err
from core.progress import progress
from tools.inline.abbreviation import expand_abbreviations

log = get_logger("Memory")


# --- Chat History Loading ---

async def _load_chat_history(thread_id: str) -> ChatHistoryResult:
    """Load chat history + per-turn typed state from the chat store.

    Returns the full ChatHistoryResult so callers can pull both the
    text-shaped fields (chat_history, summary_text) AND the Level 1
    per-turn typed state (previous_intent_json, previous_task, etc.
    — see docs/followup_pipeline_simplification_plan.md).

    On a fresh thread returns a ChatHistoryResult with the two-message
    placeholder chat_history — the rewriter and downstream consumers
    already tolerate this shape.
    """
    with log_time(log, "SQLite history load", thread_id=thread_id):
        result = await chat_store.load_history(thread_id, max_recent_turns=5)

    if result.total_turns > 0:
        log.info("Chat history loaded from SQLite",
                 thread_id=thread_id[:12],
                 turns=result.total_turns,
                 messages=len(result.chat_history),
                 has_summary=bool(result.summary_text),
                 has_prev_intent=bool(result.previous_intent_json),
                 prev_task=result.previous_task or "(none)",
                 prev_artifact_kind=result.previous_artifact_kind or "(none)")
        return result

    log.debug("No history found", thread_id=thread_id[:12])
    return ChatHistoryResult(
        chat_history=[
            HumanMessage(content="Previous summary:"),
            AIMessage(content="Fresh chat started."),
        ],
    )


class _SkipRewrite(Exception):
    """Raised inside the rewrite try-block to bypass the LLM rewrite."""


# --- Query Rewriting ---

REWRITE_PROMPT = """You are a legal query rewriting assistant. Rewrite the user's latest query into a standalone, self-contained query that incorporates relevant context from the conversation history.

Two distinct followup shapes to recognise:

  (A) SEARCH followups — short, broad references to a topic in the history
      ("find related cases", "what does the law say", "supreme court cases on
      this"). Output a concise search query that names the specific
      topic/section/act/doctrine from history. Compressed, search-engine style.

  (B) DIRECTIVE followups — the user is refining a PRIOR PRODUCTION TASK from
      the conversation. Examples: "in marathi", "in English", "in Hindi", "in
      a table", "more concise prayer", "for Magistrate Court not Sessions",
      "translate to Tamil", "मराठीत द्या", "Hindi mein", "Marathi madhe sanga".
      The user is NOT asking a new question — they are saying "do the previous
      thing again, with this change". For these:
        - Reconstruct the FULL prior request with the directive applied.
        - Preserve EVERY substantive detail from the prior turn: document
          type, parties, dates, amounts, grounds, prayer, statute references,
          facts.
        - Do NOT compress to a search query.
        - The rewritten query should READ like a complete drafting / analysis
          / generation request, the way the user originally phrased their
          first ask (with the new directive folded in).

      CRITICAL — resolving "above text" / "this response" / "the previous
      answer": when the directive refers to something with a positional
      reference ("convert ABOVE TEXT into marathi", "translate THIS response
      to Hindi", "make THE PREVIOUS answer more concise"), the target is
      the ASSISTANT'S most recent response in the conversation history —
      NOT any content the user pasted in their prior USER prompt (case-fact
      paragraphs, example templates, embedded excerpts).

      For LANGUAGE-CONVERSION directives ("convert to X", "translate to X",
      "in X language" applied to a prior draft), the reconstructed query
      MUST INLINE the assistant's prior response VERBATIM so the downstream
      drafting agent has the actual content to translate. Do NOT summarise
      or reference the prior draft abstractly — paste the full text
      preceded by `Convert the following text into <language>:`. This is
      the ONLY way the drafting agent can produce a faithful translation
      rather than reconstructing a new draft from scratch (which drifts
      into unrelated subject matter).

Rules:
1. The rewritten query must be understandable WITHOUT the conversation history.
2. Preserve all legal specificity: section numbers, act names, party names, dates, amounts, grounds.
3. If the user refers to something from the conversation (e.g., "that section", "the same act", "find cases on this", "related cases"), resolve the reference using the conversation history.
4. **Branch on shape:**
   - For SEARCH followups (shape A): produce a concise search query naming the specific topic/section/act/doctrine from history.
   - For DIRECTIVE followups (shape B): produce a FULL self-contained reconstruction of the prior request with the directive applied. Length is whatever it takes — do not compress.
5. Only return the query as-is if it is BOTH grammatically standalone AND contains specific legal terms that need no context.
6. Do NOT answer the query. Only rewrite it.
7. **Length policy**: concise for SEARCH followups (a search query); full reconstruction for DIRECTIVE followups (a paragraph or more is fine).
8. When the follow-up depends on facts of the user's matter (names, dates, amounts, numbers, places), copy the facts it needs from the CASE SHEET or the history into the rewritten query, exactly as written. Use the CURRENT value of a corrected fact, never a value the case sheet marks as corrected. Never add a fact that is in neither the case sheet, the history nor the latest query. For a NEW DRAFT about the user's matter (TYPE draft), copy EVERY current fact of that matter - names, ages, relationships, dates, places, amounts and numbers: a document needs all of them, not only the ones the latest message mentions.
9. When the user refers to a judgment by its position or a pronoun ("the first judgment you listed", "that case"), name the judgment exactly as it appears in the case sheet's list of judgments cited (or in the history). Make the name the subject of the request - "Summarise the judgment Arnesh Kumar v. State of Bihar, (2014) 8 SCC 273" - with no words such as "the first judgment listed in the previous response, namely" in front of it: the judgment search reads the words before the name as part of the case name.
10. **Output format** — return exactly these three lines and nothing else (QUERY may run over several lines):
TYPE: <recall | legal | judgment | draft | draft_edit | document | new_matter>
MATTER: <the case sheet matter id the query is about, e.g. M1, or NONE>
QUERY: <the rewritten standalone query>

Follow-up TYPE — choose one:
- recall: the user asks to be REMINDED of something from this conversation — a fact they gave, what the assistant said earlier, or a summary of the matter so far ("what was the cheque number again?", "what did I say the amount was?", "what did you say about jurisdiction earlier?", "summarise the matter for my client"). Decide by what the user asks, not by whether an earlier answer already covers it: a legal question (limitation, which court, remedies, procedure, a calculation under the law) is legal even when an earlier answer touched on it, because the law has to be checked again. Anything that has to be worked out from the facts - an amount due as of today, a deadline, a number of days or months - is legal too: recall only gives back what was already stated. If it needs the law, judgments or a new document, it is not recall. What a judgment, a section or an uploaded document SAYS on a point is not recall either, even when it was cited earlier - that is answered from the source (judgment / legal / document).
- legal: a legal question about the user's matter or the topic so far (remedies, limitation, jurisdiction, procedure, a calculation under the law).
- judgment: asks for judgments, or about a judgment already cited (what it held or says on a point, a summary of it).
- draft: a new document to draft.
- draft_edit: change, extend, translate or reformat an earlier draft or answer.
- document: about the content of an uploaded file.
- new_matter: unrelated to the matter(s) and topic discussed so far — a general question on another subject, or a different client's case.

Examples (only the QUERY part is shown):

SEARCH followups:
- History: "User asked about Section 35 of BNS" + Query: "find relevant cases from supreme court" → "Supreme Court cases on right of private defence under Section 35 of Bharatiya Nyaya Sanhita 2023"
- History: "User asked about anticipatory bail" + Query: "what does the law say" → "Legal provisions on anticipatory bail"
- History: "User asked about Section 498A IPC" + Query: "related judgments" → "Supreme Court judgments on Section 498A IPC cruelty and dowry"

DIRECTIVE followups (language switch):
- History: "User asked: Prepare an NDPS bail application for an accused in judicial custody for 7 months under Section 20(b) NDPS Act on grounds of Section 42(2) non-compliance, panch contradictions, FSL delay. Assistant produced a Hindi draft."
  + Query: "In marathi"
  → "Prepare an NDPS bail application in Marathi language for an accused who has been in judicial custody for seven months under Section 20(b) of the NDPS Act, on grounds of non-compliance with Section 42(2), contradictions in panch witness statements, and delay in sending samples to the Forensic Science Laboratory. Maintain all the same facts, grounds, and prayer structure as previously discussed."

- History: "User asked: Prepare an NDPS bail application... Assistant produced a Marathi draft on the previous turn."
  + Query: "in English"
  → "Prepare the same NDPS bail application in English language for an accused in judicial custody for seven months under Section 20(b) of the NDPS Act, on the same grounds discussed (Section 42(2) non-compliance, panch witness contradictions, FSL sample delay) and the same prayer structure as previously discussed."

- History: "User asked to draft a civil suit for partition between Rupa (adopted daughter) and her mother over two flats in Pune. The user's prompt also contained a paragraph in Marathi describing a separate medical negligence matter. Assistant produced the partition suit draft in English:
    ## Cause Title
    IN THE COURT OF THE CIVIL JUDGE SENIOR DIVISION, PUNE
    CIVIL SUIT NO. ______ OF 2024
    Rupa D/o. Late [Deceased Father's Name] ...
    ..... Plaintiff
    vs
    [Mother's Name] W/o. Late [Deceased Father's Name] ...
    ..... Defendant
    ## Facts of the Case
    1. The Plaintiff is the adopted daughter ...
    ... (full draft continues) ..."
  + Query: "Convert above text into marathi"
  → "Convert the following text into Marathi:
    ## Cause Title
    IN THE COURT OF THE CIVIL JUDGE SENIOR DIVISION, PUNE
    CIVIL SUIT NO. ______ OF 2024
    Rupa D/o. Late [Deceased Father's Name] ...
    ..... Plaintiff
    vs
    [Mother's Name] W/o. Late [Deceased Father's Name] ...
    ..... Defendant
    ## Facts of the Case
    1. The Plaintiff is the adopted daughter ...
    ... (full assistant draft inlined verbatim) ..."
  Note: the assistant's ENTIRE prior draft is pasted into the rewritten
  query. Do NOT switch subject matter to the medical-negligence paragraph
  in the user's earlier prompt — 'above text' refers to the assistant's
  most recent output, and it must be inlined so the drafting agent can
  translate it directly rather than reconstruct a new draft.

DIRECTIVE followups (format / scope):
- History: "User asked to compare Section 130 and Section 131 of Indian Evidence Act."
  + Query: "as a table"
  → "Compare Section 130 and Section 131 of the Indian Evidence Act in a markdown table format."

- History: "User asked for a partition suit plaint between two brothers over an ancestral property in Pune."
  + Query: "make the prayer more concise"
  → "Prepare the same partition suit plaint between the two brothers over the ancestral property in Pune, with a more concise prayer paragraph but all other content (cause title, parties, facts, grounds) unchanged."

Case sheet (the user's matter facts and the judgments cited so far, kept for the whole conversation; may be empty):
{case_sheet}

Conversation History (most recent turns):
{chat_history_text}

Latest User Query: {query}

Answer in the output format of rule 10:"""


_FOLLOWUP_KINDS = frozenset({
    "recall", "legal", "judgment", "draft", "draft_edit", "document", "new_matter",
})
_REWRITE_TYPE_RE = re.compile(r"^\s*\**TYPE\**\s*:\s*\**\s*([A-Za-z_]+)", re.IGNORECASE | re.MULTILINE)
_REWRITE_MATTER_RE = re.compile(r"^\s*\**MATTER\**\s*:\s*\**\s*([A-Za-z0-9_]+)", re.IGNORECASE | re.MULTILINE)
_REWRITE_QUERY_RE = re.compile(r"^\s*\**QUERY\**\s*:\s*\**", re.IGNORECASE | re.MULTILINE)


def _parse_rewrite_output(text: str) -> tuple[str, str, str]:
    """(query, kind, matter) from the rewriter's TYPE / MATTER / QUERY lines.

    Tolerant: a reply without the QUERY marker is taken as the query itself
    (with any TYPE / MATTER lines removed), and an unknown TYPE becomes "".
    """
    text = (text or "").strip()
    m = _REWRITE_QUERY_RE.search(text)
    head, body = (text[:m.start()], text[m.end():]) if m else (text, text)
    t = _REWRITE_TYPE_RE.search(head)
    kind = t.group(1).lower() if t else ""
    if kind not in _FOLLOWUP_KINDS:
        kind = ""
    mm = _REWRITE_MATTER_RE.search(head)
    matter = mm.group(1).upper() if mm else ""
    if matter in ("NONE", "NA", "N"):
        matter = ""
    if not m:
        body = _REWRITE_MATTER_RE.sub("", _REWRITE_TYPE_RE.sub("", body))
    return body.strip(), kind, matter


class RewriteResult:
    """What the rewriter decided for one follow-up.

    status: rewritten | unchanged | deterministic | skipped | standalone |
            no_history | empty | discarded | failed
    `empty`, `discarded` and `failed` leave `query` as the input text; the
    memory node then builds a context-preserving query instead of sending
    the bare follow-up on (see `_context_fallback_query`).
    """
    __slots__ = ("query", "kind", "matter", "status")

    def __init__(self, query: str, kind: str = "", matter: str = "", status: str = "unchanged"):
        self.query, self.kind, self.matter, self.status = query, kind, matter, status

    def __repr__(self) -> str:
        return f"RewriteResult(status={self.status!r}, kind={self.kind!r}, matter={self.matter!r})"


def _rewrite_followup(
    query: str,
    chat_history: list[Union[HumanMessage, AIMessage]],
    previous_task: str = "",
    previous_artifact_kind: str = "",
    previous_artifact_content: str = "",
    case_sheet_text: str = "",
) -> RewriteResult:
    """Rewrite a follow-up query into a standalone query using conversation context,
    and label the follow-up (see REWRITE_PROMPT rule 10).

    `case_sheet_text` is the thread's case sheet (core/case_sheet.py) - the
    matter's facts and the judgments cited, kept for the whole conversation,
    so a follow-up about a fact or a judgment older than the 5-turn history
    window can still be resolved. It also counts as provenance for the
    anchor check below.

    `previous_task` and `previous_artifact_kind` (PR 3b of the follow-up
    simplification, docs/followup_pipeline_simplification_plan.md) let the
    rewriter SKIP itself when Turn N is a short directive on a prior drafting
    turn — the drafting fast-path (Level 2) needs the raw "in Marathi"
    directive intact, and the rewriter would otherwise expand it into a
    300+ char query that the fast-path detector then rejects.

    `previous_artifact_content` (Move 2 — typed thread memory as knowledge)
    holds the FULL prior AI response when it was a modifiable artifact
    (a legal draft). When Turn N is a directive follow-up on that artifact,
    we skip the rewriter LLM call entirely and emit a deterministic rewrite
    that inlines the full artifact. Cheaper, faster, and eliminates any
    chance the rewriter LLM mangles / paraphrases / omits content.
    """
    try:
        # Skip if no history at all
        if not chat_history:
            log.debug("Skipping rewrite — no chat history")
            return RewriteResult(query, status="no_history")

        # Skip placeholder history (fresh chat with no real context)
        if (
            len(chat_history) == 2
            and isinstance(chat_history[1], AIMessage)
            and "Fresh chat started" in chat_history[1].content
        ):
            log.debug("Skipping rewrite — fresh chat placeholder")
            return RewriteResult(query, status="no_history")

        # Move 2 (typed thread memory as knowledge): when the user's follow-up
        # is a directive on a prior drafting artifact AND the full artifact is
        # available in typed state, emit a deterministic rewrite. Skips the
        # rewriter LLM entirely — no truncation, no paraphrase risk, no LLM
        # latency. Downstream drafting agent receives the exact prior draft
        # to modify per the directive.
        try:
            from agents.drafting import _DIRECTIVE_VERBS_RE
            _is_directive = bool(query and _DIRECTIVE_VERBS_RE.search(query))
        except Exception:
            _is_directive = False
        if (
            _is_directive
            and previous_artifact_kind == "draft"
            and previous_artifact_content
            and len(previous_artifact_content) >= 500
        ):
            log.info(
                "Deterministic rewrite (Move 2: typed thread memory)",
                directive_preview=query.strip()[:80],
                artifact_chars=len(previous_artifact_content),
                previous_task=previous_task,
            )
            return RewriteResult(
                f"{query.strip()}\n\n"
                f"---\n\n"
                f"PRIOR DRAFT (the text the user wants to modify per the "
                f"directive above):\n\n"
                f"{previous_artifact_content}",
                kind="draft_edit", status="deterministic",
            )

        # PR 3b: preserve short directive follow-ups on prior drafts.
        # When the previous turn was Drafting and produced a modifiable
        # artefact, AND the current query is a short directive (< 200
        # chars, matching the same verb regex the drafting fast-path uses),
        # keep the raw query so the fast-path sees "in Marathi" intact.
        #
        # CRITICAL: only fire this skip WHEN THE FAST-PATH IS ENABLED. With
        # the fast-path OFF the raw "in Marathi" query flows into the full
        # drafting pipeline unexpanded, and the classifier + reference
        # picker interpret it as "draft a notice ABOUT Marathi" — producing
        # a confabulated notice unrelated to the prior draft (regression
        # observed on prod smoke 2026-08-12: 'in Marathi' after a cheque
        # dishonour draft returned a notice to a Marathi-language
        # university's Vice-Chancellor). When the fast-path is off, we NEED
        # the rewriter's chat-history expansion so downstream retrieval sees
        # the actual matter, not the bare directive.
        from agents.drafting import _fast_path_enabled, _DIRECTIVE_VERBS_RE
        if (
            _fast_path_enabled()
            and previous_task == "Drafting"
            and previous_artifact_kind == "draft"
            and query
            and len(query) < 200
            and _DIRECTIVE_VERBS_RE.search(query)
        ):
            log.info(
                "Skipping rewrite — short directive on prior drafting turn (fast-path ON)",
                query_preview=query[:80],
            )
            return RewriteResult(query, kind="draft_edit", status="skipped")

        # Skip when the query is already long enough to be standalone.
        # The REWRITE_PROMPT is tuned for SHORT follow-ups ("find related
        # cases", "what does the law say"); its rule "Keep concise — a
        # search query, not a paragraph" compresses fact-rich drafting
        # prompts (party names, dates, amounts, itemised lists) into a
        # generic search query, and downstream agents then fabricate
        # substitutes from template examples. Per feedback_preserve_user_query:
        # never lose information from the user's prompt anywhere in the
        # pipeline. A standalone query needs no rewrite; an existing thread
        # is irrelevant when the user wrote a self-contained ask.
        if len(query) >= 500:
            log.debug("Skipping rewrite — query already standalone-length",
                      query_chars=len(query))
            return RewriteResult(query, status="standalone")

        # Skip if only 2 messages and the summary is trivially short
        if len(chat_history) <= 2:
            summary_content = ""
            for msg in chat_history:
                if isinstance(msg, AIMessage):
                    summary_content = msg.content
            if len(summary_content) < 20:
                log.debug("Skipping rewrite — summary too short",
                          history_len=len(chat_history),
                          summary_len=len(summary_content))
                return RewriteResult(query, status="no_history")
            log.debug("Summary has context, proceeding with rewrite",
                      summary_len=len(summary_content))

        # Format history as text — cap at last 10 messages to stay within token budget.
        # AI-message truncation policy is contextual: for language-conversion
        # directives ("convert above to marathi", "in Hindi", etc.) the entire
        # prior assistant response IS the translation target — truncating at
        # 1500 chars produced partial translations (a 22k draft translated to
        # ~1.5k Marathi). For search / general follow-ups, the 1500-char cap
        # is still correct — feeding a 22k draft as context for "find related
        # cases" wastes tokens and pushes the rewriter to compress its output.
        # Detect the directive shape once, then apply the right cap per branch.
        try:
            from agents.drafting import _DIRECTIVE_VERBS_RE
            _is_directive_followup = bool(query and _DIRECTIVE_VERBS_RE.search(query))
        except Exception:
            _is_directive_followup = False

        history_lines = []
        _recent = chat_history[-10:]
        _last_ai = max((i for i, m in enumerate(_recent) if isinstance(m, AIMessage)), default=-1)
        for i, msg in enumerate(_recent):
            if isinstance(msg, HumanMessage):
                history_lines.append(f"User: {msg.content}")
            elif isinstance(msg, AIMessage):
                # The latest answer gets more room than older ones: "the
                # first judgment you listed" sat at char 1487 of a long
                # answer on prod (2026-12-07). Older answers stay at 1500;
                # the case sheet carries their facts and judgments.
                _cap = 4000 if i == _last_ai else 1500
                if _is_directive_followup:
                    # Full prior draft — the rewriter needs to inline it verbatim
                    # so the drafting agent has the actual content to modify.
                    content = msg.content or ""
                else:
                    content = (msg.content[:_cap] + "...") if msg.content and len(msg.content) > _cap else (msg.content or "")
                history_lines.append(f"Assistant: {content}")

        chat_history_text = "\n".join(history_lines)

        with log_time(log, "Query rewrite (LLM)"):
            llm = get_gemini_flash(temperature=0.1)
            prompt = ChatPromptTemplate.from_template(REWRITE_PROMPT)
            chain = prompt | llm

            response = chain.invoke({
                "query": query,
                "chat_history_text": chat_history_text,
                "case_sheet": case_sheet_text or "(empty)",
            })
        from core.token_tracker import record as _record_tokens
        _record_tokens("Memory", "rewrite_query", response)
        rewritten, kind, matter = _parse_rewrite_output(response.text)

        # Empty output is the only thing we can't recover from. The previous
        # hardcoded length cap (1000 → bumped to 5000 → removed on 2026-06-30)
        # was killing directive-followup rewrites that legitimately need to
        # reconstruct the prior task in full. The provenance check below is
        # the real safety net — it catches hallucinated legal anchors, which
        # is the failure mode that actually matters.
        if not rewritten:
            log.debug("Rewrite result discarded — empty output")
            return RewriteResult(query, kind, matter, "empty")

        # Provenance check — every specific legal anchor (section number,
        # article number, named act) introduced by the rewrite MUST appear
        # in either the chat history or the latest query. Otherwise the
        # rewrite invented a fact and would silently mis-route retrieval
        # to a wrong section/act. Heuristic: extract bare-token anchors
        # from the rewritten output and confirm presence in the corpus.
        if not _rewrite_anchors_supported(query, rewritten,
                                          chat_history_text + "\n" + (case_sheet_text or "")):
            log.warning(
                "Rewrite introduced unsupported legal anchors; "
                "falling back to original query",
                original=query[:80], rewritten=rewritten[:120],
            )
            return RewriteResult(query, kind, matter, "discarded")

        log.info("Query rewritten",
                 original=query[:60], rewritten=rewritten[:60], kind=kind or "-", matter=matter or "-")
        return RewriteResult(rewritten, kind, matter,
                             "rewritten" if rewritten != query else "unchanged")

    except Exception as e:
        log.error("Rewrite failed, using original query", error=short_err(e))
        return RewriteResult(query, status="failed")


def _rewrite_query(
    query: str,
    chat_history: list[Union[HumanMessage, AIMessage]],
    previous_task: str = "",
    previous_artifact_kind: str = "",
    previous_artifact_content: str = "",
    case_sheet_text: str = "",
) -> str:
    """The rewritten query only (the original on any failure). Kept for
    callers that do not need the follow-up label; see `_rewrite_followup`."""
    return _rewrite_followup(query, chat_history, previous_task, previous_artifact_kind,
                             previous_artifact_content, case_sheet_text).query


def _context_fallback_query(query: str, chat_history: list, case_sheet: dict | None,
                            matter: str = "") -> str:
    """The follow-up plus its context, for when the rewrite timed out, failed
    or was discarded.

    Before 2026-12-07 those cases sent the bare follow-up on: "Is the
    complaint still within time?" reached the agents with no matter at all
    and got a general essay on limitation (prod long-chain run A). The
    previous question and the matter's facts now go with it, so the search
    and the answer stay on the matter. Built in code - no model call, so it
    cannot itself time out.
    """
    from core.case_sheet import facts_line
    prev = ""
    for msg in reversed(chat_history or []):
        if isinstance(msg, HumanMessage) and (msg.content or "").strip() != "Previous summary:":
            prev = msg.content or ""
            break
    # A draft edit's stored question carries the whole earlier draft after a
    # '---' line, and an earlier fallback carries this same note; keep only
    # the question itself.
    prev = prev.split("\n\n---\n\n")[0].split("\n\n(This is a follow-up")[0].strip()
    if len(prev) > 600:
        prev = prev[:600].rsplit(" ", 1)[0] + " ..."
    facts = facts_line(case_sheet, matter)
    note = ["(This is a follow-up in an ongoing conversation."]
    if prev:
        note.append(f"Previous question: {prev}")
    if facts:
        note.append(f"Facts of the matter given earlier: {facts}")
    if len(note) == 1:
        return query
    return query.strip() + "\n\n" + "\n".join(note) + ")"





# Regexes for the provenance check — bounded to the specific identifier
# patterns that, when wrong, change retrieval. We don't try to catch
# every possible legal anchor — only the highest-impact ones (section
# numbers, article numbers, act-shorthand acronyms).
_PROVENANCE_SECTION_RE = re.compile(
    r"\bsection\s*([0-9]+[A-Z]?(?:\([0-9]+\))?)", flags=re.IGNORECASE,
)
_PROVENANCE_ARTICLE_RE = re.compile(
    r"\barticle\s*([0-9]+[A-Z]?)", flags=re.IGNORECASE,
)
_PROVENANCE_ACT_ACRONYMS = (
    "ipc", "crpc", "iea", "bns", "bnss", "bsa", "ni act", "hama", "hma",
    "hsa", "cpc", "sra", "ibc", "cgst", "sgst", "igst",
)
# The full names an acronym stands for. A rewrite that shortens an Act the
# history names in full ("NI Act" for "Negotiable Instruments Act") adds no
# new anchor. Without this the check threw away correct rewrites: "Is the
# complaint still within time?" was rewritten with "Section 138 NI Act" and
# discarded 3 times out of 3 (replay of the prod long-chain thread,
# 2026-12-07), because the history spelled the Act out.
_PROVENANCE_ACT_FULL_NAMES = {
    "ipc": ("indian penal code", "penal code"),
    "crpc": ("code of criminal procedure", "criminal procedure code"),
    "iea": ("indian evidence act", "evidence act"),
    "bns": ("bharatiya nyaya sanhita",),
    "bnss": ("bharatiya nagarik suraksha sanhita",),
    "bsa": ("bharatiya sakshya adhiniyam",),
    "ni act": ("negotiable instruments act", "negotiable instrument act"),
    "hama": ("hindu adoptions and maintenance act", "hindu adoption and maintenance act"),
    "hma": ("hindu marriage act",),
    "hsa": ("hindu succession act",),
    "cpc": ("code of civil procedure", "civil procedure code"),
    "sra": ("specific relief act",),
    "ibc": ("insolvency and bankruptcy code",),
    "cgst": ("central goods and services tax",),
    "sgst": ("state goods and services tax",),
    "igst": ("integrated goods and services tax",),
}


def _rewrite_anchors_supported(
    original_query: str, rewritten_query: str, chat_history_text: str,
) -> bool:
    """True iff every specific legal anchor in the rewritten query also
    appears in either the original query or the chat history.

    Catches the failure mode where the LLM rewriter, given drifted chat
    history, substitutes a wrong section/article/act into the rewrite
    (e.g. history mentioned Section 138 NI Act but the rewriter wrote
    "cases on Section 188 IPC"). Any specific identifier that the
    rewrite added without provenance fails the check, and the caller
    falls back to the original query.

    Returns True when nothing was added (rewrite is a paraphrase) OR
    every added anchor is provenance-supported.
    """
    corpus = (original_query.lower() + " " + chat_history_text.lower())
    rewritten_lower = rewritten_query.lower()

    # Sections
    for m in _PROVENANCE_SECTION_RE.finditer(rewritten_lower):
        sec = m.group(1).lower()
        # Check if "section <num>" or just "<num>" with section keyword
        # appears in the corpus.
        if f"section {sec}" not in corpus and f"sec {sec}" not in corpus and f"sec. {sec}" not in corpus:
            return False

    # Articles
    for m in _PROVENANCE_ARTICLE_RE.finditer(rewritten_lower):
        art = m.group(1).lower()
        if f"article {art}" not in corpus and f"art. {art}" not in corpus and f"art {art}" not in corpus:
            return False

    # Act acronyms — case-sensitive on a word boundary in the rewrite,
    # case-insensitive lookup in the corpus.
    for acronym in _PROVENANCE_ACT_ACRONYMS:
        # Word-boundary check on the rewrite (avoid 'sra' matching 'sra' in 'asra')
        if re.search(r"\b" + re.escape(acronym) + r"\b", rewritten_lower):
            if acronym not in corpus and not any(
                full in corpus for full in _PROVENANCE_ACT_FULL_NAMES.get(acronym, ())
            ):
                return False

    return True


# --- File Context Restoration ---

async def _restore_file_context(thread_id: str) -> dict | None:
    """Load thread files from SQLite, re-upload any expired Gemini URIs, and
    reconstruct a FileContext dict for injection into state.

    IMPORTANT: Only restores files from the MOST RECENT upload batch,
    not all historical files. This prevents old file context from bleeding
    into new turns when the user uploads a different file on the same thread.

    - Gemini URI valid  → use as-is (no upload)
    - Gemini URI expired → re-upload from local_path, update SQLite

    Each file comes back with its full text from the file record
    (`extracted_texts`, as on the upload turn) and its collection id. Until
    14 Dec 2026 only the collection ids were restored, so a follow-up on a
    file whose collection was lost or never stored was answered, or drafted,
    without the document and without a word about it.
    """
    all_thread_files = await chat_store.load_thread_files(thread_id)
    if not all_thread_files:
        return None

    # Only use files from the MOST RECENT upload batch.
    #
    # Gap #8 (2026-09-02): prefer the deterministic `batch_id` (UUID
    # minted per multipart request in the gateway; stored in the
    # SQLite thread_files row) when it's populated. Falls back to the
    # ±10s created_at window for legacy rows (pre-migration `batch_id`
    # is ""). The legacy path had two known failure modes:
    #   (a) double-click uploads within 10s got merged as one batch;
    #   (b) a slow save that straddled the boundary split one batch
    #       into two, losing the earlier files from the restored context.
    # Both go away when both rows carry the same batch_id.
    latest_record = all_thread_files[-1]  # already sorted ASC
    latest_batch_id = (latest_record.get("batch_id") or "").strip()
    latest_ts = latest_record.get("created_at", "")

    thread_files: list[dict] = []
    if latest_batch_id:
        # Deterministic path: same batch_id => same batch.
        for record in all_thread_files:
            if (record.get("batch_id") or "").strip() == latest_batch_id:
                thread_files.append(record)
    else:
        # Legacy fallback: ±10s timestamp window (behaviour before Gap #8).
        for record in reversed(all_thread_files):
            ts = record.get("created_at", "")
            if ts and latest_ts:
                try:
                    from datetime import datetime
                    t_latest = datetime.fromisoformat(latest_ts.replace("Z", "+00:00"))
                    t_this = datetime.fromisoformat(ts.replace("Z", "+00:00"))
                    if abs((t_latest - t_this).total_seconds()) <= 10:
                        thread_files.append(record)
                    else:
                        break  # older batch, stop
                except (ValueError, TypeError):
                    thread_files.append(record)  # can't parse, include
            else:
                thread_files.append(record)
        thread_files.reverse()  # restore chronological order

    if not thread_files:
        return None

    log.info("Restoring file context (latest batch only)",
             total_thread_files=len(all_thread_files),
             latest_batch_files=len(thread_files),
             latest_batch_id=(latest_batch_id or "(legacy-ts-window)"),
             latest_ts=latest_ts)

    chromadb_collections: list[str] = []
    extracted_texts: list[dict] = []
    file_names: list[str] = []
    # Gap #3 (2026-09-02): restore per-file classifier verdicts from
    # SQLite so file-kind-aware routing survives across turns. Empty
    # entries for files that predate the classifier (migration default
    # is empty string) are still surfaced as `{"kind": "", ...}` so
    # consumers can distinguish "unknown" from "not classified yet".
    file_kinds: list[dict] = []

    for record in thread_files:
        if record.get("upload_error") and not record.get("local_path"):
            continue  # permanently failed, skip

        filename = record.get("filename", "")
        file_names.append(filename)

        coll = record.get("chromadb_collection", "")
        if coll and coll not in chromadb_collections:
            chromadb_collections.append(coll)

        text = record.get("extracted_text") or ""
        if text.strip():
            # Pages not in the text are marked in it (core/page_status.py).
            extracted_texts.append({
                "name": filename,
                "text": text,
                "page_count": int(record.get("page_count") or 0),
            })

        file_kinds.append({
            "name": filename,
            "kind": record.get("file_kind", "") or "",
            "confidence": float(record.get("file_kind_confidence") or 0.0),
        })

    if not chromadb_collections and not extracted_texts:
        return None

    return {
        "chromadb_collections": chromadb_collections,
        "extracted_texts": extracted_texts,
        "summary": f"Restored {len(file_names)} file(s) from thread history",
        "file_names": file_names,
        "file_kinds": file_kinds,
    }


# --- Agent Node ---

async def memory_node(state: LegalAgentState) -> dict:
    """Load chat history, expand abbreviations, rewrite query if needed.

    Flow:
    1. Expand legal abbreviations (BNS → Bharatiya Nyaya Sanhita, etc.)
    2. If thread_id provided → load chat history from SQLite (or legacy API)
    3. Rewrite query with conversation context if follow-up
    4. Return processed query + chat history
    """
    original_query = state.get("original_query", "")
    thread_id = state.get("thread_id")

    log.info("Agent started",
             query=original_query[:100], thread_id=thread_id or "none")

    # Step 1: Determine language — respect explicit client override, else auto-detect
    gateway_lang = state.get("user_language", "")
    if gateway_lang:
        user_language = gateway_lang
        user_language_source = "client"
        log.info("Language: using client preference", lang=user_language)
    else:
        progress("memory", "Detecting language...", step="language")
        user_language = detect_language(original_query)
        user_language_source = "detected"
        progress("memory", f"Detected: {user_language}", substep=True, step="language")
        log.info("Language detected", lang=user_language, query=original_query[:60])

    # A language the user NAMED ("in Hindi", "Hindi mein", "मराठीत") beats both
    # the client preference and the script the prompt was typed in. Read
    # deterministically here so it does not depend on the LLM intent
    # extractor, which runs under a 10 s timeout and often misses it.
    _requested = requested_language(original_query)
    if _requested and _requested != user_language:
        log.info("Language: user named the response language",
                 lang=_requested, was=user_language, source=user_language_source)
        progress("memory", f"Requested: {_requested}", substep=True, step="language")
        user_language = _requested
        user_language_source = "requested"

    # Step 2: Expand abbreviations
    query = expand_abbreviations(original_query)
    if query != original_query:
        log.info("Abbreviations expanded",
                 original=original_query[:60], expanded=query[:60])

    # Step 3: Load chat history if thread exists
    chat_history = []
    summary_text = ""
    restored_file_context: dict | None = None
    # Level 1 typed state carried from the previous turn — see
    # docs/followup_pipeline_simplification_plan.md. Empty defaults so
    # first-turn requests behave identically to today.
    prev_intent_obj = None
    prev_task = ""
    prev_artifact_kind = ""
    prev_artifact_content = ""
    # Case sheet (core/case_sheet.py) and the rewriter's label for this turn.
    # Always returned below - the checkpointer keeps state per thread, so a
    # value left over from the previous turn must be overwritten.
    case_sheet: dict | None = None
    followup_kind = ""
    followup_matter = ""

    if thread_id:
        progress("memory", "Loading conversation history...", step="history")
        log.debug("Loading chat history", thread_id=thread_id[:12])
        # Let the previous turn's case-sheet update finish first (bounded;
        # no wait when none is running) so this turn sees its facts.
        from core.case_sheet import wait_for_pending_update
        await wait_for_pending_update(thread_id)
        history_result = await _load_chat_history(thread_id)
        chat_history = history_result.chat_history
        summary_text = history_result.summary_text
        from core.case_sheet import parse_sheet, has_content, format_sheet
        _sheet = parse_sheet(history_result.case_sheet_json)
        case_sheet = _sheet if has_content(_sheet) else None
        case_sheet_text = format_sheet(case_sheet) if case_sheet else ""
        # Deserialise the previous turn's typed state. UserIntent is a Pydantic
        # BaseModel — the import happens lazily to avoid the state.py
        # import-cycle risk noted in core/state.py's LegalAgentState comments.
        if history_result.previous_intent_json:
            try:
                from config.intent import UserIntent
                prev_intent_obj = UserIntent.model_validate_json(
                    history_result.previous_intent_json,
                )
            except Exception as e:
                # Corrupt / schema-drifted intent in storage — degrade
                # gracefully. Consumers treat None as "no prior intent"
                # and fall through to today's behaviour.
                log.warning(
                    "Failed to deserialise previous_intent_json; treating as absent",
                    thread_id=thread_id[:12], error=short_err(e),
                    raw_preview=history_result.previous_intent_json[:120],
                )
        prev_task = history_result.previous_task
        prev_artifact_kind = history_result.previous_artifact_kind
        prev_artifact_content = history_result.previous_artifact_content
        # Draft panel: the advocate may have typed into the draft since the
        # chat history last saw it. A follow-up must build on that text, not
        # on the older copy. No-op unless DRAFT_ARTIFACT_EVENTS=1 and the
        # thread has a stored draft.
        if prev_artifact_kind == "draft":
            try:
                from core.artifact_followup import current_draft_markdown
                _panel_draft = await current_draft_markdown(thread_id)
                if _panel_draft and _panel_draft.strip():
                    prev_artifact_content = _panel_draft
            except Exception as e:
                log.warning("Panel draft lookup failed; using chat history copy",
                            error=short_err(e))
        # Compute REAL turn count: `_load_chat_history` returns a 2-message
        # placeholder ("Previous summary:" + "Fresh chat started.") for new
        # threads with no real history, and naive `len // 2` would mis-count
        # that as 1 prior turn (BUG-14). Detect and strip the placeholder.
        is_placeholder_history = (
            len(chat_history) == 2
            and isinstance(chat_history[1], AIMessage)
            and "Fresh chat started" in chat_history[1].content
        )
        turns = 0 if is_placeholder_history else len(chat_history) // 2
        progress("memory", f"Found {turns} previous turns", found=turns, substep=True, step="history")
        log.info("Chat history loaded",
                 messages=len(chat_history),
                 turns=turns,
                 placeholder_history=is_placeholder_history,
                 has_summary=bool(summary_text))

        # Step 4: Check file context — attached this turn OR restore from thread history
        fc = FileContextData.from_state(state)

        if fc and fc.has_content:
            # New files uploaded this turn — skip query rewrite
            log.info("Skipping query rewrite — files attached this turn",
                     file_names=fc.file_names)
        else:
            # No new files — restore from thread_files registry (re-uploads if expired)
            restored_file_context = await _restore_file_context(thread_id)
            if restored_file_context:
                log.info("Restored file context from thread history",
                         files=restored_file_context.get("file_names", []),
                         chromadb=len(restored_file_context.get("chromadb_collections", [])))

            # Acknowledgements ("ok", "thanks", "hmm", "yes") carry no new
            # ask. The rewriter only knows SEARCH and DIRECTIVE shapes and
            # reconstructs these into the full prior request, which then
            # re-runs a 2-3 minute draft for an "ok" (advocate report,
            # 2026-09-10; measured 3 of 5 acks re-drafted). Detect them
            # deterministically BEFORE the rewriter and keep the raw text.
            from core.followup import is_conversational_followup
            if turns > 0 and is_conversational_followup(original_query):
                conversational = True
                log.info("Conversational follow-up - skipping rewrite",
                         query=original_query[:40], prev_task=prev_task)
                progress("memory", "Acknowledgement noted", substep=True, step="rewrite")
            else:
                conversational = False
            progress("memory", "Rewriting follow-up query...", step="rewrite")
            # Bound the rewrite call: without a local ceiling, a slow
            # Gemini Flash blocks the memory step for the entire outer
            # timeout budget. On timeout, keep the original query.
            # Pass previous_task + previous_artifact_kind so the rewriter
            # can SKIP itself on short directive follow-ups after Drafting
            # — see PR 3b in _rewrite_query.
            _rw_status = ""
            try:
                if conversational:
                    followup_kind = "chat"
                    raise _SkipRewrite
                _rw = await asyncio.wait_for(
                    asyncio.to_thread(
                        _rewrite_followup, query, chat_history,
                        prev_task, prev_artifact_kind, prev_artifact_content,
                        case_sheet_text,
                    ),
                    timeout=15,
                )
                query, followup_kind, followup_matter, _rw_status = (
                    _rw.query, _rw.kind, _rw.matter, _rw.status)
            except _SkipRewrite:
                pass
            except asyncio.TimeoutError:
                _rw_status = "timeout"
                log.warning("Rewrite timed out; using original query",
                            timeout_s=15, query=query[:80])
            # Never send a follow-up on alone: when the rewrite timed out,
            # failed or was thrown away, the previous question and the
            # matter's facts go with it (see _context_fallback_query).
            if _rw_status in ("timeout", "failed", "discarded", "empty") and turns > 0:
                _fallback = _context_fallback_query(query, chat_history, case_sheet, followup_matter)
                if _fallback != query:
                    log.info("rewrite_context_fallback", reason=_rw_status,
                             query=query[:80], added_chars=len(_fallback) - len(query))
                    query = _fallback
            # A new draft about the matter needs every fact the user gave, and
            # the Drafting agent reads only this request (not the case sheet).
            # Put back any fact the rewriter left out (core.case_sheet.
            # draft_facts_note). Only when the rewriter named the matter, so
            # a draft for a different client never gets this matter's facts.
            if followup_kind == "draft" and followup_matter and case_sheet:
                from core.case_sheet import draft_facts_note
                _note, _n_missing = draft_facts_note(case_sheet, query, followup_matter)
                if _note:
                    log.info("draft_facts_appended", matter=followup_matter, facts=_n_missing)
                    query = query + "\n\n" + _note
            if query != expand_abbreviations(original_query):
                progress("memory", f"Expanded: {query[:60]}", substep=True, detail=query[:80], step="rewrite")

    log.info("Agent completed",
             final_query=query[:100],
             query_changed=query != original_query,
             history_messages=len(chat_history),
             file_context_restored=restored_file_context is not None)

    # Import at call site to avoid pulling core.state into module import time
    from core.state import _RESET_AGENT_RESULTS, _RESET_SOURCE_METADATA

    result: dict = {
        "query": query,
        "conversational_followup": bool(locals().get("conversational", False)),
        "chat_history": chat_history,
        "summary_text": summary_text,
        "user_language": user_language,
        "user_language_source": user_language_source,
        # Level 1: previous-turn typed state. Consumers (intent extractor,
        # rewriter, classifier, drafting fast-path) read these as optional
        # inputs — None / "" means "no prior turn to inherit from."
        "previous_intent": prev_intent_obj,
        "previous_task": prev_task,
        "previous_artifact_kind": prev_artifact_kind,
        "previous_artifact_content": prev_artifact_content,
        # Case sheet + the rewriter's label (core/case_sheet.py). Read by the
        # planner (recall -> Conversation agent) and by every answering agent
        # through core.case_sheet.conversation_context_block.
        "case_sheet": case_sheet,
        "followup_kind": followup_kind,
        "followup_matter": followup_matter,
        # Turn-boundary reset for agent_results. Without this, the checkpointer
        # carries prior-turn results into the current turn and the synth layer
        # mixes stale content with fresh (Break #2, pipeline_investigation.md).
        # The sentinel is stripped by the reducer; downstream code sees a
        # clean {} to start with.
        "agent_results": {_RESET_AGENT_RESULTS: True},
        # Companion reset for source_metadata (same cross-turn leak family).
        # Without this, prior-turn source lists accumulate in the response
        # payload and inflate the citations block with unrelated sources.
        "source_metadata": [_RESET_SOURCE_METADATA],
    }
    # CRITICAL: Only set file_context if we're RESTORING from history.
    # If new files were uploaded this turn (fc.has_content), do NOT touch
    # file_context — the gateway already set it correctly in initial_state.
    # Setting it here would OVERWRITE the new file context due to
    # LangGraph's last-write-wins behavior (no custom reducer on file_context).
    fc_from_state = FileContextData.from_state(state)
    new_files_this_turn = fc_from_state and fc_from_state.has_content

    if restored_file_context is not None and not new_files_this_turn:
        result["file_context"] = restored_file_context
        log.info("Setting restored file_context (no new files this turn)")
    elif new_files_this_turn:
        log.info("Preserving new file_context from this turn (NOT overwriting)",
                 files=fc_from_state.file_names)
    return result
